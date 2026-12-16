package daemon

import (
	"encoding/json"
	"errors"
	"os"
	"strings"
	"testing"

	"github.com/Mikeyphw/xbsctl/internal/control"
	"github.com/Mikeyphw/xbsctl/internal/tuning"
)

const safeBoot = "01234567-89ab-cdef-0123-456789abcdef"
const gov1 = "/sys/devices/system/cpu/cpu1/cpufreq/scaling_governor"
const gov2 = "/sys/devices/system/cpu/cpu2/cpufreq/scaling_governor"

type safeRestoreFixture struct {
	*recoveryRunner
	writes   []string
	failPath string
	noWrite  bool
}

func (f *safeRestoreFixture) Write(path, value string) error {
	path = fixtureAlias(path)
	f.writes = append(f.writes, path)
	if f.failPath == path {
		return errors.New("injected write failure")
	}
	if f.noWrite {
		return nil
	}
	return f.recoveryRunner.Write(path, value)
}

func safeSetup(t *testing.T) (map[string]any, *state, *safeRestoreFixture, *tuning.Engine, control.Request) {
	t.Helper()
	cfg, ctl := r02bEnv(t)
	cfg["events"].(map[string]any)["manual"].(map[string]any)["handle_cores"] = "cpu1,cpu2"
	s := &state{Mode: "normal", Active: map[string]bool{"manual": true}, EffectResults: map[string]any{}, ConfigSHA256: strings.Repeat("a", 64)}
	f := &safeRestoreFixture{recoveryRunner: &recoveryRunner{files: map[string]string{"/proc/sys/kernel/random/boot_id": safeBoot, gov1: "powersave", gov2: "powersave"}}}
	e := tuning.New(f)
	e.LoadSnapshot(fixtureCPUWAL(t, map[string]string{gov1: "schedutil", gov2: "performance"}))
	req, err := control.QueueRequest(ctl, "safe", "manual")
	if err != nil {
		t.Fatal(err)
	}
	got, _, err := control.NextRequest(ctl)
	if err != nil || got != req {
		t.Fatalf("claim %v %v", got, err)
	}
	if err = prepareSafeRestore(e, cfg, s, req, false); err != nil {
		t.Fatal(err)
	}
	if err = control.MarkApplying(ctl, req); err != nil {
		t.Fatal(err)
	}
	return cfg, s, f, e, req
}
func TestR11DSafeRestorationResumesPartialWritesAndAcknowledges(t *testing.T) {
	cfg, s, f, e, req := safeSetup(t)
	f.failPath = gov2
	if err := recoverInterruptedSafe(e, cfg, s.ConfigSHA256, false); err == nil {
		t.Fatal("failed second write accepted")
	}
	if f.files[gov1] != "schedutil" || f.files[gov2] != "powersave" {
		t.Fatalf("partial state %v", f.files)
	}
	if _, ok := control.ReadAck(ctlPath(cfg), req.ID); ok {
		t.Fatal("early receipt")
	}
	f.failPath = ""
	f.writes = nil
	if err := recoverInterruptedSafe(e, cfg, s.ConfigSHA256, false); err != nil {
		t.Fatal(err)
	}
	if len(f.writes) != 1 || f.writes[0] != gov2 || f.files[gov2] != "performance" {
		t.Fatalf("replayed completed effect %v", f.writes)
	}
	pending, err := control.PendingUnknown(ctlPath(cfg))
	if err != nil || len(pending) != 0 {
		t.Fatalf("unresolved %v %v", pending, err)
	}
	if ack, ok := control.ReadAck(ctlPath(cfg), req.ID); !ok || ack.State != "applied" {
		t.Fatalf("receipt %+v", ack)
	}
	next := &state{Active: map[string]bool{}, AutoOwned: map[string]bool{}, EffectResults: map[string]any{}}
	e = tuning.New(f)
	bindEngineJournal(e, cfg, next)
	f.writes = nil
	if err = recoverRuntimeState(e, cfg, next, false); err != nil || next.Mode != "safe" || len(next.Active) != 0 || len(f.writes) != 0 {
		t.Fatalf("startup replay %+v %v %v", next, err, f.writes)
	}
}
func TestR11DSafeRestorationRefusesDriftBeforeWriting(t *testing.T) {
	for _, kind := range []string{"boot", "topology", "config", "foreign-value", "journal", "unknown", "dry", "no-readback"} {
		t.Run(kind, func(t *testing.T) {
			cfg, s, f, e, req := safeSetup(t)
			sha := s.ConfigSHA256
			dry := false
			switch kind {
			case "boot":
				f.files["/proc/sys/kernel/random/boot_id"] = "11234567-89ab-cdef-0123-456789abcdef"
			case "topology":
				f.files["/sys/devices/system/cpu/present"] = "0-2"
			case "config":
				sha = strings.Repeat("b", 64)
			case "foreign-value":
				f.files[gov2] = "foreign"
			case "journal":
				b, _ := os.ReadFile(runtimeStatePath())
				var rs runtimeState
				_ = json.Unmarshal(b, &rs)
				rs.Original["file:"+gov2] = "foreign"
				if err := atomicJSON(runtimeStatePath(), rs, 0600); err != nil {
					t.Fatal(err)
				}
			case "unknown":
				if err := control.CompleteUnknownRequest(ctlPath(cfg), req); err != nil {
					t.Fatal(err)
				}
			case "dry":
				dry = true
			case "no-readback":
				f.noWrite = true
			}
			err := recoverInterruptedSafe(e, cfg, sha, dry)
			if kind != "unknown" && kind != "dry" && err == nil {
				t.Fatal("accepted drift")
			}
			if kind != "no-readback" && len(f.writes) != 0 {
				t.Fatalf("wrote despite drift %v", f.writes)
			}
			if a, ok := control.ReadAck(ctlPath(cfg), req.ID); ok && a.State == "applied" {
				t.Fatal("false success")
			}
		})
	}
}
func TestR11DNonrepeatableProfileNotReappliedAfterRestart(t *testing.T) {
	cfg, _ := r02bEnv(t)
	cfg["events"].(map[string]any)["manual"].(map[string]any)["handle_apps"] = "kill"
	prior := &state{Mode: "normal", Active: map[string]bool{"manual": true}}
	if err := persistRuntimeSnapshot(cfg, prior, map[string]string{}); err != nil {
		t.Fatal(err)
	}
	f := &recoveryRunner{files: map[string]string{}, observeOnRun: func(string, []string) error { t.Fatal("non-repeatable command replayed"); return nil }}
	e := tuning.New(f)
	next := &state{Active: map[string]bool{}, AutoOwned: map[string]bool{}, EffectResults: map[string]any{}}
	bindEngineJournal(e, cfg, next)
	if err := recoverRuntimeState(e, cfg, next, false); err != nil || next.Mode != "safe" || len(next.Active) != 0 {
		t.Fatalf("non-repeatable recovery %v %v", next, err)
	}
}

