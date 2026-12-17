package tuning

import (
	"errors"
	"os/exec"
	"strconv"
	"strings"
	"testing"
)

const gov1 = "/sys/devices/system/cpu/cpu1/cpufreq/scaling_governor"
const gov2 = "/sys/devices/system/cpu/cpu2/cpufreq/scaling_governor"
const online1 = "/sys/devices/system/cpu/cpu1/online"

type r11fCPU struct {
	*fakeRunner
	alias, ignore, requireOnline bool
	writes                       []string
}

func (r *r11fCPU) Read(p string) (string, error) {
	p = fixtureGovernorAlias(r.files, p)
	if r.requireOnline && p == gov1 && r.files[online1] != "1" {
		return "", errors.New("offline governor inaccessible")
	}
	return r.fakeRunner.Read(p)
}
func (r *r11fCPU) Write(p, v string) error {
	p = fixtureGovernorAlias(r.files, p)
	r.writes = append(r.writes, p+"="+v)
	if r.ignore {
		return nil
	}
	if r.requireOnline && p == gov1 && r.files[online1] != "1" {
		return errors.New("offline governor inaccessible")
	}
	if r.alias && (p == gov1 || p == gov2) {
		r.files[gov1] = v
		r.files[gov2] = v
		return nil
	}
	return r.fakeRunner.Write(p, v)
}
func TestR11FSharedGovernorPreimagesBeforeFirstWrite(t *testing.T) {
	r := &r11fCPU{fakeRunner: &fakeRunner{files: map[string]string{gov1: "schedutil", gov2: "schedutil", policyRoot + "/policy1/related_cpus": "1 2"}}, alias: true}
	e := New(r)
	e.SetJournal(func(next map[string]string) error {
		if len(r.writes) == 0 && len(next) != 1 {
			t.Fatal("partial WAL before shared policy write")
		}
		return nil
	})
	ev := safeEvent()
	ev.HandleCores = "cpu1 cpu2"
	if _, err := e.Apply(ev, false); err != nil {
		t.Fatal(err)
	}
	if recordOld("file:"+gov1, e.Snapshot()["file:"+gov1]) != "schedutil" || !strings.Contains(e.Snapshot()["file:"+gov1], ":policy1:1,2:") {
		t.Fatal(e.Snapshot())
	}
	if _, err := e.Restore(ev); err != nil {
		t.Fatal(err)
	}
	if r.files[gov1] != "schedutil" || r.files[gov2] != "schedutil" || len(e.Snapshot()) != 0 {
		t.Fatal(r.files, e.Snapshot())
	}
}
func TestR11FCPUOnlineBeforeGovernor(t *testing.T) {
	r := &r11fCPU{fakeRunner: &fakeRunner{files: map[string]string{gov1: "powersave", online1: "0"}}, requireOnline: true}
	e := New(r)
	e.LoadSnapshot(map[string]string{"file:" + gov1: fixtureBoundRecord(e, "file:"+gov1, "schedutil"), "file:" + online1: fixtureBoundRecord(e, "file:"+online1, "1")})
	if _, err := e.Restore(safeEvent()); err != nil {
		t.Fatal(err)
	}
	if len(r.writes) != 2 || r.writes[0] != online1+"=1" || r.files[gov1] != "schedutil" {
		t.Fatal(r.writes)
	}
}
func TestR11FCPUFalseSuccessAndExternalDrift(t *testing.T) {
	r := &r11fCPU{fakeRunner: &fakeRunner{files: map[string]string{gov1: "powersave"}}, ignore: true}
	e := New(r)
	e.LoadSnapshot(map[string]string{"file:" + gov1: fixtureBoundRecord(e, "file:"+gov1, "schedutil")})
	if _, err := e.Restore(safeEvent()); err == nil || len(e.Snapshot()) != 1 {
		t.Fatal("false success released record")
	}
	r.files[gov1] = "performance"
	r.ignore = false
	r.writes = nil
	if _, err := e.Restore(safeEvent()); err == nil || len(r.writes) != 0 || len(e.Snapshot()) != 1 {
		t.Fatal("external state overwritten")
	}
	r.files[gov1] = "schedutil"
	if _, err := e.Restore(safeEvent()); err != nil || len(r.writes) != 0 || len(e.Snapshot()) != 0 {
		t.Fatal("already restored value rewritten", err)
	}
}
func TestR11FUnknownBulkRecordRefusesBeforeWriting(t *testing.T) {
	r := &r11fCPU{fakeRunner: &fakeRunner{files: map[string]string{gov1: "powersave"}}}
	e := New(r)
	e.LoadSnapshot(map[string]string{"file:" + gov1: "schedutil", "file:/sys/devices/system/cpu/../../malicious/online": "1"})
	if _, err := e.Restore(safeEvent()); err == nil || len(r.writes) != 0 {
		t.Fatal("invalid key accepted")
	}
}
func TestR11FProcessDriftAndPriorBoot(t *testing.T) {
	r := r01eNewRunner()
	e := New(r)
	if err := e.renice("771", 10); err != nil {
		t.Fatal(err)
	}
	key := "nice:771@123456"
	record := e.Snapshot()[key]
	if _, err := r.Run("renice", "12", "-p", "771"); err != nil {
		t.Fatal(err)
	}
	r.calls = nil
	if _, err := e.Restore(safeEvent()); err == nil || len(e.Snapshot()) != 1 || r01eRan(r.calls, "renice 0 -p 771") {
		t.Fatal("external priority overwritten")
	}
	r.files["/proc/sys/kernel/random/boot_id"] = "99999999-2222-3333-4444-555555555555"
	if _, err := e.Restore(safeEvent()); err != nil || len(e.Snapshot()) != 0 || r01eRan(r.calls, "renice 0 -p 771") {
		t.Fatal("prior boot priority reused", err)
	}
	if !strings.HasPrefix(record, "0:10:") {
		t.Fatal(record)
	}
}
func TestR11FLegacyLivePriorityRequiresReconciliation(t *testing.T) {
	r := r01eNewRunner()
	_, _ = r.Run("renice", "10", "-p", "771")
	e := New(r)
	e.LoadSnapshot(map[string]string{"nice:771@123456": "0"})
	if _, err := e.Restore(safeEvent()); err == nil || len(e.Snapshot()) != 1 || r01eRan(r.calls, "renice 0 -p 771") {
		t.Fatal("unproven legacy target restored")
	}
}

