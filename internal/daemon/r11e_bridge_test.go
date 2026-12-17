package daemon

import (
	"github.com/Mikeyphw/xbsctl/internal/config"
	"github.com/Mikeyphw/xbsctl/internal/eventbridge"
	"os"
	"path/filepath"
	"testing"
)

func TestR11eCoherentHeartbeatAndStoppedState(t *testing.T) {
	root := t.TempDir()
	t.Setenv("XBS_EXTERNAL_ROOT", filepath.Join(root, "external"))
	t.Setenv("XBS_RUNTIME_DIR", filepath.Join(root, "runtime"))
	t.Setenv("XBS_EVENT_BRIDGE_ROOT", filepath.Join(root, "private"))
	cfg := config.Default()
	s := &state{Mode: "normal", Active: map[string]bool{"manual": true}, BridgeEnabled: true, BridgeLive: true}
	verify := func() (float64, map[string]any, map[string]any) {
		t.Helper()
		result, err := eventbridge.Verify(bridgePaths())
		if err != nil {
			t.Fatal(err)
		}
		payload := result["payload"].(map[string]any)
		return float64(result["sequence"].(int)), payload["event"].(map[string]any), payload["status"].(map[string]any)
	}
	if err := writeEventChanges(cfg, s, map[string]any{"type": "profile", "name": "manual", "state": "active", "timestamp": 1}); err != nil {
		t.Fatal(err)
	}
	seq, event, status := verify()
	id := event["last_change"].(map[string]any)["event_id"]
	if id == nil || status["daemon_running"] != true {
		t.Fatalf("missing live transition: %v %v", event, status)
	}
	// Shared-storage state cannot be re-signed by the daemon heartbeat.
	if err := os.MkdirAll(filepath.Dir(config.ResolvePaths().Status), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(config.ResolvePaths().Status, []byte(`{"mode":"safe","active_events":["foreign"]}`), 0644); err != nil {
		t.Fatal(err)
	}
	if err := publishBridge(cfg, s); err != nil {
		t.Fatal(err)
	}
	next, event, status := verify()
	if next <= seq || status["mode"] != "normal" || event["last_change"].(map[string]any)["event_id"] != id {
		t.Fatalf("heartbeat altered state or transition: %v %v", event, status)
	}
	s.Mode = "paused"
	if err := writeStatus(cfg, s); err != nil {
		t.Fatal(err)
	}
	_, _, status = verify()
	if status["mode"] != "paused" {
		t.Fatal("status-only change not published")
	}
	s.BridgeLive = false
	if err := writeStatus(cfg, s); err != nil {
		t.Fatal(err)
	}
	_, _, status = verify()
	if status["daemon_running"] != false {
		t.Fatal("stopped daemon still advertised as live")
	}
}
