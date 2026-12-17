package tuning

import (
	"strings"
	"testing"
)

const related1 = policyRoot + "/policy1/related_cpus"
const bootFile = "/proc/sys/kernel/random/boot_id"
const nextBoot = "99999999-2222-3333-4444-555555555555"

func sharedFixture() *r11fCPU {
	return &r11fCPU{fakeRunner: &fakeRunner{files: map[string]string{gov1: "schedutil", gov2: "schedutil", related1: "1 2", online1: "1", cpuRoot + "/cpu2/online": "1"}}, alias: true}
}
func TestR11FUnselectedSiblingSharesCanonicalRecord(t *testing.T) {
	r := sharedFixture()
	e := New(r)
	ev := safeEvent()
	ev.HandleCores = "cpu2"
	e.SetJournal(func(m map[string]string) error {
		if len(r.writes) == 0 {
			rec, err := decodeCPURecord("file:"+gov1, m["file:"+gov1])
			if err != nil || rec.Members != "1,2" || rec.Policy != "policy1" || len(rec.Topology) != 64 || len(rec.Boot) != 64 || len(m) != 1 {
				t.Fatalf("incomplete WAL before write: %v %v", m, err)
			}
		}
		return nil
	})
	if _, err := e.Apply(ev, false); err != nil {
		t.Fatal(err)
	}
	if len(r.writes) != 1 || r.files[gov1] != "powersave" || r.files[gov2] != "powersave" {
		t.Fatal(r.writes, r.files)
	}
	// Selecting the other alias must not replace the original preimage.
	ev.HandleCores = "cpu1"
	if _, err := e.Apply(ev, false); err != nil {
		t.Fatal(err)
	}
	if len(e.Snapshot()) != 1 || len(r.writes) != 1 || recordOld("file:"+gov1, e.Snapshot()["file:"+gov1]) != "schedutil" {
		t.Fatal(e.Snapshot(), r.writes)
	}
	fresh := New(r)
	fresh.LoadSnapshot(e.Snapshot())
	if _, err := fresh.Restore(ev); err != nil {
		t.Fatal(err)
	}
	if len(r.writes) != 2 || r.files[gov1] != "schedutil" || r.files[gov2] != "schedutil" || len(fresh.Snapshot()) != 0 {
		t.Fatal(r.writes, fresh.Snapshot())
	}
}
func TestR11FTopologyDriftRefusesBeforeAnyRestoration(t *testing.T) {
	for _, kind := range []string{"members", "present", "possible", "foreign-policy", "overlap", "malformed"} {
		t.Run(kind, func(t *testing.T) {
			r := sharedFixture()
			e := New(r)
			ev := safeEvent()
			ev.HandleCores = "cpu2"
			ev.DisableCores = "cpu1"
			if _, err := e.Apply(ev, false); err != nil {
				t.Fatal(err)
			}
			snapshot := e.Snapshot()
			r.writes = nil
			switch kind {
			case "members":
				r.files[related1] = "1"
			case "present":
				r.files[cpuRoot+"/present"] = "0-2"
			case "possible":
				r.files[cpuRoot+"/possible"] = "0-4"
			case "foreign-policy":
				r.files[policyRoot+"/policy3/related_cpus"] = "3"
			case "overlap":
				r.files[policyRoot+"/policy3/related_cpus"] = "2 3"
			case "malformed":
				r.files[related1] = "1 1"
			}
			fresh := New(r)
			fresh.LoadSnapshot(snapshot)
			if _, err := fresh.Restore(ev); err == nil || len(r.writes) != 0 || len(fresh.Snapshot()) != 2 {
				t.Fatalf("unsafe recovery: %v %v %v", err, r.writes, fresh.Snapshot())
			}
		})
	}
}
func TestR11FHotplugDoesNotChangeStablePolicyBinding(t *testing.T) {
	r := sharedFixture()
	e := New(r)
	ev := safeEvent()
	ev.HandleCores = "cpu2"
	ev.DisableCores = "cpu1"
	if _, err := e.Apply(ev, false); err != nil {
		t.Fatal(err)
	}
	r.files[policyRoot+"/policy1/affected_cpus"] = "2" // online membership is not topology
	rec, err := decodeCPURecord("file:"+online1, e.Snapshot()["file:"+online1])
	if err != nil || rec.Members != "1,2" {
		t.Fatal(rec, err)
	}
	r.writes = nil
	if _, err = e.Restore(ev); err != nil {
		t.Fatal(err)
	}
	if len(r.writes) != 2 || r.writes[0] != online1+"=1" || r.files[gov2] != "schedutil" {
		t.Fatal(r.writes, r.files)
	}
}
func TestR11FPriorBootRetiresCPUAndDozeWithoutMutation(t *testing.T) {
	r := sharedFixture()
	e := New(r)
	ev := safeEvent()
	ev.HandleCores = "cpu2"
	ev.DisableCores = "cpu1"
	ev.Doze = "deep"
	if _, err := e.Apply(ev, false); err != nil {
		t.Fatal(err)
	}
	snapshot := e.Snapshot()
	// New boot may have independently chosen the same applied values, or
	// different topology. Neither is authorization to restore the old boot.
	r.files[bootFile] = nextBoot
	r.files[related1] = "1"
	r.files[gov1] = "performance"
	r.files[online1] = "0"
	r.forced = true
	r.writes = nil
	r.calls = nil
	fresh := New(r)
	fresh.LoadSnapshot(snapshot)
	result, err := fresh.Restore(ev)
	if err != nil || len(fresh.Snapshot()) != 0 || len(r.writes) != 0 || len(r.calls) != 0 || !r.forced || r.files[gov1] != "performance" || r.files[online1] != "0" {
		t.Fatal(result, err, r.writes, r.calls, fresh.Snapshot())
	}
	n := 0
	for _, out := range result.Outcomes {
		if out.State == "prior_boot_retired" {
			n++
		}
	}
	if n != 3 {
		t.Fatal(result.Outcomes)
	}
}
func TestR11FLegacyCPUAndDozeNeverOverwriteLiveEffects(t *testing.T) {
	r := sharedFixture()
	r.files[gov1] = "powersave"
	r.forced = true
	e := New(r)
	e.LoadSnapshot(map[string]string{"file:" + gov1: "schedutil", "doze:owned": "unforce"})
	if _, err := e.Restore(safeEvent()); err == nil || len(r.writes) != 0 || len(e.Snapshot()) != 2 {
		t.Fatal(err, e.Snapshot())
	}
	r.files[gov1] = "schedutil"
	if _, err := e.Restore(safeEvent()); err == nil || !r.forced || len(e.Snapshot()) != 1 {
		t.Fatal(err, e.Snapshot())
	}
	r.forced = false
	if _, err := e.Restore(safeEvent()); err != nil || len(e.Snapshot()) != 0 {
		t.Fatal(err, e.Snapshot())
	}
	if strings.Contains(strings.Join(r.calls, "\n"), "deviceidle unforce") {
		t.Fatal(r.calls)
	}
}
func TestR11FInvalidBootBlocksCPUAndDozeApply(t *testing.T) {
	for _, kind := range []string{"cpu", "doze"} {
		t.Run(kind, func(t *testing.T) {
			r := sharedFixture()
			r.files[bootFile] = "invalid"
			e := New(r)
			ev := safeEvent()
			if kind == "cpu" {
				ev.HandleCores = "cpu2"
			} else {
				ev.Doze = "deep"
			}
			if _, err := e.Apply(ev, false); err == nil || len(r.writes) != 0 || len(r.calls) != 0 || len(e.Snapshot()) != 0 {
				t.Fatal(err, e.Snapshot())
			}
		})
	}
}
func TestR11FUnknownBootRetainsRecoveryRecords(t *testing.T) {
	r := sharedFixture()
	e := New(r)
	ev := safeEvent()
	ev.HandleCores = "cpu2"
	ev.Doze = "deep"
	if _, err := e.Apply(ev, false); err != nil {
		t.Fatal(err)
	}
	r.files[bootFile] = "invalid"
	r.writes = nil
	r.calls = nil
	if _, err := e.Restore(ev); err == nil || len(e.Snapshot()) != 2 || len(r.writes) != 0 || len(r.calls) != 0 {
		t.Fatal(err, e.Snapshot())
	}
}
func TestR11FNoPolicyProofRefusesGovernor(t *testing.T) {
	r := sharedFixture()
	delete(r.files, gov1)
	delete(r.files, gov2)
	delete(r.files, related1)
	e := New(r)
	ev := safeEvent()
	ev.HandleCores = "cpu2"
	if _, err := e.Apply(ev, false); err == nil || len(r.writes) != 0 || len(e.Snapshot()) != 0 {
		t.Fatal(err, e.Snapshot())
	}
}