func TestR11FSafeRestorationResumesPersistentSettings(t *testing.T) {
	cfg, ctl := r02bEnv(t)
	ev := cfg["events"].(map[string]any)["manual"].(map[string]any)
	ev["kill_wifi"] = true
	ev["low_ram"] = true
	s := &state{Mode: "normal", Active: map[string]bool{"manual": true}, EffectResults: map[string]any{}, ConfigSHA256: strings.Repeat("a", 64)}
	f := &r01dRootRecorder{}
	e := tuning.New(f)
	event, err := tuning.Resolve(cfg, "manual")
	if err != nil {
		t.Fatal(err)
	}
	if _, err = e.Apply(event, false); err != nil {
		t.Fatal(err)
	}
	req, err := control.QueueRequest(ctl, "safe", "manual")
	if err != nil {
		t.Fatal(err)
	}
	if got, _, err := control.NextRequest(ctl); err != nil || got != req {
		t.Fatalf("claim %v %v", got, err)
	}
	if err = prepareSafeRestore(e, cfg, s, req, false); err != nil {
		t.Fatal(err)
	}
	if err = control.MarkApplying(ctl, req); err != nil {
		t.Fatal(err)
	}
	f.failRestore = true
	if err = recoverInterruptedSafe(e, cfg, s.ConfigSHA256, false); err == nil || f.lowRAM || !f.wifiDisabled {
		t.Fatalf("partial restore %v", err)
	}
	if _, ok := control.ReadAck(ctl, req.ID); ok {
		t.Fatal("premature receipt")
	}
	lowWrites := f.count("resetprop -n ro.config.low_ram false")
	f.failRestore = false
	if err = recoverInterruptedSafe(e, cfg, s.ConfigSHA256, false); err != nil {
		t.Fatal(err)
	}
	if f.lowRAM || f.wifiDisabled || f.count("resetprop -n ro.config.low_ram false") != lowWrites {
		t.Fatal("replayed completed restoration")
	}
	if pending, err := control.PendingUnknown(ctl); err != nil || len(pending) != 0 {
		t.Fatalf("pending: %v %v", pending, err)
	}
	if ack, ok := control.ReadAck(ctl, req.ID); !ok || ack.State != "applied" {
		t.Fatalf("ack %v", ack)
	}
}
