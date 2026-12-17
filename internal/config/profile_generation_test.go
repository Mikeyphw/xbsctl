package config

import (
	"os"
	"path/filepath"
	"testing"
)

func TestR11eProfileGenerationAndConcurrentCompanionLock(t *testing.T) {
	setup(t)
	if _, err := Save(Default()); err != nil {
		t.Fatal(err)
	}
	base, err := SourceDigest()
	if err != nil || len(base) != 64 {
		t.Fatalf("generation %q %v", base, err)
	}
	root := filepath.Join(ResolvePaths().ExternalRoot, "backups", "transactions")
	lock := filepath.Join(root, ".lock")
	if err := os.MkdirAll(lock, 0700); err != nil {
		t.Fatal(err)
	}
	if _, err := UpdateKey("header.log_level", "4", base); err == nil {
		t.Fatal("concurrent companion transaction ignored")
	}
	if after, _ := SourceDigest(); after != base {
		t.Fatal("locked edit mutated config")
	}
	if err := os.Remove(lock); err != nil {
		t.Fatal(err)
	}
	if _, err := UpdateKey("header.log_level", "4", base); err != nil {
		t.Fatal(err)
	}
	next, _ := SourceDigest()
	if next == base {
		t.Fatal("no generation change")
	}
	if _, err := UpdateKey("header.log_level", "2", base); err == nil {
		t.Fatal("stale generation accepted")
	}
	if after, _ := SourceDigest(); after != next {
		t.Fatal("stale edit mutated config")
	}
}
func TestR11eProfileUpdateRefusesUnresolvedJournal(t *testing.T) {
	setup(t)
	if _, err := Save(Default()); err != nil {
		t.Fatal(err)
	}
	base, _ := SourceDigest()
	root := filepath.Join(ResolvePaths().ExternalRoot, "backups", "transactions")
	if err := os.MkdirAll(filepath.Join(root, "tx"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "latest"), []byte("tx\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "tx", "status"), []byte("status=reload_pending\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := UpdateKey("header.log_level", "4", base); err == nil {
		t.Fatal("unresolved previous transaction ignored")
	}
	if after, _ := SourceDigest(); after != base {
		t.Fatal("unexpected mutation")
	}
	if err := os.WriteFile(filepath.Join(root, "tx", "status"), []byte("status=committed\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := UpdateKey("header.log_level", "4", base); err != nil {
		t.Fatal(err)
	}
}
