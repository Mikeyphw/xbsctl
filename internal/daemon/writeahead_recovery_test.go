package daemon

import (
	"errors"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"

	"github.com/Mikeyphw/xbsctl/internal/config"
	"github.com/Mikeyphw/xbsctl/internal/tuning"
)

type recoveryRunner struct {
	files         map[string]string
	fail          bool
	observeOnRun  func(string, []string) error
	preForcedDoze bool
}

func (r *recoveryRunner) Run(name string, args ...string) (string, error) {
	if r.observeOnRun != nil {
		if err := r.observeOnRun(name, args); err != nil {
			return "", err
		}
	}
	// R01E probes existing forced-idle ownership before journaling. This
	// simulated Android runner must return a definite observed state, not "".
	if name == "dumpsys" {
		switch strings.Join(args, " ") {
		case "deviceidle force-idle", "deviceidle force-idle light":
			r.preForcedDoze = true
		case "deviceidle unforce":
			r.preForcedDoze = false
		}
	}
	if name == "dumpsys" && strings.Join(args, " ") == "deviceidle get force" {
		if r.preForcedDoze {
			return "true", nil
		}
		return "false", nil
	}
	return "", nil
}
func (r *recoveryRunner) Read(p string) (string, error) {
	if v, ok := r.files[p]; ok {
		return v, nil
	}
	if p == "/proc/sys/kernel/random/boot_id" {
		return safeBoot, nil
	}
	if p == "/sys/devices/system/cpu/present" || p == "/sys/devices/system/cpu/possible" {
		return "0-3", nil
	}
	if strings.HasPrefix(p, "/sys/devices/system/cpu/cpufreq/policy") && strings.HasSuffix(p, "/related_cpus") {
		return strings.TrimPrefix(filepath.Base(filepath.Dir(p)), "policy"), nil
	}
	p = fixtureAlias(p)
	v, ok := r.files[p]
	if !ok {
		return "", os.ErrNotExist
	}
	return v, nil
}
func (r *recoveryRunner) Write(p, v string) error {
	p = fixtureAlias(p)
	if r.fail {
		return errors.New("injected restore refusal")
	}
	r.files[p] = v
	return nil
}
func fixtureAlias(p string) string {
	if strings.HasPrefix(p, "/sys/devices/system/cpu/cpufreq/policy") && strings.HasSuffix(p, "/scaling_governor") {
		id := strings.TrimPrefix(filepath.Base(filepath.Dir(p)), "policy")
		return "/sys/devices/system/cpu/cpu" + id + "/cpufreq/scaling_governor"
	}
	return p
}
func (r *recoveryRunner) Glob(pattern string) ([]string, error) {
	if pattern == "/sys/devices/system/cpu/cpu[0-9]*" {
		return []string{"/sys/devices/system/cpu/cpu0", "/sys/devices/system/cpu/cpu1", "/sys/devices/system/cpu/cpu2", "/sys/devices/system/cpu/cpu3"}, nil
	}
	if pattern != "/sys/devices/system/cpu/cpufreq/policy[0-9]*" {
		return nil, nil
	}
	var out []string
	for p := range r.files {
		if strings.HasPrefix(p, "/sys/devices/system/cpu/cpu") && strings.HasSuffix(p, "/cpufreq/scaling_governor") {
			id := strings.TrimPrefix(filepath.Base(filepath.Dir(filepath.Dir(p))), "cpu")
			out = append(out, "/sys/devices/system/cpu/cpufreq/policy"+id)
		}
	}
	sort.Strings(out)
	return out, nil
}

// Acquire an actual bound WAL through the production Apply path, then use it
// to exercise daemon restart with an already-mutated simulated kernel.
func fixtureCPUWAL(t *testing.T, values map[string]string) map[string]string {
	t.Helper()
	r := &recoveryRunner{files: map[string]string{}}
	var cores []string
	for p, v := range values {
		r.files[p] = v
		cores = append(cores, filepath.Base(filepath.Dir(filepath.Dir(p))))
	}
	sort.Strings(cores)
	e := tuning.New(r)
	ev := tuning.Event{Name: "fixture", HandleCores: strings.Join(cores, " "), DisableCores: "false", HandleApps: "false", HandleGMS: "false", Doze: "false"}
	if _, err := e.Apply(ev, false); err != nil {
		t.Fatal(err)
	}
	return e.Snapshot()
}

