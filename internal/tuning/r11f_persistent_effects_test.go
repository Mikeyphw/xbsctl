package tuning

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// Model the complete package state separately from command exit codes.
type settingFixture struct {
	*fakeRunner
	mode       string
	suspended  bool
	owners     string
	generation string
	noOp       string
	crash      string
}

func newSettingFixture() *settingFixture {
	return &settingFixture{fakeRunner: &fakeRunner{files: map[string]string{}}, mode: "0", generation: "12"}
}
func (f *settingFixture) Run(n string, a ...string) (string, error) {
	cmd := strings.TrimSpace(n + " " + strings.Join(a, " "))
	if f.noOp == cmd {
		f.calls = append(f.calls, cmd)
		return "Success", nil
	}
	switch cmd {
	case "dumpsys package com.google.android.gms", "dumpsys package app.one":
		f.calls = append(f.calls, cmd)
		pkg := a[1]
		mode := f.mode
		if pkg == "app.one" {
			mode = "0"
		}
		s := fixturePackage(pkg, mode, pkg == "app.one" && f.suspended)
		s = strings.Replace(s, "versionCode=12", "versionCode="+f.generation, 1)
		if pkg == "app.one" && f.suspended && f.owners != "" {
			s = strings.Replace(s, "suspendingPackage=<0>root dialogInfo=null", f.owners, 1)
		}
		return s, nil
	case "pm list packages -e --user 0 com.google.android.gms", "pm list packages -d --user 0 com.google.android.gms":
		f.calls = append(f.calls, cmd)
		if (a[2] == "-e") == (f.mode == "0" || f.mode == "1") {
			return "package:com.google.android.gms\n", nil
		}
		return "", nil
	case "pm disable --user 0 com.google.android.gms":
		f.mode = "2"
	case "pm enable --user 0 com.google.android.gms":
		f.mode = "1"
	case "pm default-state --user 0 com.google.android.gms":
		f.mode = "0"
	case "pm suspend --user 0 app.one":
		f.suspended = true
	case "pm unsuspend --user 0 app.one":
		f.suspended = false
		f.owners = ""
	}
	out, err := f.fakeRunner.Run(n, a...)
	if err == nil && cmd == f.crash {
		panic("after-setting-write")
	}
	return out, err
}
func TestR11FPriorityRuleOverlap(t *testing.T) {
	for i := 0; i < 20; i++ {
		f := &fakeRunner{files: map[string]string{}}
		e := New(f)
		ev := safeEvent()
		ev.HandleApps = "nice"
		ev.HandleGMS = "nice"
		ev.HandleProc = true
		ev.ProcFile = filepath.Join(t.TempDir(), "proc")
		if err := os.WriteFile(ev.ProcFile, []byte("app.one 7\ncom.google.android.gms 8\n"), 0600); err != nil {
			t.Fatal(err)
		}
		if _, err := e.Apply(ev, false); err != nil {
			t.Fatal(err)
		}
		if f.priorities["101"] != "7" || f.priorities["202"] != "8" || hasExactCall(f.calls, "renice 19 -p 101") || hasExactCall(f.calls, "renice 19 -p 202") {
			t.Fatalf("wrong priority resolution: %v", f.calls)
		}
		if err := e.Maintain(ev); err != nil {
			t.Fatal(err)
		}
		if _, err := e.Restore(ev); err != nil {
			t.Fatal(err)
		}
		if f.priorities["101"] != "0" || f.priorities["202"] != "0" || len(e.Snapshot()) != 0 {
			t.Fatal("priority restoration failed")
		}
	}
}

type aliasRunner struct{ *fakeRunner }

