package tuning

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
)

// procIdentity is sourced from one /proc/PID/stat read. Field 19 is nice;
// field 22 is starttime in clock ticks since boot. Using the last closing
// parenthesis is essential because the process comm field can contain spaces.
type procIdentity struct {
	nice       string
	startTicks string
}

func parseProcIdentity(stat string) (procIdentity, error) {
	close := strings.LastIndex(stat, ")")
	if close < 0 || close+2 >= len(stat) || stat[close+1] != ' ' {
		return procIdentity{}, errors.New("malformed /proc stat command field")
	}
	fields := strings.Fields(stat[close+2:]) // 0-based field[0] = kernel field 3
	if len(fields) < 20 {
		return procIdentity{}, errors.New("/proc stat missing starttime field")
	}
	nice, err := strconv.Atoi(fields[16])
	if err != nil || nice < -20 || nice > 19 {
		return procIdentity{}, fmt.Errorf("invalid /proc niceness %q", fields[16])
	}
	ticks, err := strconv.ParseUint(fields[19], 10, 64)
	if err != nil || ticks == 0 {
		return procIdentity{}, fmt.Errorf("invalid /proc starttime %q", fields[19])
	}
	return procIdentity{nice: strconv.Itoa(nice), startTicks: strconv.FormatUint(ticks, 10)}, nil
}

func validPID(pid string) bool {
	value, err := strconv.ParseUint(pid, 10, 32)
	return err == nil && value > 0 && strconv.FormatUint(value, 10) == pid
}

func (e *Engine) readProcessIdentity(pid string) (procIdentity, error) {
	if !validPID(pid) {
		return procIdentity{}, fmt.Errorf("invalid PID %q", pid)
	}
	raw, err := e.R.Read(filepath.Join("/proc", pid, "stat"))
	if err != nil {
		return procIdentity{}, err
	}
	if !strings.HasPrefix(raw, pid+" (") {
		return procIdentity{}, errors.New("proc PID identity mismatch")
	}
	return parseProcIdentity(raw)
}

func processNiceKey(pid, ticks string) string { return "nice:" + pid + "@" + ticks }

func parseNiceKey(key string) (pid, ticks string, err error) {
	if !strings.HasPrefix(key, "nice:") {
		return "", "", fmt.Errorf("not a niceness journal record: %q", key)
	}
	parts := strings.Split(strings.TrimPrefix(key, "nice:"), "@")
	if len(parts) != 2 || !validPID(parts[0]) {
		return "", "", fmt.Errorf("legacy or invalid PID-only niceness record %q requires manual reconciliation", key)
	}
	n, e := strconv.ParseUint(parts[1], 10, 64)
	if e != nil || n == 0 || strconv.FormatUint(n, 10) != parts[1] {
		return "", "", fmt.Errorf("invalid process starttime in niceness record %q", key)
	}
	return parts[0], parts[1], nil
}

func (e *Engine) renice(pid string, value int) error {
	identity, err := e.readProcessIdentity(pid)
	if err != nil {
		return fmt.Errorf("probe niceness of PID %s: %w", pid, err)
	}
	boot, err := e.processBoot()
	if err != nil {
		return err
	}
	key := processNiceKey(pid, identity.startTicks)
	// If the PID was replaced while this engine held a snapshot, stop before
	// any new privileged mutation. The stale snapshot needs reconciliation.
	for recorded := range e.original {
		if strings.HasPrefix(recorded, "nice:"+pid) &&
			(recorded == "nice:"+pid || strings.HasPrefix(recorded, "nice:"+pid+"@")) && recorded != key {
			return fmt.Errorf("PID %s was reused while a niceness recovery record was pending", pid)
		}
	}
	want := strconv.Itoa(value)
	if value < -20 || value > 19 {
		return errors.New("invalid requested nice value")
	}
	if record, owned := e.original[key]; owned {
		old, target, recordedBoot, err := niceRecord(record)
		if err != nil {
			return err
		}
		if recordedBoot != boot || target != want || (identity.nice != old && identity.nice != target) {
			return errors.New("owned process priority changed or new target conflicts")
		}
	} else if identity.nice == want {
		return nil
	} else if err := e.remember(key, identity.nice+":"+want+":"+boot); err != nil {
		return err
	}
	check, err := e.readProcessIdentity(pid)
	if err != nil || check != identity {
		return fmt.Errorf("PID %s changed after its journal was written; refusing renice: %v", pid, err)
	}
	if check.nice == want {
		return nil
	}
	if _, err = e.R.Run("renice", want, "-p", pid); err != nil {
		return err
	}
	check, err = e.readProcessIdentity(pid)
	if err != nil || check.startTicks != identity.startTicks || check.nice != want {
		return errors.New("renice readback identity or value mismatch")
	}
	return nil
}