func TestRestartRestoresWALBeforeReapplyingProfiles(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("XBS_RUNTIME_DIR", filepath.Join(dir, "runtime"))
	t.Setenv("XBS_EXTERNAL_ROOT", filepath.Join(dir, "external"))
	const path = "/sys/devices/system/cpu/cpu1/cpufreq/scaling_governor"
	cfg := config.Default()
	previous := &state{Mode: "normal", Active: map[string]bool{}, EffectResults: map[string]any{}}
	if err := persistRuntimeSnapshot(cfg, previous, fixtureCPUWAL(t, map[string]string{path: "schedutil"})); err != nil {
		t.Fatal(err)
	}
	originalData, err := os.ReadFile(runtimeStatePath())
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(originalData), "schedutil") {
		t.Fatal("missing durable original state")
	}
	runner := &recoveryRunner{files: map[string]string{path: "powersave"}}
	engine := tuning.New(runner)
	next := &state{Mode: "normal", Active: map[string]bool{}, EffectResults: map[string]any{}}
	bindEngineJournal(engine, cfg, next)
	if err := recoverRuntimeState(engine, cfg, next, false); err != nil {
		t.Fatal(err)
	}
	if runner.files[path] != "schedutil" {
		t.Fatalf("snapshot not restored: %v", runner.files)
	}
	if len(engine.Snapshot()) != 0 {
		t.Fatal("snapshot not released")
	}
	if _, err := os.Stat(runtimeStatePath()); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("WAL not cleared: %v", err)
	}
}

func TestFailedRestartRestorationRetainsJournal(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("XBS_RUNTIME_DIR", filepath.Join(dir, "runtime"))
	t.Setenv("XBS_EXTERNAL_ROOT", filepath.Join(dir, "external"))
	cfg := config.Default()
	const path = "/sys/devices/system/cpu/cpu1/cpufreq/scaling_governor"
	state1 := &state{Mode: "normal", Active: map[string]bool{}, EffectResults: map[string]any{}}
	if err := persistRuntimeSnapshot(cfg, state1, fixtureCPUWAL(t, map[string]string{path: "schedutil"})); err != nil {
		t.Fatal(err)
	}
	engine := tuning.New(&recoveryRunner{files: map[string]string{path: "powersave"}, fail: true})
	state2 := &state{Mode: "normal", Active: map[string]bool{}, EffectResults: map[string]any{}}
	bindEngineJournal(engine, cfg, state2)
	if err := recoverRuntimeState(engine, cfg, state2, false); err == nil {
		t.Fatal("incomplete restore accepted")
	}
	if !strings.HasSuffix(engine.Snapshot()["file:"+path], ":schedutil") {
		t.Fatal("lost recovery record")
	}
	if _, err := os.Stat(runtimeStatePath()); err != nil {
		t.Fatalf("lost WAL: %v", err)
	}
}

func TestDaemonJournalBarrierBeforeMutation(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("XBS_RUNTIME_DIR", filepath.Join(dir, "runtime"))
	t.Setenv("XBS_EXTERNAL_ROOT", filepath.Join(dir, "external"))
	cfg := config.Default()
	state1 := &state{Mode: "normal", Active: map[string]bool{}, EffectResults: map[string]any{}}
	engine := tuning.New(&recoveryRunner{files: map[string]string{}})
	bindEngineJournal(engine, cfg, state1)
	// This test probes the same durable callback attached to the runtime.
	if err := engineJournalRecord(engine); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(runtimeStatePath())
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(data), "doze:owned") {
		t.Fatal("journal callback did not durably persist")
	}
}

// Use the engine's exposed Apply pathway, never a privileged device command.
func engineJournalRecord(engine *tuning.Engine) error {
	ev := tuning.Event{Name: "unit", HandleCores: "false", DisableCores: "false", HandleApps: "false", HandleGMS: "false", Doze: "light"}
	result, err := engine.Apply(ev, false)
	if err != nil {
		return err
	}
	if !result.Applied {
		return errors.New("synthetic Doze not committed")
	}
	if !strings.HasPrefix(engine.Snapshot()["doze:owned"], "unforce:") {
		return errors.New("snapshot absent")
	}
	return nil
}
