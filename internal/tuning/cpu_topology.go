package tuning

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
)

const cpuRoot = "/sys/devices/system/cpu"
const policyRoot = cpuRoot + "/cpufreq"

var cpuName = regexp.MustCompile(`^cpu(0|[1-9][0-9]{0,3})$`)
var policyName = regexp.MustCompile(`^policy(0|[1-9][0-9]{0,3})$`)

// Linux exposes possible/present as cpulists and related_cpus as a space
// separated list. Never use affected_cpus: it changes during ordinary hotplug.
func cpuList(raw string) ([]int, error) {
	if len(raw) > 65536 {
		return nil, fmt.Errorf("CPU roster too large")
	}
	set := map[int]bool{}
	for _, token := range strings.Fields(strings.ReplaceAll(raw, ",", " ")) {
		parts := strings.Split(token, "-")
		if len(parts) > 2 {
			return nil, fmt.Errorf("invalid CPU roster")
		}
		a, err := strconv.Atoi(parts[0])
		if err != nil || a < 0 || a > 4095 || strconv.Itoa(a) != parts[0] {
			return nil, fmt.Errorf("invalid CPU id")
		}
		b := a
		if len(parts) == 2 {
			b, err = strconv.Atoi(parts[1])
			if err != nil || b < a || b > 4095 || strconv.Itoa(b) != parts[1] {
				return nil, fmt.Errorf("invalid CPU range")
			}
		}
		for i := a; i <= b; i++ {
			if set[i] {
				return nil, fmt.Errorf("duplicate CPU id")
			}
			set[i] = true
		}
	}
	if len(set) == 0 {
		return nil, fmt.Errorf("empty CPU roster")
	}
	out := make([]int, 0, len(set))
	for i := range set {
		out = append(out, i)
	}
	sort.Ints(out)
	return out, nil
}
func rosterString(ids []int) string {
	out := make([]string, len(ids))
	for i, v := range ids {
		out[i] = strconv.Itoa(v)
	}
	return strings.Join(out, ",")
}
func member(ids []int, id int) bool {
	i := sort.SearchInts(ids, id)
	return i < len(ids) && ids[i] == id
}

type cpuPolicy struct {
	Name    string
	Members []int
}
type cpuTopology struct {
	Possible, Present []int
	Policies          []cpuPolicy
}

func (t cpuTopology) digest() string {
	raw, _ := json.Marshal(t)
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}
func (t cpuTopology) policy(id int) (cpuPolicy, bool) {
	for _, p := range t.Policies {
		if member(p.Members, id) {
			return p, true
		}
	}
	return cpuPolicy{}, false
}
func (e *Engine) readCPUTopology() (cpuTopology, error) {
	var t cpuTopology
	read := func(path string) ([]int, error) {
		raw, err := e.R.Read(path)
		if err != nil {
			return nil, err
		}
		return cpuList(raw)
	}
	var err error
	if t.Possible, err = read(cpuRoot + "/possible"); err != nil {
		return t, err
	}
	if t.Present, err = read(cpuRoot + "/present"); err != nil {
		return t, err
	}
	for _, id := range t.Present {
		if !member(t.Possible, id) {
			return t, fmt.Errorf("present CPU outside possible roster")
		}
	}
	paths, err := e.R.Glob(policyRoot + "/policy[0-9]*")
	if err != nil {
		return t, err
	}
	sort.Strings(paths)
	seen := map[int]bool{}
	names := map[string]bool{}
	for _, path := range paths {
		name := filepath.Base(path)
		if filepath.Dir(path) != policyRoot || !policyName.MatchString(name) || names[name] {
			return t, fmt.Errorf("invalid CPU policy path")
		}
		names[name] = true
		ids, err := read(path + "/related_cpus")
		if err != nil {
			return t, err
		}
		for _, id := range ids {
			if !member(t.Present, id) || seen[id] {
				return t, fmt.Errorf("overlapping or non-present policy CPU")
			}
			seen[id] = true
		}
		t.Policies = append(t.Policies, cpuPolicy{Name: name, Members: ids})
	}
	return t, nil
}

type cpuRecovery struct{ Boot, Topology, Policy, Members, Old string }

