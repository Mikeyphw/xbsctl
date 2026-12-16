package config

import (
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
)

func TestR11GDefaultPublicationNeverReplacesConcurrentWinner(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config")
	var created atomic.Int32
	var wg sync.WaitGroup
	for i := 0; i < 20; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			ok, err := createDefaultIfAbsent(path, []byte("initial"))
			if err != nil {
				t.Error(err)
			}
			if ok {
				created.Add(1)
			}
		}()
	}
	wg.Wait()
	if created.Load() != 1 {
		t.Fatalf("creators=%d", created.Load())
	}
	if err := os.WriteFile(path, []byte("personal"), 0600); err != nil {
		t.Fatal(err)
	}
	if ok, err := createDefaultIfAbsent(path, []byte("default")); ok || err != nil {
		t.Fatalf("replaced existing: %v %v", ok, err)
	}
	if b, err := os.ReadFile(path); err != nil || string(b) != "personal" {
		t.Fatalf("user bytes=%q %v", b, err)
	}
}
func TestR11GDefaultSymlinkAndPartialConfigPreserved(t *testing.T) {
	setup(t)
	p := ResolvePaths()
	if err := EnsureDirs(); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p.Config, []byte("{"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := Initialize(); err == nil {
		t.Fatal("partial config accepted")
	}
	if b, _ := os.ReadFile(p.Config); string(b) != "{" {
		t.Fatal("partial bytes replaced")
	}
	if err := os.Remove(p.Config); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(p.Essentials, p.Config); err != nil {
		t.Fatal(err)
	}
	if _, err := Initialize(); err == nil {
		t.Fatal("symlink accepted")
	}
}
