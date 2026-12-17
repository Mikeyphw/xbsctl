package eventbridge

import (
	"encoding/json"
	"fmt"
	"os"
	"testing"
)

func historyFixture(t *testing.T, p Paths, n int, active bool) {
	t.Helper()
	state := "inactive"
	mode := []string{}
	if active {
		state = "active"
		mode = []string{"manual"}
	}
	e := map[string]any{"active": mode, "inactive": []string{}, "last_change": map[string]any{"event_id": fmt.Sprintf("daemon-1-%d", n), "type": "profile", "name": "manual", "state": state, "timestamp": 1700000000}}
	s := map[string]any{"mode": "normal", "daemon_running": true}
	if _, err := PublishSnapshot(p, e, s); err != nil {
		t.Fatal(err)
	}
}
func verifiedHistory(t *testing.T, p Paths) History {
	t.Helper()
	v, err := Verify(p)
	if err != nil {
		t.Fatal(err)
	}
	seq, _ := numberInt(v["sequence"])
	h, err := historyFrom(v["history"], seq)
	if err != nil {
		t.Fatal(err)
	}
	return h
}
func TestR11eHistoryRecoversRapidTransitionsAndHeartbeat(t *testing.T) {
	p := testPaths(t)
	historyFixture(t, p, 1, true)
	historyFixture(t, p, 2, false)
	historyFixture(t, p, 3, true)
	historyFixture(t, p, 3, true)
	h := verifiedHistory(t, p)
	if len(h.Records) != 3 || h.Records[2].Sequence != 3 || h.Floor != 0 {
		t.Fatalf("history %#v", h)
	}
	for _, r := range h.Records {
		if !r.NewChange {
			t.Fatal("transition missing")
		}
	}
	if h.Records[1].Event["last_change"].(map[string]any)["state"] != "inactive" {
		t.Fatal("intermediate transition lost")
	}
}
func TestR11eHistoryBoundsAndExplicitFloor(t *testing.T) {
	p := testPaths(t)
	for i := 1; i <= historyMaxRecords+4; i++ {
		historyFixture(t, p, i, i%2 == 0)
	}
	h := verifiedHistory(t, p)
	if len(h.Records) != historyMaxRecords || h.Floor != 4 || h.Records[0].Sequence != 5 {
		t.Fatalf("bound/floor: %d %d", len(h.Records), h.Floor)
	}
}
func TestR11eHistoryTamperingRejected(t *testing.T) {
	p := testPaths(t)
	historyFixture(t, p, 1, true)
	raw, _ := os.ReadFile(p.Envelope)
	var env map[string]any
	_ = json.Unmarshal(raw, &env)
	env["history"].(map[string]any)["floor"] = 1
	data, _ := json.Marshal(env)
	if err := os.WriteFile(p.Envelope, data, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := Verify(p); err == nil {
		t.Fatal("tampered history verified")
	}
	if _, err := Publish(p, nil); err == nil {
		t.Fatal("tampered history silently replaced")
	}
}
func TestR11eHistorySequenceGapAndKeyRotation(t *testing.T) {
	p := testPaths(t)
	historyFixture(t, p, 1, true)
	h := verifiedHistory(t, p)
	if err := os.WriteFile(p.Sequence, []byte("2\n"), 0600); err != nil {
		t.Fatal(err)
	}
	historyFixture(t, p, 3, false)
	gap := verifiedHistory(t, p)
	if gap.Epoch != h.Epoch || gap.Floor != 2 || len(gap.Records) != 1 {
		t.Fatal("missing explicit sequence gap")
	}
	if err := os.Remove(p.Key); err != nil {
		t.Fatal(err)
	}
	historyFixture(t, p, 4, true)
	rot := verifiedHistory(t, p)
	if rot.Epoch == gap.Epoch || len(rot.Records) != 1 {
		t.Fatal("rotation reused history")
	}
}
