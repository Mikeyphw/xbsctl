package daemon

import (
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"time"

	"github.com/Mikeyphw/xbsctl/internal/config"
	"github.com/Mikeyphw/xbsctl/internal/tuning"
)

// A finite, durable per-boot launch budget, including supervisor recreation.
// Recovery refusals and deliberate shutdowns never enter the crash retry loop.
const supervisorMaxLaunches = 5

type supervisorReceipt struct {
	Version       int    `json:"version"`
	BootSHA       string `json:"boot_sha256"`
	Attempts      int    `json:"attempts"`
	State         string `json:"state"`
	SupervisorPID int    `json:"supervisor_pid"`
	ChildPID      int    `json:"child_pid"`
	ExitCode      int    `json:"exit_code"`
	Updated       int64  `json:"updated_unix"`
}

type supervisorLock struct {
	file, dir *os.File
	runtime   string
}

func (l *supervisorLock) Close() error { return errors.Join(l.file.Close(), l.dir.Close()) }
func (l *supervisorLock) validRuntime() bool {
	a, e := l.dir.Stat()
	b, x := os.Lstat(l.runtime)
	return e == nil && x == nil && b.IsDir() && os.SameFile(a, b)
}
func acquireSupervisorLock(runtime string) (*supervisorLock, error) {
	// Resolve all existing ancestors before creating the runtime. Open the
	// final directory and then use relative descriptors for private files.
	for p := filepath.Dir(runtime); p != filepath.Dir(p); p = filepath.Dir(p) {
		a, e := os.Lstat(p)
		if e != nil {
			return nil, e
		}
		if !a.IsDir() || a.Mode()&os.ModeSymlink != 0 {
			return nil, errors.New("unsafe supervisor ancestor")
		}
	}
	if err := os.MkdirAll(runtime, 0700); err != nil {
		return nil, err
	}
	dfd, err := syscall.Open(runtime, syscall.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0)
	if err != nil {
		return nil, err
	}
	dir := os.NewFile(uintptr(dfd), runtime)
	keep := false
	defer func() {
		if !keep {
			dir.Close()
		}
	}()
	st, err := dir.Stat()
	if err != nil {
		return nil, err
	}
	owner, ok := st.Sys().(*syscall.Stat_t)
	if !ok || !st.IsDir() || st.Mode().Perm()&0022 != 0 || owner.Uid != uint32(os.Geteuid()) {
		return nil, errors.New("unsafe supervisor runtime")
	}
	fd, err := syscall.Openat(dfd, "xbs-supervisor.lock", syscall.O_RDWR|syscall.O_CREAT|syscall.O_NOFOLLOW|syscall.O_CLOEXEC|syscall.O_NONBLOCK, 0600)
	if err != nil {
		return nil, err
	}
	f := os.NewFile(uintptr(fd), "xbs-supervisor.lock")
	st, err = f.Stat()
	if err != nil {
		f.Close()
		return nil, err
	}
	owner, ok = st.Sys().(*syscall.Stat_t)
	if !ok || !st.Mode().IsRegular() || st.Mode().Perm() != 0600 || owner.Nlink != 1 || owner.Uid != uint32(os.Geteuid()) {
		f.Close()
		return nil, errors.New("unsafe supervisor lock")
	}
	if err = syscall.Flock(fd, syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		f.Close()
		return nil, fmt.Errorf("supervisor already owns runtime: %w", err)
	}
	lock := &supervisorLock{file: f, dir: dir, runtime: runtime}
	if !lock.validRuntime() {
		f.Close()
		return nil, errors.New("supervisor runtime substituted")
	}
	keep = true
	return lock, nil
}