func (f aliasRunner) Run(n string, a ...string) (string, error) {
	if n == "pidof" {
		return "101 101", nil
	}
	return f.fakeRunner.Run(n, a...)
}
func TestR11FPriorityAliasesAndDuplicateRules(t *testing.T) {
	f := &fakeRunner{files: map[string]string{}}
	e := New(aliasRunner{f})
	if err := e.applyPriorityRules(map[string]int{"broad": 19}, map[string]int{"alias1": 4, "alias2": 11}); err != nil {
		t.Fatal(err)
	}
	if f.priorities["101"] != "11" {
		t.Fatalf("alias conflict: %v", f.calls)
	}
	count := 0
	for _, c := range f.calls {
		if strings.HasPrefix(c, "renice ") {
			count++
		}
	}
	if count != 1 {
		t.Fatalf("duplicate write: %v", f.calls)
	}
	p := filepath.Join(t.TempDir(), "rules")
	os.WriteFile(p, []byte("alias1 4\nalias1 7\n"), 0600)
	if _, err := readProc(p); err == nil {
		t.Fatal("conflicting duplicate accepted")
	}
}
func TestR11FGMSRestoresDefaultAndExplicitMode(t *testing.T) {
	for _, mode := range []string{"0", "1"} {
		t.Run(mode, func(t *testing.T) {
			f := newSettingFixture()
			f.mode = mode
			e := New(f)
			ev := safeEvent()
			ev.HandleGMS = "kill"
			if _, err := e.Apply(ev, false); err != nil {
				t.Fatal(err)
			}
			if f.mode != "2" {
				t.Fatal("not disabled")
			}
			rec, err := decodeSetting("gms-enabled", e.Snapshot()["gms-enabled"])
			if err != nil || rec.old != mode {
				t.Fatalf("wrong mode record %v %v", rec, err)
			}
			if _, err = e.Restore(ev); err != nil {
				t.Fatal(err)
			}
			if f.mode != mode || len(e.Snapshot()) != 0 {
				t.Fatal("original mode lost")
			}
		})
	}
}
func TestR11FSettingFalseSuccessRetainsJournal(t *testing.T) {
	for _, tc := range []struct {
		key, apply, restore string
		configure           func(*Event)
	}{
		{"gms-enabled", "pm disable --user 0 com.google.android.gms", "pm default-state --user 0 com.google.android.gms", func(e *Event) { e.HandleGMS = "kill" }},
		{"low_ram", "resetprop -n ro.config.low_ram true", "resetprop -n ro.config.low_ram false", func(e *Event) { e.LowRAM = true }},
		{"wifi-enabled", "svc wifi disable", "svc wifi enable", func(e *Event) { e.KillWiFi = true }},
		{"suspend:user0:app.one", "pm suspend --user 0 app.one", "pm unsuspend --user 0 app.one", func(e *Event) { *e = suspensionEvent(t) }},
	} {
		t.Run(tc.key, func(t *testing.T) {
			f := newSettingFixture()
			ev := safeEvent()
			tc.configure(&ev)
			e := New(f)
			f.noOp = tc.apply
			if _, err := e.Apply(ev, false); err == nil || e.Snapshot()[tc.key] == "" {
				t.Fatalf("false apply accepted: %v", e.Snapshot())
			}
			f.noOp = ""
			if _, err := e.Restore(ev); err != nil {
				t.Fatal(err)
			}
			if _, err := e.Apply(ev, false); err != nil {
				t.Fatal(err)
			}
			f.noOp = tc.restore
			if _, err := e.Restore(ev); err == nil || e.Snapshot()[tc.key] == "" {
				t.Fatal("false restoration released WAL")
			}
			f.noOp = ""
			if _, err := e.Restore(ev); err != nil || len(e.Snapshot()) != 0 {
				t.Fatalf("retry: %v %v", err, e.Snapshot())
			}
		})
	}
}
func TestR11FPersistentEffectsAcrossBoot(t *testing.T) {
	f := newSettingFixture()
	e := New(f)
	ev := suspensionEvent(t)
	ev.HandleGMS = "kill"
	ev.KillWiFi = true
	ev.LowRAM = true
	if _, err := e.Apply(ev, false); err != nil {
		t.Fatal(err)
	}
	f.files["/proc/sys/kernel/random/boot_id"] = "22222222-2222-3333-4444-555555555555"
	f.calls = nil
	n := New(f)
	n.LoadSnapshot(e.Snapshot())
	if _, err := n.Restore(ev); err == nil {
		t.Fatal("persistent effects incorrectly retired")
	}
	if len(n.Snapshot()) != 3 || n.Snapshot()["low_ram"] != "" {
		t.Fatalf("wrong retained state %v", n.Snapshot())
	}
	for _, c := range f.calls {
		if strings.HasPrefix(c, "svc wifi enable") || strings.HasPrefix(c, "resetprop") || strings.HasPrefix(c, "pm default-state") || strings.HasPrefix(c, "pm unsuspend") {
			t.Fatalf("cross boot write: %v", f.calls)
		}
	}
	f.wifiDisabled = false
	f.suspended = false
	f.mode = "0"
	if _, err := n.Restore(ev); err != nil || len(n.Snapshot()) != 0 {
		t.Fatalf("already restored persistent values not released: %v %v", err, n.Snapshot())
	}
}
func TestR11FPackageReplacementAndForeignSuspension(t *testing.T) {
	f := newSettingFixture()
	e := New(f)
	ev := suspensionEvent(t)
	if _, err := e.Apply(ev, false); err != nil {
		t.Fatal(err)
	}
	for _, change := range []string{"replacement", "foreign", "mixed"} {
		t.Run(change, func(t *testing.T) {
			f.generation = "12"
			f.owners = ""
			switch change {
			case "replacement":
				f.generation = "13"
			case "foreign":
				f.owners = "suspendingPackage=<0>device.owner"
			case "mixed":
				f.owners = "suspendingPackage=<0>root\n      suspendingPackage=<0>device.owner"
			}
			f.calls = nil
			if _, err := e.Restore(ev); err == nil || e.Snapshot()["suspend:user0:app.one"] == "" || hasExactCall(f.calls, "pm unsuspend --user 0 app.one") {
				t.Fatalf("unsafe restoration %v %v", err, f.calls)
			}
		})
	}
	f.generation = "12"
	f.owners = ""
	if _, err := e.Restore(ev); err != nil {
		t.Fatal(err)
	}
}
func TestR11FSettingCrashAfterRestoreBeforeRelease(t *testing.T) {
	for _, tc := range []struct {
		key, restore string
		configure    func(*Event)
	}{
		{"gms-enabled", "pm default-state --user 0 com.google.android.gms", func(e *Event) { e.HandleGMS = "kill" }},
		{"low_ram", "resetprop -n ro.config.low_ram false", func(e *Event) { e.LowRAM = true }},
		{"wifi-enabled", "svc wifi enable", func(e *Event) { e.KillWiFi = true }},
		{"suspend:user0:app.one", "pm unsuspend --user 0 app.one", func(e *Event) { *e = suspensionEvent(t) }},
	} {
		t.Run(tc.key, func(t *testing.T) {
			f := newSettingFixture()
			ev := safeEvent()
			tc.configure(&ev)
			e := New(f)
			var wal map[string]string
			e.SetJournal(func(m map[string]string) error { wal = clone(m); return nil })
			if _, err := e.Apply(ev, false); err != nil {
				t.Fatal(err)
			}
			f.crash = tc.restore
			func() {
				defer func() {
					if recover() != "after-setting-write" {
						t.Fatal("crash not reached")
					}
				}()
				e.Restore(ev)
			}()
			if wal[tc.key] == "" {
				t.Fatal("crash lost WAL")
			}
			f.crash = ""
			f.calls = nil
			n := New(f)
			n.LoadSnapshot(wal)
			if _, err := n.Restore(ev); err != nil || len(n.Snapshot()) != 0 {
				t.Fatalf("resume %v %v", err, n.Snapshot())
			}
			if hasExactCall(f.calls, tc.restore) {
				t.Fatal("replayed already-restored operation")
			}
		})
	}
}
func TestR11FLegacyAndJournalReleaseFailure(t *testing.T) {
	f := newSettingFixture()
	e := New(f)
	ev := safeEvent()
	ev.KillWiFi = true
	f.wifiDisabled = true
	e.LoadSnapshot(map[string]string{"wifi-enabled": "true"})
	if _, err := e.Restore(ev); err == nil || hasExactCall(f.calls, "svc wifi enable") {
		t.Fatal("legacy mutation authorized")
	}
	f.wifiDisabled = false
	if _, err := e.Restore(ev); err != nil {
		t.Fatal(err)
	}
	if _, err := e.Apply(ev, false); err != nil {
		t.Fatal(err)
	}
	e.SetJournal(func(map[string]string) error { return errors.New("disk unavailable") })
	if _, err := e.Restore(ev); err == nil || e.Snapshot()["wifi-enabled"] == "" || f.wifiDisabled {
		t.Fatal("lost journal after restored value")
	}
	e.SetJournal(nil)
	f.calls = nil
	if _, err := e.Restore(ev); err != nil || hasExactCall(f.calls, "svc wifi enable") {
		t.Fatal("replayed restored Wi-Fi")
	}
}
func TestR11FPackageObservationActiveSectionAndOtherUsers(t *testing.T) {
	f := newSettingFixture()
	raw := fixturePackage(gmsPackage, "1", false)
	raw = strings.Replace(raw, "    firstInstallTime=2026-01-01 12:00:00\n", "", 1) + "      firstInstallTime=2026-01-01 12:00:00\n    User 10: installed=true suspended=true enabled=3\n      firstInstallTime=2026-02-01 12:00:00\n      suspendingPackage=<10>root\nHidden system packages:\n" + fixturePackage(gmsPackage, "2", true)
	r := &probeOverrideRunner{fakeRunner: f.fakeRunner, probes: map[string]string{"dumpsys package " + gmsPackage: raw}}
	p, err := New(r).observePackage(gmsPackage)
	if err != nil || p.enabled != "1" || p.suspended || len(p.suspendOwners) != 0 {
		t.Fatalf("active user parsing: %+v %v", p, err)
	}
}

