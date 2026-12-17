package daemon

import (
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/Mikeyphw/xbsctl/internal/control"
	"github.com/Mikeyphw/xbsctl/internal/tuning"
)

func r11dQueue(t *testing.T, cfg map[string]any, s *state, engine *tuning.Engine) string {
	t.Helper()
	for i := 0; i < 2; i++ {
		if _, err := automaticCycle(engine, cfg, s); err != nil {
			t.Fatal(err)
		}
	}
	if s.AutoPending == nil {
		t.Fatal("no stable intent")
	}
	return s.AutoPending.ID
}

func TestR11DCurrentChargingIntentExecutesOnce(t *testing.T) {
	cfg, s, e, ctl := r03aSetup(t)
	id := r11dQueue(t, cfg, s, e)
	if ch, err := processCtl(e, cfg, s, false); err != nil || ch == nil || !s.Active["charging"] || !s.AutoOwned["charging"] {
		t.Fatalf("valid transition: %v %v", ch, err)
	}
	if a, ok := control.ReadAck(ctl, id); !ok || a.State != "applied" {
		t.Fatalf("ack %+v %v", a, ok)
	}
	for i := 0; i < 3; i++ {
		if _, err := automaticCycle(e, cfg, s); err != nil {
			t.Fatal(err)
		}
	}
	if s.AutoPending != nil {
		t.Fatal("duplicate transition")
	}
}

func TestR11DStaleChargingAndScreenIntentsNeverApply(t *testing.T) {
	for _, name := range []string{"charging", "screen_off", "low_power", "unknown"} {
		t.Run(name, func(t *testing.T) {
			cfg, s, e, ctl := r03aSetup(t)
			f := e.R.(*r03aPowerFixture)
			switch name {
			case "screen_off":
				f.charging = "Discharging"
				f.screen = "Asleep"
			case "low_power":
				f.charging = "Discharging"
				f.capacity = "10"
			}
			id := r11dQueue(t, cfg, s, e)
			switch name {
			case "charging":
				f.charging = "Discharging"
			case "screen_off":
				f.screen = "Awake"
			case "low_power":
				f.capacity = "90"
			case "unknown":
				f.fail = true
			}
			if ch, err := processCtl(e, cfg, s, false); err != nil || ch != nil || len(s.Active) != 0 {
				t.Fatalf("stale apply %v %v %v", ch, err, s.Active)
			}
			if a, ok := control.ReadAck(ctl, id); !ok || a.State != "failed" || a.Error != control.ErrAutomaticSuperseded.Error() {
				t.Fatalf("ack %+v %v", a, ok)
			}
			if _, err := os.Stat(filepath.Join(ctl+".phase", id+".applying")); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("stale applying phase %v", err)
			}
			if _, err := automaticCycle(e, cfg, s); err != nil || s.AutoBlocked {
				t.Fatalf("benign cancellation blocked planner: %v", err)
			}
		})
	}
}

func TestR11DRestartDiscardsOldPermitAndReobserves(t *testing.T) {
	cfg, s, e, ctl := r03aSetup(t)
	id := r11dQueue(t, cfg, s, e)
	if err := persistRuntimeState(e, cfg, s); err != nil {
		t.Fatal(err)
	}
	next := &state{Mode: "normal", Active: map[string]bool{}, AutoOwned: map[string]bool{}, EffectResults: map[string]any{}}
	bindEngineJournal(e, cfg, next)
	if err := recoverRuntimeState(e, cfg, next, false); err != nil {
		t.Fatal(err)
	}
	if next.AutoPending == nil || next.AutoPermitID != "" || next.AutoPlanner != nil {
		t.Fatal("restart reused live authorization")
	}
	if ch, err := processCtl(e, cfg, next, false); ch != nil || err != nil {
		t.Fatalf("old queued work %v %v", ch, err)
	}
	if a, ok := control.ReadAck(ctl, id); !ok || a.State != "failed" {
		t.Fatalf("old receipt %+v %v", a, ok)
	}
	if _, err := automaticCycle(e, cfg, next); err != nil || next.AutoPending != nil {
		t.Fatalf("first observation reused old count %v", err)
	}
	if _, err := automaticCycle(e, cfg, next); err != nil || next.AutoPending == nil || next.AutoPending.ID == id {
		t.Fatalf("fresh work not queued %v", err)
	}
	if ch, err := processCtl(e, cfg, next, false); ch == nil || err != nil || !next.Active["charging"] {
		t.Fatalf("fresh transition %v %v", ch, err)
	}
}

