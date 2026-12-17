package tuning

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
)

type fakeRunner struct {
	files        map[string]string
	calls        []string
	fail         string
	forced       bool
	priorities   map[string]string
	wifiDisabled bool
	gmsDisabled  bool
	lowRAM       bool
	suspended    bool
}

func (f *fakeRunner) Run(n string, a ...string) (string, error) {
	c := n + " " + strings.Join(a, " ")
	f.calls = append(f.calls, c)
	if f.fail != "" && strings.Contains(c, f.fail) {
		return "", errors.New("forced")
	}
	if n == "renice" && len(a) == 3 && a[1] == "-p" {
		if f.priorities == nil {
			f.priorities = map[string]string{}
		}
		f.priorities[a[2]] = a[0]
	}
	switch c {
	case "pm list packages -3 --user 0":
		return "package:app.one\npackage:app.keep\n", nil
	case "dumpsys package app.one":
		return fixturePackage("app.one", "0", f.suspended), nil
	case "pidof app.one":
		return "101", nil
	case "pidof com.google.android.gms":
		return "202", nil
	case "pidof netd":
		return "303", nil
	case "getprop ro.config.low_ram":
		return strconv.FormatBool(f.lowRAM), nil
	case "resetprop -n ro.config.low_ram true":
		f.lowRAM = true
	case "resetprop -n ro.config.low_ram false":
		f.lowRAM = false
	case "pm suspend --user 0 app.one":
		f.suspended = true
	case "pm unsuspend --user 0 app.one":
		f.suspended = false
	case "dumpsys package com.google.android.gms":
		mode := "1"
		if f.gmsDisabled {
			mode = "2"
		}
		return fixturePackage(gmsPackage, mode, false), nil
	case "pm disable --user 0 com.google.android.gms":
		f.gmsDisabled = true
	case "pm enable --user 0 com.google.android.gms":
		f.gmsDisabled = false
	case "pm list packages -d --user 0 com.google.android.gms":
		if f.gmsDisabled {
			return "package:com.google.android.gms\n", nil
		}
		return "", nil
	case "pm list packages -e --user 0 com.google.android.gms":
		if !f.gmsDisabled {
			return "package:com.google.android.gms\n", nil
		}
		return "", nil
	case "dumpsys deviceidle force-idle", "dumpsys deviceidle force-idle light":
		f.forced = true
	case "dumpsys deviceidle unforce":
		f.forced = false
	case "dumpsys deviceidle get force":
		if f.forced {
			return "true", nil
		}
		return "false", nil
	case "settings get global airplane_mode_on":
		return "0", nil
	case "settings get global wifi_on":
		if f.wifiDisabled {
			return "0", nil
		}
		return "1", nil
	case "cmd wifi status":
		if f.wifiDisabled {
			return "Wi-Fi is disabled", nil
		}
		return "Wi-Fi is enabled", nil
	case "svc wifi disable":
		f.wifiDisabled = true
	case "svc wifi enable":
		f.wifiDisabled = false
	}
	return "", nil
}
func (f *fakeRunner) Read(p string) (string, error) {
	if p == "/proc/sys/kernel/random/boot_id" {
		if v, ok := f.files[p]; ok {
			return v, nil
		}
		return "11111111-2222-3333-4444-555555555555", nil
	}
	if strings.HasPrefix(p, "/proc/") && strings.HasSuffix(p, "/stat") {
		v := f.priorities[filepath.Base(filepath.Dir(p))]
		if v == "" {
			v = "0"
		}
		return filepath.Base(filepath.Dir(p)) + " (proc) S " + strings.Repeat("0 ", 15) + v + " 0 0 12345", nil
	}
	p = fixtureGovernorAlias(f.files, p)
	if v, ok := fixtureCPURead(f.files, p, "0-3"); ok {
		return v, nil
	}
	v, ok := f.files[p]
	if !ok {
		return "", errors.New("missing " + p)
	}
	return v, nil
}
func (f *fakeRunner) Write(p, v string) error {
	p = fixtureGovernorAlias(f.files, p)
	if f.fail != "" && strings.Contains(p, f.fail) {
		return errors.New("forced")
	}
	f.files[p] = v
	return nil
}
func (f *fakeRunner) Glob(pattern string) ([]string, error) {
	if pattern == policyRoot+"/policy[0-9]*" {
		return fixturePolicies(f.files), nil
	}
	return []string{"/sys/devices/system/cpu/cpu0", "/sys/devices/system/cpu/cpu1", "/sys/devices/system/cpu/cpu2", "/sys/devices/system/cpu/cpu3"}, nil
}
func TestResolveMergesTemplateAndEvent(t *testing.T) {
	cfg := map[string]any{"events": map[string]any{"template": map[string]any{"handle_apps": "nice", "kill_wifi": true}, "manual": map[string]any{"handle_apps": "suspend", "doze": "deep"}}}
	e, err := Resolve(cfg, "manual")
	if err != nil {
		t.Fatal(err)
	}
	if e.HandleApps != "suspend" || !e.KillWiFi || e.Doze != "deep" {
		t.Fatalf("%+v", e)
	}
}
func TestApplyCoversEveryEffectAndCommits(t *testing.T) {
	d := t.TempDir()
	allow := filepath.Join(d, "allow")
	proc := filepath.Join(d, "proc")
	if err := os.WriteFile(allow, []byte("app.keep\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(proc, []byte("netd 10\n"), 0600); err != nil {
		t.Fatal(err)
	}
	f := &fakeRunner{files: map[string]string{}}
	for _, c := range []string{"cpu0", "cpu1", "cpu2", "cpu3"} {
		f.files["/sys/devices/system/cpu/"+c+"/cpufreq/scaling_governor"] = "schedutil"
		if c != "cpu0" {
			f.files["/sys/devices/system/cpu/"+c+"/online"] = "1"
		}
	}
	e := Event{Name: "manual", Allowlist: allow, ProcFile: proc, KeepOnCharge: true, Quit: true, HandleCores: "cpu0", DisableCores: "cpu3", HandleApps: "suspend", HandleGMS: "kill", HandleProc: true, LowRAM: true, Doze: "deep", KillWiFi: true}
	r, err := New(f).Apply(e, false)
	if err != nil {
		t.Fatal(err)
	}
	if !r.Applied {
		t.Fatal("not committed")
	}
	joined := strings.Join(f.calls, "\n")
	for _, want := range []string{"pm suspend --user 0 app.one", "pm disable --user 0 com.google.android.gms", "renice 10 -p 303", "resetprop -n ro.config.low_ram true", "dumpsys deviceidle force-idle", "svc wifi disable"} {
		if !strings.Contains(joined, want) {
			t.Errorf("missing %q in %s", want, joined)
		}
	}
	if f.files["/sys/devices/system/cpu/cpu3/online"] != "0" {
		t.Fatal("cpu3 not disabled")
	}
}
func TestApplyFailureRollsBackAndDoesNotCommit(t *testing.T) {
	f := &fakeRunner{files: map[string]string{"/sys/devices/system/cpu/cpu1/cpufreq/scaling_governor": "schedutil"}, fail: "svc wifi disable"}
	e := Event{Name: "manual", HandleCores: "cpu1", DisableCores: "false", HandleApps: "false", HandleGMS: "false", Doze: "false", KillWiFi: true}
	r, err := New(f).Apply(e, false)
	if err == nil {
		t.Fatal("expected failure")
	}
	if r.Applied {
		t.Fatal("failed plan committed")
	}
	if got := f.files["/sys/devices/system/cpu/cpu1/cpufreq/scaling_governor"]; got != "schedutil" {
		t.Fatalf("rollback=%q", got)
	}
}
func TestRuleFileBounded(t *testing.T) {
	p := filepath.Join(t.TempDir(), "huge")
	if err := os.WriteFile(p, make([]byte, maxRuleBytes+1), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := readLines(p); err == nil {
		t.Fatal("expected bounded read failure")
	}
}

func TestSuspendRequiresAllowlist(t *testing.T) {
	f := &fakeRunner{files: map[string]string{}}
	_, err := New(f).Apply(Event{Name: "manual", HandleCores: "false", DisableCores: "false", HandleApps: "suspend", HandleGMS: "false", Doze: "false"}, false)
	if err == nil || !strings.Contains(err.Error(), "allowlist") {
		t.Fatalf("expected fail-closed allowlist error, got %v", err)
	}
}
func TestPackageSelectionUsesUserAppsPlusExplicitDenylist(t *testing.T) {
	got := filterPackages([]string{"user.one", "user.keep"}, []string{"user.keep"}, []string{"system.target"})
	want := []string{"system.target", "user.one"}
	if strings.Join(got, ",") != strings.Join(want, ",") {
		t.Fatalf("got %v want %v", got, want)
	}
}
func TestResolveCoversAllContractFields(t *testing.T) {
	cfg := map[string]any{"events": map[string]any{"template": map[string]any{"allowlist": "a", "denylist": "d", "proc_file": "p", "keep_on_charge": true, "quit": true, "handle_cores": "cpu0", "disable_cores": "cpu3", "handle_apps": "nice", "handle_gms": "kill", "handle_proc": true, "low_ram": true, "doze": "light", "kill_wifi": true}, "boot": map[string]any{}}}
	e, err := Resolve(cfg, "boot")
	if err != nil {
		t.Fatal(err)
	}
	if e.Allowlist != "a" || e.Denylist != "d" || e.ProcFile != "p" || !e.KeepOnCharge || !e.Quit || e.HandleCores != "cpu0" || e.DisableCores != "cpu3" || e.HandleApps != "nice" || e.HandleGMS != "kill" || !e.HandleProc || !e.LowRAM || e.Doze != "light" || !e.KillWiFi {
		t.Fatalf("%+v", e)
	}
}

func TestSnapshotRoundTripPreservesOriginals(t *testing.T) {
	f := &fakeRunner{files: map[string]string{"/sys/devices/system/cpu/cpu1/cpufreq/scaling_governor": "schedutil"}}
	e := New(f)
	_, err := e.Apply(Event{Name: "manual", HandleCores: "cpu1", DisableCores: "false", HandleApps: "false", HandleGMS: "false", Doze: "false"}, false)
	if err != nil {
		t.Fatal(err)
	}
	snap := e.Snapshot()
	if recordOld("file:/sys/devices/system/cpu/cpu1/cpufreq/scaling_governor", snap["file:/sys/devices/system/cpu/cpu1/cpufreq/scaling_governor"]) != "schedutil" {
		t.Fatalf("snapshot=%v", snap)
	}
	e2 := New(f)
	e2.LoadSnapshot(snap)
	if got := e2.Snapshot(); recordOld("file:/sys/devices/system/cpu/cpu1/cpufreq/scaling_governor", got["file:/sys/devices/system/cpu/cpu1/cpufreq/scaling_governor"]) != "schedutil" {
		t.Fatalf("round trip=%v", got)
	}
}

func fixturePackage(pkg, mode string, suspended bool) string {
	extra := ""
	if suspended {
		extra = "      Suspend params:\n      suspendingPackage=<0>root dialogInfo=null\n"
	}
	return fmt.Sprintf("Packages:\n  Package [%s] (abc):\n    appId=10123\n    codePath=/data/app/test\n    versionCode=12 minSdk=26\n    firstInstallTime=2026-01-01 12:00:00\n    lastUpdateTime=2026-01-01 12:00:00\n    User 0: installed=true suspended=%t enabled=%s\n%s", pkg, suspended, mode, extra)
}