func TestR11FPriorityRetargetPreservesOriginalAndWAL(t *testing.T) {
	f := &fakeRunner{files: map[string]string{}}
	e := New(aliasRunner{f})
	if err := e.applyPriorityRules(map[string]int{"app": 19}, nil); err != nil {
		t.Fatal(err)
	}
	if err := e.applyPriorityRules(nil, map[string]int{"explicit": 6}); err != nil {
		t.Fatal(err)
	}
	if f.priorities["101"] != "6" || !strings.HasPrefix(e.Snapshot()["nice:101@12345"], "0:6:") {
		t.Fatalf("retarget lost original %v %v", f.priorities, e.Snapshot())
	}
	if _, err := e.Restore(safeEvent()); err != nil || f.priorities["101"] != "0" || len(e.Snapshot()) != 0 {
		t.Fatalf("restore: %v %v", err, e.Snapshot())
	}
}

func TestR11FWiFiPersistedStateAndAirplaneMode(t *testing.T) {
	for _, pair := range [][2]string{{"0", "0"}, {"1", "1"}, {"2", "0"}, {"3", "1"}, {"null", "0"}} {
		f := &fakeRunner{files: map[string]string{}}
		r := &probeOverrideRunner{fakeRunner: f, probes: map[string]string{"settings get global wifi_on": pair[0], "settings get global airplane_mode_on": pair[1]}}
		ev := safeEvent()
		ev.KillWiFi = true
		e := New(r)
		if _, err := e.Apply(ev, false); err == nil || hasExactCall(f.calls, "svc wifi disable") || len(e.Snapshot()) != 0 {
			t.Fatalf("ambiguous Wi-Fi accepted: %v %v", pair, f.calls)
		}
	}
}

