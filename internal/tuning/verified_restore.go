package tuning

import (
	"fmt"
	"regexp"
	"sort"
	"strconv"
	"strings"
)

var governorKey = regexp.MustCompile(`^file:/sys/devices/system/cpu/cpu[0-9]+/cpufreq/scaling_governor$`)
var onlineKey = regexp.MustCompile(`^file:/sys/devices/system/cpu/cpu[1-9][0-9]*/online$`)
var governorToken = regexp.MustCompile(`^[A-Za-z0-9_-]{1,64}$`)

// Fixed CPU targets are derived from the validated effect contract, never from
// an arbitrary path in the recovery journal.
func cpuTarget(key, old string) (string, string, error) {
	switch {
	case governorKey.MatchString(key) && governorToken.MatchString(old):
		return strings.TrimPrefix(key, "file:"), "powersave", nil
	case onlineKey.MatchString(key) && (old == "0" || old == "1"):
		return strings.TrimPrefix(key, "file:"), "0", nil
	default:
		return "", "", fmt.Errorf("invalid CPU recovery record")
	}
}

func (e *Engine) writeVerified(path, before, target string) error {
	observed, err := e.R.Read(path)
	if err != nil {
		return err
	}
	if observed == target {
		return nil
	}
	if observed != before {
		return fmt.Errorf("CPU state changed outside transaction: %s", path)
	}
	if err = e.R.Write(path, target); err != nil {
		return err
	}
	observed, err = e.R.Read(path)
	if err != nil {
		return err
	}
	if observed != target {
		return fmt.Errorf("CPU write readback mismatch: %s", path)
	}
	return nil
}

func (e *Engine) restoreCPU(key, record string) error {
	r, stale, err := e.validateCPURecord(key, record)
	if err != nil {
		return err
	}
	if stale {
		return nil
	}
	path, target, _ := cpuTarget(key, r.Old)
	if r.Boot == "" {
		v, err := e.R.Read(path)
		if err != nil {
			return err
		}
		if v != r.Old {
			return fmt.Errorf("legacy CPU mutation lacks boot/topology proof")
		}
		return nil
	}
	if err = e.writeVerified(r.path(key), target, r.Old); err != nil {
		return err
	}
	// Topology must still match after the observed write.
	_, stale, err = e.validateCPURecord(key, record)
	if stale {
		return fmt.Errorf("boot changed during CPU restoration")
	}
	return err
}