func (r cpuRecovery) encode() string {
	return strings.Join([]string{"r11f1", r.Boot, r.Topology, r.Policy, r.Members, r.Old}, ":")
}
func decodeCPURecord(key, record string) (cpuRecovery, error) {
	var r cpuRecovery
	parts := strings.Split(record, ":")
	if len(parts) == 1 {
		r.Old = record
		_, _, err := cpuTarget(key, r.Old)
		return r, err
	}
	if len(parts) != 6 || parts[0] != "r11f1" || !processBootDigest.MatchString(parts[1]) || !processBootDigest.MatchString(parts[2]) {
		return r, fmt.Errorf("invalid boot-bound CPU record")
	}
	r = cpuRecovery{parts[1], parts[2], parts[3], parts[4], parts[5]}
	if _, _, err := cpuTarget(key, r.Old); err != nil {
		return r, err
	}
	if r.Policy == "-" {
		if r.Members != "-" || governorKey.MatchString(key) {
			return r, fmt.Errorf("missing governor policy binding")
		}
	} else {
		ids, err := cpuList(r.Members)
		if !policyName.MatchString(r.Policy) || err != nil || rosterString(ids) != r.Members {
			return r, fmt.Errorf("invalid policy membership record")
		}
		id, err := recordCPU(key)
		if err != nil || !member(ids, id) || (governorKey.MatchString(key) && id != ids[0]) {
			return r, fmt.Errorf("CPU key outside bound policy")
		}
	}
	return r, nil
}
func recordCPU(key string) (int, error) {
	p := strings.TrimPrefix(key, "file:"+cpuRoot+"/")
	name := strings.SplitN(p, "/", 2)[0]
	if !cpuName.MatchString(name) {
		return 0, fmt.Errorf("invalid CPU key")
	}
	return strconv.Atoi(name[3:])
}
func bindCPU(key, old, boot string, t cpuTopology) (cpuRecovery, error) {
	id, err := recordCPU(key)
	if err != nil || !member(t.Present, id) {
		return cpuRecovery{}, fmt.Errorf("CPU absent from verified topology")
	}
	r := cpuRecovery{boot, t.digest(), "-", "-", old}
	if p, ok := t.policy(id); ok {
		r.Policy = p.Name
		r.Members = rosterString(p.Members)
	}
	if _, err = decodeCPURecord(key, r.encode()); err != nil {
		return cpuRecovery{}, err
	}
	return r, nil
}
func (r cpuRecovery) path(key string) string {
	if governorKey.MatchString(key) && r.Policy != "" {
		return policyRoot + "/" + r.Policy + "/scaling_governor"
	}
	return strings.TrimPrefix(key, "file:")
}

// Prior physical boots invalidate ephemeral CPU effects. Legacy records lack
// boot and membership evidence and can only be released when already restored.
func (e *Engine) validateCPURecord(key, record string) (cpuRecovery, bool, error) {
	r, err := decodeCPURecord(key, record)
	if err != nil {
		return r, false, err
	}
	if r.Boot == "" {
		return r, false, nil
	}
	boot, err := e.processBoot()
	if err != nil {
		return r, false, err
	}
	if boot != r.Boot {
		return r, true, nil
	}
	t, err := e.readCPUTopology()
	if err != nil {
		return r, false, err
	}
	expected, err := bindCPU(key, r.Old, boot, t)
	if err != nil || expected != r {
		return r, false, fmt.Errorf("CPU policy/topology changed; retaining recovery record")
	}
	return r, false, nil
}

// CheckCPURecovery is shared with interrupted safe-mode reconciliation; it
// deliberately refuses unbound or prior-boot evidence for that command.
func (e *Engine) CheckCPURecovery(key, record string, complete bool) error {
	r, stale, err := e.validateCPURecord(key, record)
	if err != nil {
		return err
	}
	if stale || r.Boot == "" {
		return fmt.Errorf("CPU restoration lacks current-boot proof")
	}
	_, target, _ := cpuTarget(key, r.Old)
	v, err := e.R.Read(r.path(key))
	if err != nil {
		return err
	}
	if v != r.Old && (complete || v != target) {
		return fmt.Errorf("CPU restoration observed state drift")
	}
	return nil
}
func (e *Engine) RestoreCPURecord(key, record string) error { return e.restoreCPU(key, record) }
