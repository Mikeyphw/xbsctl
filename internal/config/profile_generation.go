package config

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
)

// SourceDigest observes the exact current bytes without initializing or changing configuration.
func SourceDigest() (string, error) {
	path := ResolvePaths().Config
	fd, err := syscall.Open(path, syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK|syscall.O_CLOEXEC, 0)
	if errors.Is(err, os.ErrNotExist) {
		return "", nil
	}
	if err != nil {
		return "", err
	}
	f := os.NewFile(uintptr(fd), path)
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		return "", err
	}
	if !st.Mode().IsRegular() || st.Size() > 2*1024*1024 {
		return "", fmt.Errorf("unsafe config source")
	}
	data, err := io.ReadAll(io.LimitReader(f, 2*1024*1024+1))
	if err != nil {
		return "", err
	}
	if len(data) > 2*1024*1024 {
		return "", fmt.Errorf("oversized config source")
	}
	after, err := os.Lstat(path)
	if err != nil || !os.SameFile(st, after) || st.Size() != after.Size() || !st.ModTime().Equal(after.ModTime()) {
		return "", fmt.Errorf("config source changed during observation")
	}
	return fmt.Sprintf("%x", sha256.Sum256(data)), nil
}

// UpdateKey shares the companion's existing root-side directory lock and journal guard.
// Arbitrary external editors are not cooperative; detect their changed preimage before replacement.
func UpdateKey(key, value, expected string) (map[string]any, error) {
	p := ResolvePaths()
	root := filepath.Join(p.ExternalRoot, "backups", "transactions")
	if err := safeMkdirAll(root); err != nil {
		return nil, err
	}
	lock := filepath.Join(root, ".lock")
	if err := os.Mkdir(lock, 0700); err != nil {
		return nil, fmt.Errorf("configuration transaction busy or unresolved: %w", err)
	}
	token := make([]byte, 16)
	if _, err := rand.Read(token); err != nil {
		_ = os.Remove(lock)
		return nil, err
	}
	id := "cli-" + hex.EncodeToString(token)
	// Same id/pid metadata as companion. Never remove an unrecognized lock.
	if err := os.WriteFile(filepath.Join(lock, "id"), []byte(id+"\n"), 0600); err != nil {
		_ = os.Remove(lock)
		return nil, err
	}
	defer func() {
		if raw, err := readRegular(filepath.Join(lock, "id"), 128); err == nil && strings.TrimSpace(string(raw)) == id {
			_ = os.Remove(filepath.Join(lock, "pid"))
			_ = os.Remove(filepath.Join(lock, "id"))
			_ = os.Remove(lock)
		}
	}()
	if err := os.WriteFile(filepath.Join(lock, "pid"), []byte(fmt.Sprintf("%d\n", os.Getpid())), 0600); err != nil {
		return nil, err
	}
	if err := guardCompanionTransaction(root); err != nil {
		return nil, err
	}
	cfg, base, err := LoadWithSourceDigest()
	if err != nil {
		return nil, err
	}
	if expected != "" && expected != base {
		return nil, fmt.Errorf("configuration generation changed; reload before saving")
	}
	if err = SetByKey(cfg, key, value); err != nil {
		return nil, err
	}
	observed, err := SourceDigest()
	if err != nil || observed != base {
		return nil, fmt.Errorf("configuration changed during edit; retry after review")
	}
	return saveWithGeneration(cfg, &base)
}
func readRegular(path string, bound int64) ([]byte, error) {
	fd, err := syscall.Open(path, syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK|syscall.O_CLOEXEC, 0)
	if err != nil {
		return nil, err
	}
	f := os.NewFile(uintptr(fd), path)
	defer f.Close()
	st, err := f.Stat()
	if err != nil || !st.Mode().IsRegular() {
		return nil, fmt.Errorf("invalid transaction file")
	}
	raw, err := io.ReadAll(io.LimitReader(f, bound+1))
	if err != nil || int64(len(raw)) > bound {
		return nil, fmt.Errorf("transaction file exceeds bounds")
	}
	return raw, nil
}
func guardCompanionTransaction(root string) error {
	pointer, err := readRegular(filepath.Join(root, "latest"), 128)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	id := strings.TrimSpace(string(pointer))
	if !regexp.MustCompile(`^[A-Za-z0-9_-]+$`).MatchString(id) {
		return fmt.Errorf("unresolved prior transaction identifier")
	}
	dir := filepath.Join(root, id)
	st, err := os.Lstat(dir)
	if err != nil || !st.IsDir() || st.Mode()&os.ModeSymlink != 0 {
		return fmt.Errorf("unresolved prior transaction directory")
	}
	raw, err := readRegular(filepath.Join(dir, "status"), 2048)
	if err != nil {
		return err
	}
	state := ""
	for _, line := range strings.Split(string(raw), "\n") {
		if strings.HasPrefix(line, "status=") {
			if state != "" {
				return fmt.Errorf("ambiguous transaction status")
			}
			state = strings.TrimPrefix(line, "status=")
		}
	}
	switch state {
	case "committed", "rolled_back", "recovered":
		return nil
	}
	return fmt.Errorf("unresolved prior configuration transaction")
}
