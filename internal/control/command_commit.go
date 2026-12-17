package control

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

// CommittedCommand is a durable witness that the daemon completed the entire
// command and fsynced its final runtime state. It is NOT an intent or a proof
// inferred from the observed profile name. An interrupted applying marker
// without this witness still requires reconciliation by the operator.
type committedCommand struct {
	Version int     `json:"version"`
	Request Request `json:"request"`
}

func committedPath(ctl, id string) string { return filepath.Join(ctl+".phase", id+".committed") }

func validateCommitRequest(ctl string, r Request, requireWork bool) error {
	if !validRequestID(r.ID) || !validCommand(r.Command) || len(r.Event) > 128 || strings.ContainsAny(r.Event, "\x00\r\n\t ") || r.Created <= 0 || r.Deadline < 0 || (r.Origin != "" && r.Origin != "automatic") {
		return errors.New("invalid command completion identity")
	}
	for _, phase := range []string{"claimed", "applying"} {
		ok, e := readPhase(ctl, r, phase)
		if e != nil {
			return e
		}
		if !ok {
			return errors.New("missing command completion phase")
		}
	}
	work := filepath.Join(ctl+".d", r.ID+".work")
	if e := inspectSpoolDir(ctl + ".d"); e != nil && !errors.Is(e, os.ErrNotExist) {
		return e
	}
	b, e := readSpoolFile(work, maxRequestBytes)
	if errors.Is(e, os.ErrNotExist) && !requireWork {
		return nil
	}
	if e != nil {
		return e
	}
	var got Request
	if json.Unmarshal(b, &got) != nil || got != r {
		return errors.New("committed claim identity mismatch")
	}
	return nil
}

// MarkCommitted must only be called after successful execution and final WAL
// persistence, with the daemon singleton held. No receipt is overwritten.
func MarkCommitted(ctl string, r Request) error {
	if err := validateCommitRequest(ctl, r, true); err != nil {
		return err
	}
	if _, present, err := strictAck(ctl, r.ID); err != nil {
		return err
	} else if present {
		return errors.New("already acknowledged commit")
	}
	b, err := json.Marshal(committedCommand{Version: 1, Request: r})
	if err != nil {
		return err
	}
	dir := ctl + ".phase"
	// A randomly named exclusive temp avoids a dead process's unpublished temp
	// from preventing a subsequent legitimate publication. No stale temp is proof.
	f, err := os.CreateTemp(dir, "."+r.ID+".commit-*")
	if err != nil {
		return err
	}
	name := f.Name()
	defer os.Remove(name)
	if _, err = f.Write(append(b, '\n')); err != nil {
		f.Close()
		return err
	}
	if err = f.Sync(); err != nil {
		f.Close()
		return err
	}
	if err = f.Close(); err != nil {
		return err
	}
	return publishNewFile(name, committedPath(ctl, r.ID))
}

func readCommitted(ctl, id string) (Request, bool, error) {
	if !validRequestID(id) {
		return Request{}, false, errors.New("invalid completion id")
	}
	if e := inspectSpoolDir(ctl + ".phase"); errors.Is(e, os.ErrNotExist) {
		return Request{}, false, nil
	} else if e != nil {
		return Request{}, false, e
	}
	fd, e := syscall.Open(committedPath(ctl, id), syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK|syscall.O_CLOEXEC, 0)
	if errors.Is(e, os.ErrNotExist) {
		return Request{}, false, nil
	}
	if e != nil {
		return Request{}, false, e
	}
	f := os.NewFile(uintptr(fd), id)
	defer f.Close()
	st, e := f.Stat()
	if e != nil {
		return Request{}, false, e
	}
	owner, ok := st.Sys().(*syscall.Stat_t)
	if !ok || !st.Mode().IsRegular() || st.Mode().Perm() != 0600 || owner.Uid != uint32(os.Geteuid()) || owner.Nlink != 1 || st.Size() <= 0 || st.Size() > maxRequestBytes {
		return Request{}, false, errors.New("unsafe completion witness")
	}
	b := make([]byte, st.Size())
	if _, e = io.ReadFull(f, b); e != nil {
		return Request{}, false, e
	}
	var extra [1]byte
	if n, e := f.Read(extra[:]); n != 0 || e != io.EOF {
		return Request{}, false, errors.New("completion witness changed during read")
	}
	var c committedCommand
	if json.Unmarshal(b, &c) != nil || c.Version != 1 || c.Request.ID != id {
		return Request{}, false, errors.New("invalid completion witness")
	}
	if e = validateCommitRequest(ctl, c.Request, false); e != nil {
		return Request{}, false, e
	}
	return c.Request, true, nil
}

// ReconcileCommitted publishes a missing success receipt only when both
// applying barriers and the durable completion witness agree. An existing
// UNKNOWN remains immutable. Never invokes or replays the command.
func reconcileCommitted(ctl, id string) (bool, error) {
	r, ok, e := readCommitted(ctl, id)
	if e != nil || !ok {
		return false, e
	}
	a, present, e := strictAck(ctl, id)
	if e != nil {
		return false, e
	}
	if present {
		if a.State == "unknown" {
			return false, nil
		}
		if a.State != "applied" {
			return false, errors.New("completion witness conflicts with terminal receipt")
		}
		return true, nil
	}
	// Crash after rename but before directory fsync: make the visible witness
	// durable again before using it. This also covers an orphaned claim.
	if e = syncSpoolDir(ctl + ".phase"); e != nil {
		return false, e
	}
	return true, CompleteRequest(ctl, r, nil)
}

func reconcileCommittedCommands(ctl string) error {
	dir := ctl + ".phase"
	if e := inspectSpoolDir(dir); errors.Is(e, os.ErrNotExist) {
		return nil
	} else if e != nil {
		return e
	}
	entries, e := os.ReadDir(dir)
	if e != nil {
		return e
	}
	for _, entry := range entries {
		if !strings.HasSuffix(entry.Name(), ".committed") {
			continue
		}
		id := strings.TrimSuffix(entry.Name(), ".committed")
		if a, present, err := strictAck(ctl, id); err != nil {
			return err
		} else if present && a.State == "applied" {
			continue
		}
		if _, e = reconcileCommitted(ctl, id); e != nil {
			return fmt.Errorf("reconcile completion %s: %w", id, e)
		}
	}
	return nil
}

// Random exclusive staging names ensure a crashed receipt writer cannot block
// a later exact reconciliation with a leftover temporary file.
func writeReceiptTemp(dir, id string, data []byte) (string, error) {
	f, e := os.CreateTemp(dir, "."+id+".receipt-*")
	if e != nil {
		return "", e
	}
	name := f.Name()
	if _, e = f.Write(data); e == nil {
		e = f.Sync()
	}
	ce := f.Close()
	if e == nil {
		e = ce
	}
	if e != nil {
		_ = os.Remove(name)
		return "", e
	}
	return name, nil
}

// UnacknowledgedApplying checks an exact interrupted claim without publishing
// UNKNOWN or authorizing arbitrary replay. Used solely by the daemon's bounded
// restore-only reconciliation path while holding the singleton lock.
func UnacknowledgedApplying(ctl string, r Request) (bool, error) {
	if _, present, e := strictAck(ctl, r.ID); e != nil || present {
		return false, e
	}
	if e := validateCommitRequest(ctl, r, true); e != nil {
		return false, e
	}
	return true, nil
}