func TestR11FMultipleBootPartialRecovery(t *testing.T) {
	f := newSettingFixture()
	ev := suspensionEvent(t)
	ev.HandleGMS = "kill"
	ev.KillWiFi = true
	ev.LowRAM = true
	e := New(f)
	if _, err := e.Apply(ev, false); err != nil {
		t.Fatal(err)
	}
	wal := e.Snapshot()
	for i, boot := range []string{"22222222-2222-3333-4444-555555555555", "33333333-2222-3333-4444-555555555555", "44444444-2222-3333-4444-555555555555"} {
		f.files["/proc/sys/kernel/random/boot_id"] = boot
		if i == 1 {
			f.wifiDisabled = false
		}
		if i == 2 {
			f.mode = "0"
		}
		f.calls = nil
		n := New(f)
		n.LoadSnapshot(wal)
		if _, err := n.Restore(ev); err == nil {
			t.Fatal("unresolved suspension accepted")
		}
		wal = n.Snapshot()
		if len(wal) != 3-i {
			t.Fatalf("boot %d: %v", i, wal)
		}
		for _, c := range []string{"svc wifi enable", "pm default-state --user 0 com.google.android.gms", "pm unsuspend --user 0 app.one", "resetprop -n ro.config.low_ram false"} {
			if hasExactCall(f.calls, c) {
				t.Fatalf("stale write: %s", c)
			}
		}
	}
	f.suspended = false
	n := New(f)
	n.LoadSnapshot(wal)
	if _, err := n.Restore(ev); err != nil || len(n.Snapshot()) != 0 {
		t.Fatalf("final reconciliation: %v", err)
	}
}