// restoreNiceJournal never applies an old priority to a new process that
// inherited its PID. Exited/replaced processes no longer need restoring, but
// releasing their journal entry must itself be durable.
func (e *Engine) restoreNiceJournal(key, old string) (string, error) {
	pid, ticks, err := parseNiceKey(key)
	if err != nil {
		return "", err
	}
	identity, err := e.readProcessIdentity(pid)
	if errors.Is(err, os.ErrNotExist) {
		if err := e.release(key); err != nil {
			return "", err
		}
		return "process_exited", nil
	}
	if err != nil {
		return "", fmt.Errorf("cannot verify PID %s before restoring priority: %w", pid, err)
	}
	if identity.startTicks != ticks {
		if err := e.release(key); err != nil {
			return "", err
		}
		return "pid_reused", nil
	}
	original, target, recordedBoot, err := niceRecord(old)
	if err != nil {
		return "", err
	}
	boot, err := e.processBoot()
	if err != nil {
		return "", err
	}
	if recordedBoot != "" && recordedBoot != boot {
		if err = e.release(key); err != nil {
			return "", err
		}
		return "prior_boot", nil
	}
	if identity.nice != original {
		if recordedBoot == "" || target == "" || identity.nice != target {
			return "", errors.New("unproven or externally changed priority; retaining recovery record")
		}
		check, err := e.readProcessIdentity(pid)
		if err != nil || check != identity {
			return "", errors.New("process changed before restoration")
		}
		if _, err = e.R.Run("renice", original, "-p", pid); err != nil {
			return "", err
		}
		check, err = e.readProcessIdentity(pid)
		if err != nil || check.startTicks != ticks || check.nice != original {
			return "", errors.New("priority restoration readback mismatch")
		}
	}
	if err := e.release(key); err != nil {
		return "", err
	}
	return "restored", nil
}

// Legacy preimages cannot authorize overwriting a different live priority.
var processBootPattern = regexp.MustCompile(`^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$`)
var processBootDigest = regexp.MustCompile(`^[a-f0-9]{64}$`)

func (e *Engine) processBoot() (string, error) {
	raw, err := e.R.Read("/proc/sys/kernel/random/boot_id")
	if err != nil {
		return "", err
	}
	raw = strings.TrimSpace(raw)
	if !processBootPattern.MatchString(raw) {
		return "", errors.New("invalid process boot identity")
	}
	sum := sha256.Sum256([]byte(raw))
	return hex.EncodeToString(sum[:]), nil
}
func niceRecord(record string) (string, string, string, error) {
	parts := strings.Split(record, ":")
	if len(parts) != 1 && len(parts) != 3 {
		return "", "", "", errors.New("invalid nice record")
	}
	nfields := 1
	if len(parts) == 3 {
		nfields = 2
		if !processBootDigest.MatchString(parts[2]) {
			return "", "", "", errors.New("invalid nice boot identity")
		}
	}
	for _, p := range parts[:nfields] {
		n, err := strconv.Atoi(p)
		if err != nil || n < -20 || n > 19 || strconv.Itoa(n) != p {
			return "", "", "", errors.New("invalid nice record")
		}
	}
	if len(parts) == 1 {
		return parts[0], "", "", nil
	}
	return parts[0], parts[1], parts[2], nil
}
