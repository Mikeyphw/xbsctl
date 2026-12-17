package tuning

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

// Package state is per-user and may survive reboot. Bind the original setting
// to the installed package generation, rather than merely its package name.
var packageName = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$`)

type packageObservation struct {
	identity, enabled string
	suspended         bool
	suspendOwners     []string
}

func (e *Engine) observePackage(pkg string) (packageObservation, error) {
	var result packageObservation
	if !packageName.MatchString(pkg) {
		return result, errors.New("invalid package identity")
	}
	raw, err := e.R.Run("dumpsys", "package", pkg)
	if err != nil {
		return result, err
	}
	// Only the exact package block is authoritative. Reject ambiguous duplicate
	// fields, including multiple User 0 observations.
	fields := map[string]string{}
	inPackage := false
	activeSection := false
	user0 := false
	foundUser := false
	foundPackage := false
	if len(raw) > 2<<20 {
		return result, errors.New("package observation exceeds bound")
	}
	for _, line := range strings.Split(raw, "\n") {
		// Updated system apps also have a hidden original system package.
		// Only the active Packages section is authoritative.
		if line != "" && line[0] != ' ' && line[0] != '\t' && strings.HasSuffix(strings.TrimSpace(line), ":") {
			activeSection = strings.TrimSpace(line) == "Packages:"
			inPackage = false
			user0 = false
		}
		if strings.TrimSpace(line) == "Hidden system packages:" || strings.TrimSpace(line) == "Disabled system packages:" {
			break
		}
		line = strings.TrimSpace(line)
		if strings.HasPrefix(line, "Package [") {
			inPackage = activeSection && strings.HasPrefix(line, "Package ["+pkg+"] (")
			if inPackage {
				if foundPackage {
					return result, errors.New("duplicate package block")
				}
				foundPackage = true
			}
			user0 = false
			continue
		}
		if !inPackage {
			continue
		}
		if strings.HasPrefix(line, "User ") {
			user0 = strings.HasPrefix(line, "User 0:")
			if !user0 {
				continue
			}
			if foundUser {
				return result, errors.New("duplicate user-0 package state")
			}
			foundUser = true
			for _, word := range strings.Fields(line) {
				for _, key := range []string{"installed", "suspended", "enabled"} {
					if strings.HasPrefix(word, key+"=") {
						if _, ok := fields[key]; ok {
							return result, errors.New("duplicate package state field")
						}
						fields[key] = strings.TrimPrefix(word, key+"=")
					}
				}
			}
			continue
		}
		if user0 && strings.HasPrefix(line, "suspendingPackage=") {
			words := strings.Fields(strings.TrimPrefix(line, "suspendingPackage="))
			if len(words) == 0 {
				return result, errors.New("missing suspension owner")
			}
			result.suspendOwners = append(result.suspendOwners, words[0])
		}
		for _, key := range []string{"appId", "userId", "codePath", "versionCode", "firstInstallTime", "lastUpdateTime"} {
			if !strings.HasPrefix(line, key+"=") {
				continue
			}
			if foundUser && !user0 {
				continue
			}
			if key == "firstInstallTime" && user0 {
				key = "userFirstInstallTime"
			}
			val := strings.SplitN(line, "=", 2)[1]
			if key == "versionCode" {
				words := strings.Fields(val)
				if len(words) == 0 {
					return result, errors.New("empty version")
				}
				val = words[0]
			}
			if prev, ok := fields[key]; ok && prev != val {
				return result, errors.New("ambiguous package generation")
			}
			fields[key] = val
		}
	}
	if !foundPackage || !foundUser || fields["installed"] != "true" {
		return result, errors.New("package not verified installed for user 0")
	}
	id := fields["appId"]
	if id == "" {
		id = fields["userId"]
	}
	if fields["appId"] != "" && fields["userId"] != "" && fields["appId"] != fields["userId"] {
		return result, errors.New("ambiguous package UID")
	}
	uid, err := strconv.Atoi(id)
	if err != nil || uid < 0 {
		return result, errors.New("invalid package UID")
	}
	if _, err := strconv.ParseUint(fields["versionCode"], 10, 64); err != nil {
		return result, errors.New("invalid package version")
	}
	if fields["userFirstInstallTime"] != "" {
		fields["firstInstallTime"] = fields["userFirstInstallTime"]
	}
	if !strings.HasPrefix(fields["codePath"], "/") || fields["firstInstallTime"] == "" || fields["lastUpdateTime"] == "" {
		return result, errors.New("incomplete package generation")
	}
	if fields["suspended"] != "true" && fields["suspended"] != "false" {
		return result, errors.New("unknown package suspension")
	}
	if !validEnabledMode(fields["enabled"]) {
		return result, errors.New("unknown package enablement mode")
	}
	sum := sha256.Sum256([]byte(strings.Join([]string{pkg, id, fields["codePath"], fields["versionCode"], fields["firstInstallTime"], fields["lastUpdateTime"]}, "\x00")))
	result.identity = hex.EncodeToString(sum[:])
	result.enabled = fields["enabled"]
	result.suspended = fields["suspended"] == "true"
	if !result.suspended && len(result.suspendOwners) > 0 {
		return packageObservation{}, errors.New("inconsistent suspension owners")
	}
	return result, nil
}
func validEnabledMode(s string) bool { return s == "0" || s == "1" || s == "2" || s == "3" || s == "4" }

type settingRecord struct{ old, target, boot, identity string }

func (r settingRecord) encode() string {
	return strings.Join([]string{"v1", r.old, r.target, r.boot, r.identity}, ":")
}
func decodeSetting(key, raw string) (settingRecord, error) {
	var r settingRecord
	p := strings.Split(raw, ":")
	if len(p) == 1 {
		r.old = raw
	} else if len(p) == 5 && p[0] == "v1" && processBootDigest.MatchString(p[3]) {
		r = settingRecord{p[1], p[2], p[3], p[4]}
	} else {
		return r, errors.New("invalid setting recovery record")
	}
	switch {
	case key == "wifi-enabled":
		if r.old != "true" || (r.boot != "" && (r.target != "false" || r.identity != "-")) {
			return r, errors.New("invalid Wi-Fi preimage")
		}
	case key == "low_ram":
		if (r.old != "true" && r.old != "false") || (r.boot != "" && (r.target != "true" || r.identity != "-")) {
			return r, errors.New("invalid low-RAM preimage")
		}
	case key == "gms-enabled":
		if r.boot == "" {
			if r.old != "true" {
				return r, errors.New("invalid legacy GMS preimage")
			}
		} else if (r.old != "0" && r.old != "1") || r.target != "2" || !processBootDigest.MatchString(r.identity) {
			return r, errors.New("invalid GMS preimage")
		}
	case strings.HasPrefix(key, "suspend:user0:"):
		if !packageName.MatchString(strings.TrimPrefix(key, "suspend:user0:")) || r.old != "false" || (r.boot != "" && (r.target != "true" || !processBootDigest.MatchString(r.identity))) {
			return r, errors.New("invalid suspension preimage")
		}
	default:
		return r, errors.New("unknown setting recovery key")
	}
	return r, nil
}
func (e *Engine) observeSetting(key string) (string, string, error) {
	switch {
	case key == "wifi-enabled":
		out, err := e.R.Run("cmd", "wifi", "status")
		if err != nil {
			return "", "", err
		}
		v, err := originalWiFiEnabled(out)
		if err != nil {
			return "", "", err
		}
		// The radio status alone is insufficient during transitions and
		// airplane mode. Verify the persisted desired setting too.
		persisted, err := e.R.Run("settings", "get", "global", "wifi_on")
		if err != nil {
			return "", "", err
		}
		airplane, err := e.R.Run("settings", "get", "global", "airplane_mode_on")
		if err != nil {
			return "", "", err
		}
		if strings.TrimSpace(airplane) != "0" || (strings.TrimSpace(persisted) != "0" && strings.TrimSpace(persisted) != "1") || (strings.TrimSpace(persisted) == "1") != v {
			return "", "", errors.New("Wi-Fi state transitioning or airplane-mode policy active")
		}
		return strconv.FormatBool(v), "-", nil
	case key == "low_ram":
		out, err := e.R.Run("getprop", "ro.config.low_ram")
		out = strings.TrimSpace(out)
		if err == nil && out != "true" && out != "false" {
			err = errors.New("unknown low-RAM property")
		}
		return out, "-", err
	case key == "gms-enabled":
		p, err := e.observePackage(gmsPackage)
		if err != nil {
			return "", "", err
		}
		enabled, err := e.initiallyEnabledGMS()
		if err != nil {
			return "", "", err
		}
		if (p.enabled == "0" || p.enabled == "1") != enabled {
			return "", "", errors.New("GMS effective enablement disagrees with recorded mode")
		}
		return p.enabled, p.identity, nil
	case strings.HasPrefix(key, "suspend:user0:"):
		p, err := e.observePackage(strings.TrimPrefix(key, "suspend:user0:"))
		if err != nil {
			return "", "", err
		}
		if !p.suspended {
			return "false", p.identity, nil
		}
		if len(p.suspendOwners) == 1 && (p.suspendOwners[0] == "root" || p.suspendOwners[0] == "<0>root") {
			return "true", p.identity, nil
		}
		return "foreign", p.identity, nil
	}
	return "", "", errors.New("unknown setting")
}
func (e *Engine) mutateSetting(key, value string) error {
	var err error
	switch {
	case key == "wifi-enabled":
		mode := "disable"
		if value == "true" {
			mode = "enable"
		}
		_, err = e.R.Run("svc", "wifi", mode)
	case key == "low_ram":
		_, err = e.R.Run("resetprop", "-n", "ro.config.low_ram", value)
	case key == "gms-enabled":
		mode := map[string]string{"0": "default-state", "1": "enable", "2": "disable"}[value]
		if mode == "" {
			return errors.New("unsupported GMS setting")
		}
		_, err = e.R.Run("pm", mode, "--user", "0", gmsPackage)
	case strings.HasPrefix(key, "suspend:user0:"):
		mode := "unsuspend"
		if value == "true" {
			mode = "suspend"
		}
		_, err = e.R.Run("pm", mode, "--user", "0", strings.TrimPrefix(key, "suspend:user0:"))
	default:
		return errors.New("unknown setting")
	}
	return err
}

// Wi-Fi may transition asynchronously. Observe boundedly, never retry a write.
func (e *Engine) verifySetting(key, value, identity, boot string, settle bool) error {
	attempts := 1
	if key == "wifi-enabled" && settle {
		attempts = 20
	}
	for i := 0; i < attempts; i++ {
		b, err := e.processBoot()
		if err != nil || b != boot {
			return errors.New("boot changed during setting operation")
		}
		got, id, err := e.observeSetting(key)
		if err == nil && id == identity && got == value {
			// Bracket the observation: a reboot during a slow package/radio probe
			// must not authorize a write or journal release.
			if after, err := e.processBoot(); err != nil || after != boot {
				return errors.New("boot changed during setting observation")
			}
			return nil
		}
		if err == nil && id != identity {
			return errors.New("package changed during setting operation")
		}
		if i+1 < attempts {
			time.Sleep(100 * time.Millisecond)
		}
	}
	return fmt.Errorf("%s readback did not confirm %s", key, value)
}
func (e *Engine) applySetting(key, target string, undo func(string, func() error)) error {
	boot, err := e.processBoot()
	if err != nil {
		return err
	}
	old, id, err := e.observeSetting(key)
	if err != nil {
		return err
	}
	if raw, ok := e.original[key]; ok {
		r, err := decodeSetting(key, raw)
		if err != nil {
			return err
		}
		if r.boot != boot || r.identity != id || r.target != target || old != target {
			return errors.New("unreconciled setting ownership")
		}
		return nil
	}
	if key == "gms-enabled" && old != "0" && old != "1" {
		return errors.New("GMS changed after enabled-state probe")
	}
	if strings.HasPrefix(key, "suspend:user0:") && old == "foreign" {
		return nil
	} // already suspended by another actor
	if old == target {
		return nil
	}
	r := settingRecord{old, target, boot, id}
	raw := r.encode()
	if _, err := decodeSetting(key, raw); err != nil {
		return err
	}
	if err = e.remember(key, raw); err != nil {
		return err
	}
	attempted := false
	verified := false
	undo(key, func() error {
		if attempted && !verified {
			return errors.New("setting mutation outcome unverified; retain WAL for reconciliation")
		}
		_, err := e.restoreSetting(key, raw)
		return err
	})
	if err = e.verifySetting(key, old, id, boot, false); err != nil {
		return err
	}
	attempted = true
	if err = e.mutateSetting(key, target); err != nil {
		return err
	}
	if err = e.verifySetting(key, target, id, boot, true); err != nil {
		return err
	}
	verified = true
	return nil
}

// CheckSettingRecovery is also used by the daemon's interrupted safe command.
// A persistent setting must not be attributed to XBS merely because its value
// still matches after reboot. No writes are authorized for legacy records.
func (e *Engine) checkSetting(key, raw string, complete bool) (settingRecord, string, error) {
	r, err := decodeSetting(key, raw)
	if err != nil {
		return r, "", err
	}
	boot, err := e.processBoot()
	if err != nil {
		return r, "", err
	}
	if key == "low_ram" && r.boot != "" && r.boot != boot {
		return r, "prior_boot_retired", nil
	}
	value, id, err := e.observeSetting(key)
	if err != nil {
		return r, "", err
	}
	if after, err := e.processBoot(); err != nil || after != boot {
		return r, "", errors.New("boot changed during recovery observation")
	}
	if r.boot != "" && id != r.identity {
		return r, "", errors.New("package generation changed; retaining recovery record")
	}
	if r.boot == "" && key == "gms-enabled" {
		return r, "", errors.New("legacy GMS record lacks exact enablement mode")
	}
	if value == r.old {
		return r, "already_restored", nil
	}
	if complete || r.boot == "" || r.boot != boot || value != r.target {
		return r, "", errors.New("unproven setting ownership; retaining recovery record")
	}
	return r, "owned", nil
}
func (e *Engine) CheckSettingRecovery(key, raw string, complete bool) error {
	_, _, err := e.checkSetting(key, raw, complete)
	return err
}
func (e *Engine) restoreSetting(key, raw string) (string, error) {
	r, state, err := e.checkSetting(key, raw, false)
	if err != nil || state != "owned" {
		return state, err
	}
	if err = e.verifySetting(key, r.target, r.identity, r.boot, false); err != nil {
		return "", err
	}
	if err = e.mutateSetting(key, r.old); err != nil {
		return "", err
	}
	if err = e.verifySetting(key, r.old, r.identity, r.boot, true); err != nil {
		return "", err
	}
	return "restored", nil
}
func (e *Engine) RestoreSettingRecord(key, raw string) error {
	_, err := e.restoreSetting(key, raw)
	return err
}

func settingKeys(values map[string]string) []string {
	var out []string
	for key := range values {
		switch RecoveryResource(key) {
		case "wifi", "low-ram", "gms", "app-packages":
			out = append(out, key)
		}
	}
	sort.Strings(out)
	return out
}
