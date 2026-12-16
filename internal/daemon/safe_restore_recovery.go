package daemon

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"sort"

	"github.com/Mikeyphw/xbsctl/internal/control"
	"github.com/Mikeyphw/xbsctl/internal/tuning"
)

// Only an explicitly requested safe-mode restoration may be resumed here.
// The target values are exact owned preimages, not a new profile application.
// Only supported reversible settings with exact, observed ownership qualify.
// Force-stop and ambiguous idle or process ownership remain excluded.
type safeRestoreIntent struct {
	Version   int               `json:"version"`
	Request   control.Request   `json:"request"`
	Boot      string            `json:"boot"`
	ConfigSHA string            `json:"config_sha256"`
	Active    []string          `json:"active"`
	Mode      string            `json:"mode"`
	Original  map[string]string `json:"original"`
}

var onlinePath = regexp.MustCompile(`^file:/sys/devices/system/cpu/cpu[1-9][0-9]*/online$`)
var digestValue = regexp.MustCompile(`^[a-f0-9]{64}$`)

func safeRestorePath() string {
	return filepath.Join(filepath.Dir(runtimeStatePath()), "safe_restore_v1.json")
}
func safeObserved(e *tuning.Engine, key, old string, complete bool) error {
	switch tuning.RecoveryResource(key) {
	case "cpu-governor", "cpu-online":
		return e.CheckCPURecovery(key, old, complete)
	case "wifi", "low-ram", "gms", "app-packages":
		return e.CheckSettingRecovery(key, old, complete)
	default:
		return errors.New("effect cannot be safely reconciled")
	}
}

// At admission time, record the exact boot, config, active ownership and
// reversible preimages. Ineligible commands keep the ordinary R02 barrier.
func prepareSafeRestore(e *tuning.Engine, cfg map[string]any, s *state, req control.Request, dry bool) error {
	if req.Command != "safe" || req.Origin != "" || dry || !digestValue.MatchString(s.ConfigSHA256) {
		return nil
	}
	original := e.Snapshot()
	leases, err := activeResourceLeases(cfg, s.Active)
	if err != nil {
		return nil
	}
	resources := map[string]bool{}
	for _, ls := range leases {
		for _, v := range ls {
			resources[v] = true
		}
	}
	for key, old := range original {
		if !resources[tuning.RecoveryResource(key)] || safeObserved(e, key, old, false) != nil {
			return nil
		}
	}
	boot, err := currentBootID(e)
	if err != nil {
		return nil
	}
	// Force a durable preimage even for a no-effect state; an absent WAL may
	// never substitute for this proof at recovery time.
	if err = persistRuntimeState(e, cfg, s); err != nil {
		return err
	}
	if _, err = os.Stat(runtimeStatePath()); errors.Is(err, os.ErrNotExist) {
		empty := runtimeState{Version: 1, Mode: s.Mode, Active: activeList(s), Original: original, ResourceLeases: declaredLeases(cfg, s.Active)}
		if err = atomicJSON(runtimeStatePath(), empty, 0600); err != nil {
			return err
		}
		if err = syncRuntimeDirectory(); err != nil {
			return err
		}
	} else if err != nil {
		return err
	}
	intent := safeRestoreIntent{Version: 1, Request: req, Boot: boot, ConfigSHA: s.ConfigSHA256, Active: activeList(s), Mode: s.Mode, Original: original}
	if err = atomicJSON(safeRestorePath(), intent, 0600); err != nil {
		return err
	}
	return syncRuntimeDirectory()
}