// One WAL record per complete shared policy, not per selected alias. Hotplug
// owns only the selected CPU but is bound to the same full topology.
func (e *Engine) applyCPU(cores []string, suffix, target string, undo func(string, func() error)) error {
	if len(cores) == 0 {
		return nil
	}
	boot, err := e.processBoot()
	if err != nil {
		return err
	}
	topo, err := e.readCPUTopology()
	if err != nil {
		return err
	}
	old := map[string]string{}
	records := map[string]string{}
	for _, c := range unique(cores) {
		if !cpuName.MatchString(c) {
			return fmt.Errorf("invalid CPU selection")
		}
		if suffix == "online" && c == "cpu0" {
			continue
		}
		id, _ := strconv.Atoi(c[3:])
		if !member(topo.Present, id) {
			return fmt.Errorf("CPU not present")
		}
		if suffix != "online" {
			p, ok := topo.policy(id)
			if !ok {
				return fmt.Errorf("CPU lacks verified shared policy")
			}
			c = "cpu" + strconv.Itoa(p.Members[0])
		}
		key := "file:" + cpuRoot + "/" + c + "/" + suffix
		if _, ok := records[key]; ok {
			continue
		}
		// Bind the path before reading the preimage. The value is filled after read.
		placeholder := "0"
		if suffix != "online" {
			placeholder = "powersave"
		}
		rec, err := bindCPU(key, placeholder, boot, topo)
		if err != nil {
			return err
		}
		v, err := e.R.Read(rec.path(key))
		if err != nil {
			return err
		}
		rec.Old = v
		if _, err = decodeCPURecord(key, rec.encode()); err != nil {
			return err
		}
		if prior, owned := e.original[key]; owned {
			pr, stale, err := e.validateCPURecord(key, prior)
			if err != nil || stale || pr.Boot == "" || (v != pr.Old && v != target) {
				return fmt.Errorf("owned CPU state drift: %s", key)
			}
		}
		old[key] = v
		records[key] = rec.encode()
	}
	keys := make([]string, 0, len(records))
	for k := range records {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	// Reject legacy aliases of the same policy rather than silently taking over
	// an unknown mutation. The original recovery record must be reconciled first.
	for k := range e.original {
		if !governorKey.MatchString(k) {
			continue
		}
		id, err := recordCPU(k)
		if err != nil {
			return err
		}
		p, ok := topo.policy(id)
		if !ok {
			return fmt.Errorf("existing CPU policy unavailable")
		}
		canonical := "file:" + cpuRoot + "/cpu" + strconv.Itoa(p.Members[0]) + "/cpufreq/scaling_governor"
		if _, selected := records[canonical]; selected && canonical != k {
			return fmt.Errorf("legacy shared CPU ownership requires recovery")
		}
	}
	next := clone(e.original)
	for _, k := range keys {
		if _, ok := next[k]; !ok {
			next[k] = records[k]
		}
	}
	if len(keys) > 0 && e.journal != nil {
		if err = e.journal(clone(next)); err != nil {
			return err
		}
	}
	e.original = next
	for _, key := range keys {
		k, record := key, records[key]
		undo(k, func() error { return e.restoreCPU(k, record) })
	}
	for _, key := range keys {
		rec, stale, err := e.validateCPURecord(key, records[key])
		if err != nil {
			return err
		}
		if stale {
			return fmt.Errorf("boot changed during CPU application")
		}
		if err = e.writeVerified(rec.path(key), old[key], target); err != nil {
			return err
		}
		if _, stale, err = e.validateCPURecord(key, records[key]); err != nil || stale {
			return fmt.Errorf("CPU topology changed during application: %v", err)
		}
	}
	return nil
}

func (e *Engine) forceDoze(boot string, args ...string) error {
	if current, err := e.processBoot(); err != nil || current != boot {
		return fmt.Errorf("boot changed before Doze mutation")
	}

	if _, err := e.R.Run("dumpsys", args...); err != nil {
		return err
	}
	forced, err := e.initiallyForcedDoze()
	if err != nil {
		return err
	}
	if !forced {
		return fmt.Errorf("force-idle readback mismatch")
	}
	if current, err := e.processBoot(); err != nil || current != boot {
		return fmt.Errorf("boot changed during Doze mutation")
	}
	return nil
}
func (e *Engine) dozePriorBoot(old string) (bool, error) {
	parts := strings.Split(old, ":")
	if parts[0] != "unforce" || (len(parts) != 1 && (len(parts) != 2 || !processBootDigest.MatchString(parts[1]))) {
		return false, fmt.Errorf("invalid Doze recovery record")
	}
	if len(parts) == 1 {
		return false, nil
	}
	boot, err := e.processBoot()
	if err != nil {
		return false, err
	}
	return boot != parts[1], nil
}
func (e *Engine) restoreDoze(old string) error {
	stale, err := e.dozePriorBoot(old)
	if err != nil {
		return err
	}
	if stale {
		return nil
	}

	forced, err := e.initiallyForcedDoze()
	if err != nil {
		return err
	}
	if !forced {
		return nil
	}
	if old == "unforce" {
		return fmt.Errorf("legacy Doze mutation lacks boot proof")
	}
	if _, err = e.R.Run("dumpsys", "deviceidle", "unforce"); err != nil {
		return err
	}
	forced, err = e.initiallyForcedDoze()
	if err != nil {
		return err
	}
	if forced {
		return fmt.Errorf("unforce readback mismatch")
	}
	if stale, err = e.dozePriorBoot(old); err != nil || stale {
		return fmt.Errorf("boot changed during Doze restoration")
	}
	return nil
}
