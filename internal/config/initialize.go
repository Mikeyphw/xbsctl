package config

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"

	"github.com/Mikeyphw/xbsctl/internal/fsutil"
)

// createDefaultIfAbsent publishes complete, synced bytes without replacing an
// existing destination, including an editor that wins the publication race.
// If the filesystem cannot publish atomically without replacement, refuse.
func createDefaultIfAbsent(path string, data []byte) (bool, error) {
	if err := safeMkdirAll(filepath.Dir(path)); err != nil {
		return false, err
	}
	existing := func() (bool, error) {
		st, err := os.Lstat(path)
		if err != nil {
			return false, err
		}
		if !st.Mode().IsRegular() {
			return false, fmt.Errorf("unsafe existing default destination: %s", path)
		}
		return false, nil
	}
	if _, err := os.Lstat(path); err == nil {
		return existing()
	} else if !errors.Is(err, os.ErrNotExist) {
		return false, err
	}
	f, err := os.CreateTemp(filepath.Dir(path), "."+filepath.Base(path)+"-init-*.tmp")
	if err != nil {
		return false, err
	}
	tmp := f.Name()
	defer os.Remove(tmp)
	n, err := f.Write(data)
	if err == nil && n != len(data) {
		err = fmt.Errorf("incomplete initial default write")
	}
	if err == nil {
		err = f.Chmod(0644)
	}
	if err == nil {
		err = f.Sync()
	}
	closeErr := f.Close()
	if err == nil {
		err = closeErr
	}
	if err != nil {
		return false, err
	}
	if err = fsutil.RenameNoReplace(tmp, path); errors.Is(err, os.ErrExist) {
		return existing()
	} else if err != nil {
		return false, fmt.Errorf("atomic default publication unavailable: %w", err)
	}
	// Shared Android storage may not support directory fsync; retain the
	// existing platform policy. No partial file is published before this point.
	if dir, e := os.Open(filepath.Dir(path)); e == nil {
		_ = dir.Sync()
		_ = dir.Close()
	}
	return true, nil
}

// Initialize validates existing bytes and creates defaults exclusively.
func Initialize() (bool, error) {
	_, generation, err := LoadWithSourceDigest()
	if err != nil {
		return false, err
	}
	if generation != "" {
		return false, nil
	}
	data, err := json.MarshalIndent(Default(), "", "  ")
	if err != nil {
		return false, err
	}
	created, err := createDefaultIfAbsent(ResolvePaths().Config, append(data, '\n'))
	if err != nil {
		return false, err
	}
	_, observed, err := LoadWithSourceDigest()
	if err != nil {
		return false, err
	}
	if observed == "" {
		return false, fmt.Errorf("configuration disappeared during initialization")
	}
	return created, nil
}
