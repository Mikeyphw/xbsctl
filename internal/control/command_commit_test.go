package control

import (
	"os"
	"path/filepath"
	"testing"
)

func TestR11DCommittedReceiptReconciliation(t *testing.T) {
	for _, orphan := range []bool{false, true} {
		t.Run(map[bool]string{false: "claim", true: "orphan"}[orphan], func(t *testing.T) {
			ctl, r, work := queueAndClaim(t)
			if e := MarkApplying(ctl, r); e != nil {
				t.Fatal(e)
			}
			if e := MarkCommitted(ctl, r); e != nil {
				t.Fatal(e)
			}
			if orphan {
				if e := os.Remove(work); e != nil {
					t.Fatal(e)
				}
			}
			// Simulate interrupted old acknowledgement staging without published bytes.
			if e := os.MkdirAll(ctl+".ack", 0700); e != nil {
				t.Fatal(e)
			}
			if e := os.WriteFile(filepath.Join(ctl+".ack", "."+r.ID+".tmp"), []byte("partial"), 0600); e != nil {
				t.Fatal(e)
			}
			inspected, e := InspectRecovery(ctl, t.TempDir())
			if e != nil || len(inspected.Unknown) != 0 || len(inspected.RecoverableReceipts) != 1 {
				t.Fatalf("inspection %+v %v", inspected, e)
			}
			if _, present := ReadAck(ctl, r.ID); present {
				t.Fatal("read-only inspection published receipt")
			}
			for i := 0; i < 2; i++ {
				ids, e := PendingUnknown(ctl)
				if e != nil || len(ids) != 0 {
					t.Fatalf("recovery %v %v", ids, e)
				}
			}
			a, ok := ReadAck(ctl, r.ID)
			if !ok || a.State != "applied" {
				t.Fatalf("receipt %+v %v", a, ok)
			}
			got, p, e := NextRequest(ctl)
			if e != nil || p != "" || got.ID != "" {
				t.Fatalf("replayed command %+v %s %v", got, p, e)
			}
		})
	}
}
func TestR11DCommitWitnessCannotClearUnknownOrMissingPhase(t *testing.T) {
	ctl, r, _ := queueAndClaim(t)
	if e := MarkCommitted(ctl, r); e == nil {
		t.Fatal("commit without applying")
	}
	if e := MarkApplying(ctl, r); e != nil {
		t.Fatal(e)
	}
	if e := MarkCommitted(ctl, r); e != nil {
		t.Fatal(e)
	}
	if e := CompleteUnknownRequest(ctl, r); e != nil {
		t.Fatal(e)
	}
	pending, e := PendingUnknown(ctl)
	if e != nil || len(pending) != 1 || pending[0] != r.ID {
		t.Fatalf("unknown cleared %v %v", pending, e)
	}
	a, ok := ReadAck(ctl, r.ID)
	if !ok || a.State != "unknown" {
		t.Fatal("unknown receipt overwritten")
	}
}
func TestR11DCommitWitnessDriftFailsClosed(t *testing.T) {
	for _, kind := range []string{"corrupt", "symlink", "phase", "claim"} {
		t.Run(kind, func(t *testing.T) {
			ctl, r, work := queueAndClaim(t)
			if e := MarkApplying(ctl, r); e != nil {
				t.Fatal(e)
			}
			if e := MarkCommitted(ctl, r); e != nil {
				t.Fatal(e)
			}
			p := committedPath(ctl, r.ID)
			switch kind {
			case "corrupt":
				if e := os.WriteFile(p, []byte("{}"), 0600); e != nil {
					t.Fatal(e)
				}
			case "symlink":
				if e := os.Remove(p); e != nil {
					t.Fatal(e)
				}
				if e := os.Symlink(work, p); e != nil {
					t.Fatal(e)
				}
			case "phase":
				if e := os.Remove(phaseMarker(ctl, r, "applying")); e != nil {
					t.Fatal(e)
				}
			case "claim":
				if e := os.WriteFile(work, []byte("{}"), 0600); e != nil {
					t.Fatal(e)
				}
			}
			if _, e := PendingUnknown(ctl); e == nil {
				t.Fatal("accepted inconsistent witness")
			}
			if _, ok := ReadAck(ctl, r.ID); ok {
				t.Fatal("published false receipt")
			}
		})
	}
}