func readSupervisorReceipt(path, bootSHA string) (supervisorReceipt, error) {
	fresh := supervisorReceipt{Version: 1, BootSHA: bootSHA, State: "new"}
	b, err := readPrivateJournal(path, 4096)
	if errors.Is(err, os.ErrNotExist) {
		return fresh, nil
	}
	if err != nil {
		return fresh, err
	}
	var v supervisorReceipt
	if err = json.Unmarshal(b, &v); err != nil {
		return fresh, err
	}
	if v.Version != 1 || !digestValue.MatchString(v.BootSHA) || v.Attempts < 1 || v.Attempts > supervisorMaxLaunches || v.SupervisorPID <= 0 || v.ChildPID < 0 || v.Updated <= 0 {
		return fresh, errors.New("invalid supervisor receipt")
	}
	switch v.State {
	case "starting", "running", "backoff", "stopped", "recovery_required", "exhausted":
	default:
		return fresh, errors.New("invalid supervisor state")
	}
	if (v.State == "running") != (v.ChildPID > 0) {
		return fresh, errors.New("invalid supervisor child identity")
	}
	if v.BootSHA != bootSHA {
		return fresh, nil
	}
	return v, nil
}

func supervisorTerminal(code int, sig syscall.Signal) bool {
	// A config/recovery refusal, normal exit or explicit stop is final. Fixed
	// child argv means exit 2 may be a Go panic, not a user CLI typo.
	return code == 0 || code == 3 || code == 6 || sig == syscall.SIGTERM || sig == syscall.SIGINT || sig == syscall.SIGHUP
}
func moduleEnabled(dir string) bool {
	if !filepath.IsAbs(dir) || filepath.Clean(dir) != dir {
		return false
	}
	st, e := os.Lstat(dir)
	if e != nil || !st.IsDir() {
		return false
	}
	fd, e := syscall.Open(filepath.Join(dir, "module.prop"), syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_CLOEXEC|syscall.O_NONBLOCK, 0)
	if e != nil {
		return false
	}
	f := os.NewFile(uintptr(fd), "module.prop")
	ps, e := f.Stat()
	if e != nil {
		f.Close()
		return false
	}
	owner, ok := ps.Sys().(*syscall.Stat_t)
	if !ok || !ps.Mode().IsRegular() || ps.Mode().Perm()&0022 != 0 || owner.Uid != uint32(os.Geteuid()) || ps.Size() > 4096 {
		f.Close()
		return false
	}
	props, e := io.ReadAll(io.LimitReader(f, 4097))
	f.Close()
	if e != nil || len(props) > 4096 || strings.Count("\n"+string(props)+"\n", "\nid=XtremeBS\n") != 1 {
		return false
	}
	for _, n := range []string{"disable", "remove", "update"} {
		if _, e := os.Lstat(filepath.Join(dir, n)); !errors.Is(e, os.ErrNotExist) {
			return false
		}
	}
	return true
}