// Called under the daemon lock BEFORE PendingUnknown publishes immutable
// UNKNOWN receipts. At most one interrupted command is reconciled. Missing,
// drifted or unobservable evidence leaves the ordinary recovery barrier intact.
func recoverInterruptedSafe(e *tuning.Engine, cfg map[string]any, configSHA string, dry bool) error {
	if dry {
		return nil
	}
	raw, err := readPrivateJournal(safeRestorePath(), 8<<20)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	var intent safeRestoreIntent
	if err = json.Unmarshal(raw, &intent); err != nil {
		return err
	}
	if intent.Version != 1 || intent.Request.Command != "safe" || intent.Request.Origin != "" || !validBootID(intent.Boot) || !digestValue.MatchString(intent.ConfigSHA) {
		return errors.New("invalid safe restoration intent")
	}
	report, err := control.InspectRecovery(ctlPath(cfg), filepath.Dir(runtimeStatePath()))
	if err != nil {
		return err
	}
	if len(report.Unknown) != 1 || report.Unknown[0] != intent.Request.ID {
		return nil
	}
	eligible, err := control.UnacknowledgedApplying(ctlPath(cfg), intent.Request)
	if err != nil {
		return err
	}
	if !eligible {
		return nil
	}
	if configSHA != intent.ConfigSHA {
		return errors.New("safe restoration configuration changed")
	}
	boot, err := currentBootID(e)
	if err != nil || boot != intent.Boot {
		return errors.New("safe restoration boot changed")
	}
	raw, err = readPrivateJournal(runtimeStatePath(), 8<<20)
	if err != nil {
		return err
	}
	var rs runtimeState
	if err = json.Unmarshal(raw, &rs); err != nil {
		return err
	}
	if rs.Version != 1 || rs.Original == nil {
		return errors.New("invalid safe restoration WAL")
	}
	complete := rs.Mode == "safe" && len(rs.Active) == 0 && len(rs.Original) == 0
	if !complete && ((rs.Mode != intent.Mode && rs.Mode != "recovery_required") || !reflect.DeepEqual(rs.Active, intent.Active)) {
		return errors.New("safe restoration WAL ownership changed")
	}
	active := map[string]bool{}
	for _, name := range intent.Active {
		active[name] = true
	}
	leases, err := activeResourceLeases(cfg, active)
	if err != nil {
		return err
	}
	resources := map[string]bool{}
	for _, ls := range leases {
		for _, v := range ls {
			resources[v] = true
		}
	}
	if !complete && !reflect.DeepEqual(rs.ResourceLeases, declaredLeases(cfg, active)) && len(rs.ResourceLeases) > 0 {
		return errors.New("safe restoration lease drift")
	}
	for key, old := range rs.Original {
		if intent.Original[key] != old {
			return errors.New("safe restoration original values changed")
		}
	}
	keys := make([]string, 0, len(intent.Original))
	for key, old := range intent.Original {
		_, remaining := rs.Original[key]
		if !resources[tuning.RecoveryResource(key)] {
			return errors.New("safe restoration unowned value")
		}
		if err = safeObserved(e, key, old, !remaining); err != nil {
			return err
		}
		keys = append(keys, key)
	}
	// Online restoration precedes governor restoration, and no new CPU is
	// offlined: an original offline value is only accepted if already offline.
	sort.Slice(keys, func(i, j int) bool {
		a, b := onlinePath.MatchString(keys[i]), onlinePath.MatchString(keys[j])
		if a != b {
			return a
		}
		return keys[i] < keys[j]
	})
	for _, key := range keys {
		old, remaining := rs.Original[key]
		if !remaining {
			continue
		}
		if err = safeObserved(e, key, old, false); err != nil {
			return err
		}
		switch tuning.RecoveryResource(key) {
		case "cpu-governor", "cpu-online":
			err = e.RestoreCPURecord(key, old)
		default:
			err = e.RestoreSettingRecord(key, old)
		}
		if err != nil {
			return err
		}
		if err = safeObserved(e, key, old, true); err != nil {
			return err
		}
		delete(rs.Original, key)
		if err = atomicJSON(runtimeStatePath(), rs, 0600); err != nil {
			return err
		}
		if err = syncRuntimeDirectory(); err != nil {
			return err
		}
	}
	for key, old := range intent.Original {
		if err = safeObserved(e, key, old, true); err != nil {
			return err
		}
	}
	// Safe mode is itself a durable final result. Never reapply the interrupted
	// command or any previously active profile; publish success only after WAL.
	rs = runtimeState{Version: 1, Mode: "safe", Active: []string{}, Original: map[string]string{}}
	if err = atomicJSON(runtimeStatePath(), rs, 0600); err != nil {
		return err
	}
	if err = syncRuntimeDirectory(); err != nil {
		return err
	}
	if err = control.MarkCommitted(ctlPath(cfg), intent.Request); err != nil {
		return fmt.Errorf("safe restoration completion: %w", err)
	}
	return nil
}
