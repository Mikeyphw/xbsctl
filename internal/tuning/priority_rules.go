package tuning

import (
	"fmt"
	"sort"
	"strings"
)

// Resolve every matching PID once before mutating priority. Explicit process
// rules override broad app/GMS nice rules. For aliases at the same precedence,
// the numerically greatest nice (least CPU preference) wins deterministically.
func (e *Engine) applyPriorityRules(broad, explicit map[string]int) error {
	type candidate struct {
		value    int
		explicit bool
		identity procIdentity
	}
	plan := map[string]candidate{}
	for level, rules := range []map[string]int{broad, explicit} {
		names := make([]string, 0, len(rules))
		for name := range rules {
			names = append(names, name)
		}
		sort.Strings(names)
		for _, name := range names {
			out, err := e.R.Run("pidof", name)
			if err != nil {
				continue
			}
			for _, pid := range unique(strings.Fields(out)) {
				if !validPID(pid) {
					return fmt.Errorf("invalid PID returned for %s", name)
				}
				identity, err := e.readProcessIdentity(pid)
				if err != nil {
					return err
				}
				old, exists := plan[pid]
				if exists && old.identity != identity {
					return fmt.Errorf("PID %s changed during rule resolution", pid)
				}
				value := rules[name]
				isExplicit := level == 1
				if !exists || (isExplicit && !old.explicit) || (isExplicit == old.explicit && value > old.value) {
					plan[pid] = candidate{value, isExplicit, identity}
				}
			}
		}
	}
	pids := make([]string, 0, len(plan))
	for pid := range plan {
		pids = append(pids, pid)
	}
	sort.Strings(pids)
	// Refuse stale selections before invoking the existing write-ahead path.
	for _, pid := range pids {
		p := plan[pid]
		now, err := e.readProcessIdentity(pid)
		if err != nil || now != p.identity {
			return fmt.Errorf("PID %s changed before priority application", pid)
		}
		// If an alias becomes a higher-priority explicit match while the
		// process is already owned, finish the previous reversible lease
		// before acquiring a new one. A crash between leases leaves the
		// original priority restored, never an unjournaled intermediate.
		key := processNiceKey(pid, now.startTicks)
		if raw, ok := e.original[key]; ok {
			_, target, boot, err := niceRecord(raw)
			if err != nil {
				return err
			}
			currentBoot, err := e.processBoot()
			if err != nil || boot != currentBoot {
				return fmt.Errorf("unreconciled priority boot")
			}
			if target != fmt.Sprint(p.value) {
				outcome, err := e.restoreNiceJournal(key, raw)
				if err != nil {
					return err
				}
				if outcome != "restored" {
					return fmt.Errorf("process changed during priority retarget")
				}
				again, err := e.readProcessIdentity(pid)
				if err != nil || again.startTicks != p.identity.startTicks {
					return fmt.Errorf("PID %s changed during priority retarget", pid)
				}
			}
		}
		if err = e.renice(pid, p.value); err != nil {
			return err
		}
	}
	return nil
}