// supervise is launched by both managers' common service.sh. No manager CLI,
// privilege escalation, PID-name killing, or automatic reboot is used.
func supervise(stdout, stderr io.Writer) int {
	module := os.Getenv("XBS_MODULE_DIR")
	if !moduleEnabled(module) {
		return 0
	}
	runtimeDir := config.ResolvePaths().Runtime
	lock, err := acquireSupervisorLock(runtimeDir)
	if err != nil {
		fmt.Fprintln(stderr, "XBS supervisor:", err)
		return 6
	}
	defer lock.Close()
	boot, err := currentBootID(tuning.New(nil))
	if err != nil {
		fmt.Fprintln(stderr, "XBS supervisor: boot identity unavailable")
		return 6
	}
	hash := fmt.Sprintf("%x", sha256.Sum256([]byte(boot)))
	path := fmt.Sprintf("/proc/self/fd/%d/supervisor_v1.json", lock.dir.Fd())
	v, err := readSupervisorReceipt(path, hash)
	if err != nil {
		fmt.Fprintln(stderr, "XBS supervisor: invalid durable receipt")
		return 6
	}
	// A manager/service reinvocation cannot reset a consumed budget or a
	// recovery barrier. An interrupted launch may have left a child alive;
	// the daemon singleton still prevents a second consumer.
	if v.State == "stopped" || v.State == "recovery_required" || v.State == "exhausted" {
		return 6
	}
	// If the old supervisor disappeared with an in-flight child or command,
	// do not start another process group until an operator reconciles it.
	if v.State == "starting" || v.State == "running" {
		return 6
	}
	executable, err := os.Executable()
	if err != nil {
		return 6
	}
	sigc := make(chan os.Signal, 1)
	signal.Notify(sigc, syscall.SIGTERM, syscall.SIGINT, syscall.SIGHUP)
	defer signal.Stop(sigc)
	save := func(state string, child, code int) error {
		if !lock.validRuntime() {
			return errors.New("supervisor runtime substituted")
		}
		v.State = state
		v.SupervisorPID = os.Getpid()
		v.ChildPID = child
		v.ExitCode = code
		v.Updated = time.Now().Unix()
		if e := atomicJSON(path, v, 0600); e != nil {
			return e
		}
		return lock.dir.Sync()
	}
	for v.Attempts < supervisorMaxLaunches {
		select {
		case <-sigc:
			return 0
		default:
		}
		if !lock.validRuntime() {
			return 6
		}
		if !moduleEnabled(module) {
			if v.Attempts > 0 {
				_ = save("stopped", 0, 0)
			}
			return 0
		}
		v.Attempts++
		if err = save("starting", 0, -1); err != nil {
			return 6
		}
		child := exec.Command(executable)
		child.Stdout = stdout
		child.Stderr = stderr
		child.SysProcAttr = &syscall.SysProcAttr{Setpgid: true, Pdeathsig: syscall.SIGTERM}
		runtime.LockOSThread()
		if err = child.Start(); err != nil {
			runtime.UnlockOSThread()
			_ = save("recovery_required", 0, -1)
			return 6
		}
		pid := child.Process.Pid
		done := make(chan error, 1)
		go func() { done <- child.Wait() }()
		stopping := false
		if err = save("running", pid, -1); err != nil {
			stopping = true
			_ = child.Process.Signal(syscall.SIGTERM)
		}
		if !stopping {
			ticker := time.NewTicker(3 * time.Second)
		waitChild:
			for {
				select {
				case err = <-done:
					break waitChild
				case <-sigc:
					stopping = true
					break waitChild
				case <-ticker.C:
					if !lock.validRuntime() || !moduleEnabled(module) {
						stopping = true
						break waitChild
					}
				}
			}
			ticker.Stop()
			if stopping {
				_ = child.Process.Signal(syscall.SIGTERM)
			}
		}
		if stopping {
			select {
			case err = <-done:
			case <-time.After(30 * time.Second):
				_ = child.Process.Kill()
				err = <-done
			}
		}
		runtime.UnlockOSThread()
		code := child.ProcessState.ExitCode()
		var sig syscall.Signal
		if ws, ok := child.ProcessState.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
			sig = ws.Signal()
			code = 128 + int(sig)
		}
		// A surviving process in the child's dedicated group could still be
		// executing a root command. Refuse restart; never kill a foreign group.
		if e := syscall.Kill(-pid, 0); !errors.Is(e, syscall.ESRCH) {
			_ = save("recovery_required", 0, code)
			return 6
		}
		if stopping || supervisorTerminal(code, sig) {
			state := "stopped"
			if code != 0 {
				state = "recovery_required"
			}
			if save(state, 0, code) != nil {
				return 6
			}
			if state == "stopped" {
				return 0
			}
			return 6
		}
		if v.Attempts == supervisorMaxLaunches {
			_ = save("exhausted", 0, code)
			return 6
		}
		if err = save("backoff", 0, code); err != nil {
			return 6
		}
		timer := time.NewTimer(time.Duration(1<<uint(v.Attempts-1)) * time.Second)
		select {
		case <-timer.C:
		case <-sigc:
			timer.Stop()
			_ = save("stopped", 0, 0)
			return 0
		}
	}
	return 6
}
