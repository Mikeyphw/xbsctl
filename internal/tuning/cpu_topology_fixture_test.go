package tuning

import (
	"path/filepath"
	"sort"
	"strings"
)

// Older effect fixtures model independent policies through cpuN aliases.
// Supply the corresponding Linux policy sysfs view, with explicit related_cpus
// entries taking precedence for shared-policy and drift tests.
func fixturePolicies(files map[string]string) []string {
	m := map[string]bool{}
	members := map[string]bool{}
	for k, v := range files {
		if strings.HasPrefix(k, policyRoot+"/") && strings.HasSuffix(k, "/related_cpus") {
			p := filepath.Dir(k)
			m[p] = true
			ids, _ := cpuList(v)
			for _, id := range strings.Split(rosterString(ids), ",") {
				members[id] = true
			}
		}
	}
	for k := range files {
		if strings.HasPrefix(k, cpuRoot+"/cpu") && strings.HasSuffix(k, "/cpufreq/scaling_governor") {
			id := strings.TrimPrefix(strings.Split(strings.TrimPrefix(k, cpuRoot+"/"), "/")[0], "cpu")
			if !members[id] {
				m[policyRoot+"/policy"+id] = true
			}
		}
	}
	out := []string{}
	for p := range m {
		out = append(out, p)
	}
	sort.Strings(out)
	return out
}
func fixtureCPURead(files map[string]string, path, roster string) (string, bool) {
	if v, ok := files[path]; ok {
		return v, true
	}
	if path == cpuRoot+"/possible" || path == cpuRoot+"/present" {
		return roster, true
	}
	if strings.HasPrefix(path, policyRoot+"/") && strings.HasSuffix(path, "/related_cpus") {
		return strings.TrimPrefix(filepath.Base(filepath.Dir(path)), "policy"), true
	}
	return "", false
}
func fixtureGovernorAlias(files map[string]string, path string) string {
	if !strings.HasPrefix(path, policyRoot+"/") || !strings.HasSuffix(path, "/scaling_governor") {
		return path
	}
	p := filepath.Dir(path)
	id := strings.TrimPrefix(filepath.Base(p), "policy")
	if raw, ok := files[p+"/related_cpus"]; ok {
		ids, err := cpuList(raw)
		if err == nil {
			id = strings.Split(rosterString(ids), ",")[0]
		}
	}
	return cpuRoot + "/cpu" + id + "/cpufreq/scaling_governor"
}
func recordOld(key, record string) string {
	r, err := decodeCPURecord(key, record)
	if err != nil {
		return "INVALID"
	}
	return r.Old
}
func fixtureBoundRecord(e *Engine, key, old string) string {
	boot, err := e.processBoot()
	if err != nil {
		panic(err)
	}
	topo, err := e.readCPUTopology()
	if err != nil {
		panic(err)
	}
	r, err := bindCPU(key, old, boot, topo)
	if err != nil {
		panic(err)
	}
	return r.encode()
}