type bootFlipRunner struct {
	*settingFixture
	armed bool
}

func (f *bootFlipRunner) Run(n string, a ...string) (string, error) {
	out, err := f.settingFixture.Run(n, a...)
	if f.armed && n == "dumpsys" && len(a) > 1 && a[0] == "package" {
		f.files["/proc/sys/kernel/random/boot_id"] = "22222222-2222-3333-4444-555555555555"
		f.armed = false
	}
	return out, err
}
func TestR11FBootChangesDuringOriginalObservation(t *testing.T) {
	f := &bootFlipRunner{settingFixture: newSettingFixture()}
	e := New(f)
	ev := safeEvent()
	ev.HandleGMS = "kill"
	if _, err := e.Apply(ev, false); err != nil {
		t.Fatal(err)
	}
	f.mode = "0"
	f.armed = true
	f.calls = nil
	if _, err := e.Restore(ev); err == nil || e.Snapshot()["gms-enabled"] == "" {
		t.Fatal("released record on cross-boot observation")
	}
	if hasExactCall(f.calls, "pm default-state --user 0 com.google.android.gms") {
		t.Fatal("unexpected write")
	}
	if _, err := e.Restore(ev); err != nil || len(e.Snapshot()) != 0 {
		t.Fatalf("retry: %v", err)
	}
}

func TestR11FPartialReleaseFailureAndExternalConflict(t *testing.T) {
	f := newSettingFixture()
	ev := suspensionEvent(t)
	ev.HandleGMS = "kill"
	ev.KillWiFi = true
	e := New(f)
	var wal map[string]string
	e.SetJournal(func(m map[string]string) error { wal = clone(m); return nil })
	if _, err := e.Apply(ev, false); err != nil {
		t.Fatal(err)
	}
	f.owners = "suspendingPackage=<0>device.owner"
	e.SetJournal(func(m map[string]string) error {
		if _, ok := m["gms-enabled"]; !ok {
			return errors.New("interrupted journal commit")
		}
		wal = clone(m)
		return nil
	})
	if _, err := e.Restore(ev); err == nil {
		t.Fatal("expected partial failure")
	}
	if f.mode != "0" || f.wifiDisabled || !f.suspended || len(wal) != 2 {
		t.Fatalf("unexpected partial state: %v", wal)
	}
	n := New(f)
	n.LoadSnapshot(wal)
	n.SetJournal(func(m map[string]string) error { wal = clone(m); return nil })
	f.calls = nil
	if _, err := n.Restore(ev); err == nil || len(wal) != 1 {
		t.Fatalf("partial reconciliation: %v %v", err, wal)
	}
	for _, c := range []string{"pm default-state --user 0 com.google.android.gms", "svc wifi enable", "pm unsuspend --user 0 app.one"} {
		if hasExactCall(f.calls, c) {
			t.Fatalf("replayed or foreign write: %s", c)
		}
	}
}
