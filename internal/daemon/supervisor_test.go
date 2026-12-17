package daemon

import (
	"crypto/sha256"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"syscall"
	"testing"
	"time"

	"github.com/Mikeyphw/xbsctl/internal/config"
	"github.com/Mikeyphw/xbsctl/internal/tuning"
)

func TestR11DSupervisorPolicyAndLock(t *testing.T) {
	d := t.TempDir()
	f, e := acquireSupervisorLock(d)
	if e != nil {
		t.Fatal(e)
	}
	defer f.Close()
	if second, e := acquireSupervisorLock(d); e == nil {
		second.Close()
		t.Fatal("duplicate supervisor")
	}
	for _, c := range []int{0, 3, 6} {
		if !supervisorTerminal(c, 0) {
			t.Fatal(c)
		}
	}
	for _, c := range []int{1, 2, 137} {
		if supervisorTerminal(c, syscall.SIGKILL) {
			t.Fatal(c)
		}
	}
	if !supervisorTerminal(143, syscall.SIGTERM) {
		t.Fatal("explicit termination retried")
	}
	if moduleEnabled(filepath.Join(d, "missing")) {
		t.Fatal("missing module enabled")
	}
}

func waitSupervisor(t *testing.T, path, boot string, want string, attempt int) supervisorReceipt {
	t.Helper()
	until := time.Now().Add(12 * time.Second)
	for time.Now().Before(until) {
		v, e := readSupervisorReceipt(path, boot)
		if e == nil && v.State == want && v.Attempts == attempt {
			return v
		}
		time.Sleep(25 * time.Millisecond)
	}
	b, _ := os.ReadFile(path)
	t.Fatalf("supervisor did not reach %s/%d: %s", want, attempt, b)
	return supervisorReceipt{}
}

func TestR11DSupervisorActualDaemonRestart(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("real isolated Linux executable fixture; hosted Linux covers")
	}
	cfg, _ := r02bEnv(t)
	cfg["header"].(map[string]any)["dry_run"] = true
	if _, e := config.Save(cfg); e != nil {
		t.Fatal(e)
	}
	dir := t.TempDir()
	module := filepath.Join(dir, "module")
	if e := os.Mkdir(module, 0700); e != nil {
		t.Fatal(e)
	}
	if e := os.WriteFile(filepath.Join(module, "module.prop"), []byte("id=XtremeBS\n"), 0600); e != nil {
		t.Fatal(e)
	}
	t.Setenv("XBS_MODULE_DIR", module)
	binary := filepath.Join(dir, "XtremeBSd")
	build := exec.Command("go", "build", "-o", binary, "../../cmd/XtremeBSd")
	if out, e := build.CombinedOutput(); e != nil {
		t.Fatalf("build supervisor: %v %s", e, out)
	}
	id, e := currentBootID(tuning.New(nil))
	if e != nil {
		t.Fatal(e)
	}
	boot := fmt.Sprintf("%x", sha256.Sum256([]byte(id)))
	path := filepath.Join(config.ResolvePaths().Runtime, "supervisor_v1.json")
	out, e := os.Create(filepath.Join(dir, "out"))
	if e != nil {
		t.Fatal(e)
	}
	defer out.Close()
	cmd := exec.Command(binary, "--supervise")
	cmd.Stdout = out
	cmd.Stderr = out
	if e = cmd.Start(); e != nil {
		t.Fatal(e)
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	finished := false
	defer func() {
		if !finished {
			_ = cmd.Process.Signal(syscall.SIGTERM)
			select {
			case <-done:
			case <-time.After(5 * time.Second):
				_ = cmd.Process.Kill()
				<-done
			}
		}
	}()
	first := waitSupervisor(t, path, boot, "running", 1)
	// Let the child enter the real control loop before sending a crash signal.
	until := time.Now().Add(5 * time.Second)
	for {
		if _, e := os.Stat(config.ResolvePaths().Status); e == nil {
			break
		}
		if time.Now().After(until) {
			t.Fatal("daemon never initialized")
		}
		time.Sleep(20 * time.Millisecond)
	}
	if e := syscall.Kill(first.ChildPID, syscall.SIGKILL); e != nil {
		t.Fatal(e)
	}
	second := waitSupervisor(t, path, boot, "running", 2)
	if second.ChildPID == first.ChildPID {
		t.Fatal("no new daemon")
	}
	// Wait for new status rather than racing signal handler installation.
	time.Sleep(300 * time.Millisecond)
	if e := cmd.Process.Signal(syscall.SIGTERM); e != nil {
		t.Fatal(e)
	}
	select {
	case e := <-done:
		finished = true
		if e != nil {
			b, _ := os.ReadFile(out.Name())
			t.Fatalf("shutdown %v %s", e, b)
		}
	case <-time.After(8 * time.Second):
		t.Fatal("supervisor shutdown timed out")
	}
	waitSupervisor(t, path, boot, "stopped", 2)
	// The durable stop cannot be reinterpreted as a crash on service reinvocation.
	if e := exec.Command(binary, "--supervise").Run(); e == nil {
		t.Fatal("restarted a deliberately stopped daemon")
	}
}
