package daemon

import (
	"github.com/Mikeyphw/xbsctl/internal/config"
	"github.com/Mikeyphw/xbsctl/internal/eventbridge"
	"path/filepath"
	"testing"
)

func TestR11eExternalProfileChangesBlockNewEffectsButAllowRestoreAndReload(t *testing.T) {
	cfg, s, engine, rec, ctl := r01cEnvironment(t)
	t.Setenv("XBS_EVENT_BRIDGE_ROOT", filepath.Join(t.TempDir(), "private"))
	if _, err := config.Save(cfg); err != nil {
		t.Fatal(err)
	}
	loaded, sha, err := config.LoadWithSourceDigest()
	if err != nil {
		t.Fatal(err)
	}
	cfg = loaded
	s.ConfigSHA256 = sha
	s.ConfigGenerationKnown = true
	s.BridgeEnabled = true
	s.BridgeLive = true
	if err := r01cCommand(t, ctl, engine, cfg, s, "start", "boot"); err != nil {
		t.Fatal(err)
	}
	if _, err := config.UpdateKey("header.log_level", "4", sha); err != nil {
		t.Fatal(err)
	}
	if !refreshConfigConflict(s) || !s.ConfigConflict {
		t.Fatal("external generation was not detected")
	}
	if err := publishBridge(cfg, s); err != nil {
		t.Fatal(err)
	}
	v, err := eventbridge.Verify(bridgePaths())
	if err != nil {
		t.Fatal(err)
	}
	status := v["payload"].(map[string]any)["status"].(map[string]any)
	if status["config_conflict"] != true || status["disk_config_sha256"] == status["config_sha256"] {
		t.Fatal("conflict not authenticated")
	}
	before := len(rec.calls)
	if err := r01cCommand(t, ctl, engine, cfg, s, "start", "charging"); err == nil {
		t.Fatal("stale profile applied")
	}
	if len(rec.calls) != before {
		t.Fatal("privileged call on conflict")
	}
	if err := r01cCommand(t, ctl, engine, cfg, s, "stop", "boot"); err != nil {
		t.Fatal("restoration blocked", err)
	}
	if err := r01cCommand(t, ctl, engine, cfg, s, "reload", "manual"); err != nil {
		t.Fatal(err)
	}
	if s.ConfigConflict || s.DiskConfigSHA != s.ConfigSHA256 {
		t.Fatal("verified reload did not converge")
	}
}