func TestR11DRestartRestoresOldAutoEffectsWithoutReapplying(t *testing.T) {
	cfg, s, _, _ := r03aSetup(t)
	cfg["events"].(map[string]any)["manual"] = map[string]any{}
	cfg["events"].(map[string]any)["charging"].(map[string]any)["doze"] = "light"
	s.Active["charging"] = true
	s.AutoOwned["charging"] = true
	s.Active["manual"] = true
	s.AutoDesired = []string{"charging"}
	fixture := tuning.New(&recoveryRunner{files: map[string]string{}})
	if err := engineJournalRecord(fixture); err != nil {
		t.Fatal(err)
	}
	if err := persistRuntimeSnapshot(cfg, s, fixture.Snapshot()); err != nil {
		t.Fatal(err)
	}
	calls := []string{}
	r := &recoveryRunner{files: map[string]string{}, preForcedDoze: true, observeOnRun: func(n string, a []string) error {
		if n == "dumpsys" {
			calls = append(calls, a...)
		}
		return nil
	}}
	e := tuning.New(r)
	next := &state{Mode: "normal", Active: map[string]bool{}, AutoOwned: map[string]bool{}, EffectResults: map[string]any{}}
	bindEngineJournal(e, cfg, next)
	if err := recoverRuntimeState(e, cfg, next, false); err != nil {
		t.Fatal(err)
	}
	if next.Active["charging"] || next.AutoOwned["charging"] || !next.Active["manual"] || len(e.Snapshot()) != 0 {
		t.Fatalf("incorrect restored ownership: %+v %v", next, e.Snapshot())
	}
	if !contains(calls, "unforce") || contains(calls, "force-idle") {
		t.Fatalf("stale effect replayed: %v", calls)
	}
}

func TestR11DPauseResumeDoesNotReapplySensorOwnership(t *testing.T) {
	cfg, s, e, ctl := r03aSetup(t)
	cfg["events"].(map[string]any)["manual"] = map[string]any{}
	s.Active["charging"] = true
	s.AutoOwned["charging"] = true
	s.Active["manual"] = true
	for _, cmd := range []string{"pause", "resume"} {
		if _, err := control.QueueRequest(ctl, cmd, "manual"); err != nil {
			t.Fatal(err)
		}
		if _, err := processCtl(e, cfg, s, false); err != nil {
			t.Fatal(err)
		}
	}
	if s.Active["charging"] || !s.Active["manual"] || len(s.AutoOwned) != 0 || s.Mode != "normal" {
		t.Fatalf("stale profile resumed %+v", s)
	}
}

func TestR11DStaleStopAfterReplugDoesNotRestoreOwnedProfile(t *testing.T) {
	cfg, s, e, ctl := r03aSetup(t)
	s.Active["charging"] = true
	s.AutoOwned["charging"] = true
	f := e.R.(*r03aPowerFixture)
	f.charging = "Discharging"
	id := r11dQueue(t, cfg, s, e)
	if s.AutoPending.Command != "stop" {
		t.Fatal("not a stop intent")
	}
	f.charging = "Charging"
	if ch, err := processCtl(e, cfg, s, false); ch != nil || err != nil || !s.Active["charging"] {
		t.Fatalf("stale stop %v %v", ch, err)
	}
	if a, ok := control.ReadAck(ctl, id); !ok || a.State != "failed" {
		t.Fatalf("ack %+v %v", a, ok)
	}
}

func TestR11DExpiredIntentAndForeignAutomaticCannotExecute(t *testing.T) {
	cfg, s, e, ctl := r03aSetup(t)
	id := r11dQueue(t, cfg, s, e)
	s.AutoPending.QueuedAt = time.Now().Add(-11 * time.Minute).Unix()
	if _, err := processCtl(e, cfg, s, false); err != nil || len(s.Active) != 0 {
		t.Fatalf("expired executed %v", err)
	}
	if a, ok := control.ReadAck(ctl, id); !ok || a.State != "failed" {
		t.Fatal("no definite refusal")
	}
	foreign, err := control.QueueAutomaticRequest(ctl, "start", "screen_off")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := processCtl(e, cfg, s, false); err != nil || len(s.Active) != 0 {
		t.Fatalf("foreign executed %v", err)
	}
	if a, ok := control.ReadAck(ctl, foreign.ID); !ok || a.State != "failed" {
		t.Fatal("foreign not refused")
	}
}

func TestR11DStateCommitFailureIsUnknownAndStopsProcessing(t *testing.T) {
	cfg, s, e, ctl := r03aSetup(t)
	cfg["events"].(map[string]any)["manual"] = map[string]any{}
	if err := os.Mkdir(runtimeStatePath(), 0700); err != nil {
		t.Fatal(err)
	}
	req, err := control.QueueRequest(ctl, "start", "manual")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := processCtl(e, cfg, s, false); err == nil || s.Mode != "recovery_required" {
		t.Fatal("uncertain commit treated as terminal")
	}
	if a, ok := control.ReadAck(ctl, req.ID); !ok || a.State != "unknown" {
		t.Fatalf("wrong receipt %+v %v", a, ok)
	}
	if _, err := os.Stat(filepath.Join(ctl+".d", req.ID+".work")); err != nil {
		t.Fatal("lost claim", err)
	}
	unknown, err := control.PendingUnknown(ctl)
	if err != nil || !contains(unknown, req.ID) {
		t.Fatalf("restart barrier %v %v", unknown, err)
	}
}