type r11fNoopDoze struct{ *fakeRunner }

func (r *r11fNoopDoze) Run(n string, a ...string) (string, error) {
	if n == "dumpsys" && len(a) > 1 && a[1] == "unforce" {
		return "", nil
	}
	return r.fakeRunner.Run(n, a...)
}
func TestR11FDozeReadbackFailureRetainsWAL(t *testing.T) {
	r := &r11fNoopDoze{&fakeRunner{files: map[string]string{}}}
	e := New(r)
	ev := safeEvent()
	ev.Doze = "deep"
	if _, err := e.Apply(ev, false); err != nil {
		t.Fatal(err)
	}
	if _, err := e.Restore(ev); err == nil || !strings.HasPrefix(e.Snapshot()["doze:owned"], "unforce:") {
		t.Fatal("unforce without readback accepted")
	}
	r.forced = false
	if _, err := e.Restore(ev); err != nil || len(e.Snapshot()) != 0 {
		t.Fatal("already restored Doze not reconciled", err)
	}
}

// Real isolated subprocess: lower priority of our own child, then reap it.
// No unrelated process, Android command, or privileged priority increase.
func TestR11FOwnedProcessExitRecovery(t *testing.T) {
	if _, err := exec.LookPath("renice"); err != nil {
		t.Skip("renice unavailable")
	}
	cmd := exec.Command("sleep", "30")
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	defer func() { _ = cmd.Process.Kill(); _ = cmd.Wait() }()
	pid := strconv.Itoa(cmd.Process.Pid)
	e := New(SystemRunner{})
	identity, err := e.readProcessIdentity(pid)
	if err != nil {
		t.Fatal(err)
	}
	old, _ := strconv.Atoi(identity.nice)
	if old >= 19 {
		t.Skip("child already at maximum nice")
	}
	if err = e.renice(pid, old+1); err != nil {
		t.Fatal(err)
	}
	if len(e.Snapshot()) != 1 {
		t.Fatal("missing recovery record")
	}
	if err = cmd.Process.Kill(); err != nil {
		t.Fatal(err)
	}
	_ = cmd.Wait()
	recovered := New(SystemRunner{})
	recovered.LoadSnapshot(e.Snapshot())
	if _, err = recovered.Restore(safeEvent()); err != nil || len(recovered.Snapshot()) != 0 {
		t.Fatal("owned child exit not reconciled", err)
	}
}