func TestR11DBootReceiptSurvivesOptOutWithoutReplay(t *testing.T) {
	cfg, s, e := bootSetup(t)
	if ok, err := startBootOnce(e, cfg, s, false); !ok || err != nil {
		t.Fatal(ok, err)
	}
	cfg["header"].(map[string]any)["automatic_boot_enabled"] = false
	if err := guardBootReplay(e, cfg, s); err != nil || s.Active["boot"] {
		t.Fatalf("opt-out replayed boot: %v", err)
	}
	if err := commitBootReceipt(bootReceipt{Version: 1, BootID: sampleBootID, State: "intended"}); err != nil {
		t.Fatal(err)
	}
	if err := guardBootReplay(e, cfg, s); err == nil {
		t.Fatal("opt-out concealed uncertain boot intent")
	}
}

func TestR11DJournalRefusesUnsafeDescriptors(t *testing.T) {
	for _, kind := range []string{"symlink", "public", "directory", "oversized", "empty"} {
		t.Run(kind, func(t *testing.T) {
			cfg, s, e, _ := r03aSetup(t)
			p := runtimeStatePath()
			switch kind {
			case "symlink":
				target := filepath.Join(t.TempDir(), "target")
				if err := os.WriteFile(target, []byte(`{"version":1}`), 0600); err != nil {
					t.Fatal(err)
				}
				if err := os.Symlink(target, p); err != nil {
					t.Fatal(err)
				}
			case "public":
				if err := os.WriteFile(p, []byte(`{"version":1}`), 0644); err != nil {
					t.Fatal(err)
				}
			case "directory":
				if err := os.Mkdir(p, 0700); err != nil {
					t.Fatal(err)
				}
			case "oversized":
				if err := os.WriteFile(p, make([]byte, (8<<20)+1), 0600); err != nil {
					t.Fatal(err)
				}
			case "empty":
				if err := os.WriteFile(p, nil, 0600); err != nil {
					t.Fatal(err)
				}
			}
			if err := recoverRuntimeState(e, cfg, s, false); err == nil {
				t.Fatal("unsafe WAL accepted")
			}
		})
	}
}

func TestR11DBootIntentWithoutWALStillBlocksOptOut(t *testing.T) {
	cfg, s, e := bootSetup(t)
	cfg["header"].(map[string]any)["automatic_boot_enabled"] = false
	if err := commitBootReceipt(bootReceipt{Version: 1, BootID: sampleBootID, State: "intended"}); err != nil {
		t.Fatal(err)
	}
	if err := recoverRuntimeState(e, cfg, s, false); err == nil {
		t.Fatal("missing WAL hid unresolved boot intent")
	}
}

func TestR11DManualBootOwnershipSurvivesHistoricalReceipt(t *testing.T) {
	cfg, s, e := bootSetup(t)
	if ok, err := startBootOnce(e, cfg, s, false); !ok || err != nil {
		t.Fatal(ok, err)
	}
	for _, cmd := range []string{"stop", "start"} {
		if _, err := control.QueueRequest(ctlPath(cfg), cmd, "boot"); err != nil {
			t.Fatal(err)
		}
		if _, err := processCtl(e, cfg, s, false); err != nil {
			t.Fatal(err)
		}
	}
	next := &state{Mode: "normal", Active: map[string]bool{}, AutoOwned: map[string]bool{}, EffectResults: map[string]any{}}
	if err := recoverRuntimeState(e, cfg, next, false); err != nil || !next.Active["boot"] || next.BootOnceOwned == nil || *next.BootOnceOwned {
		t.Fatalf("manual boot lost: %v %+v", err, next)
	}
	if ok, err := startBootOnce(e, cfg, next, false); ok || err != nil {
		t.Fatal("automatic boot repeated", ok, err)
	}
}

func TestR11DAutomaticBootNeverReplaysOnPauseResume(t *testing.T) {
	cfg, s, e := bootSetup(t)
	if ok, err := startBootOnce(e, cfg, s, false); !ok || err != nil {
		t.Fatal(ok, err)
	}
	for _, cmd := range []string{"pause", "resume"} {
		if _, err := control.QueueRequest(ctlPath(cfg), cmd, "boot"); err != nil {
			t.Fatal(err)
		}
		if _, err := processCtl(e, cfg, s, false); err != nil {
			t.Fatal(err)
		}
	}
	if s.Active["boot"] || s.BootOnceOwned != nil {
		t.Fatal("boot-once profile reactivated")
	}
	if ok, err := startBootOnce(e, cfg, s, false); ok || err != nil {
		t.Fatal("boot consumed receipt replayed", ok, err)
	}
}
