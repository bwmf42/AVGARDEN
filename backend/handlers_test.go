package main

import (
	"os"
	"path/filepath"
	"strconv"
	"syscall"
	"testing"
)

func TestAppendToQueuePreservesGroupReadModeNonRoot(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("requires non-root execution")
	}
	previousQueue := queuePath
	t.Cleanup(func() { queuePath = previousQueue })
	dir := t.TempDir()
	queuePath = filepath.Join(dir, "download_queue.txt")
	t.Setenv("DOWNLOAD_TARGETS_PATH", filepath.Join(dir, "download_targets.json"))

	if err := os.WriteFile(queuePath, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	before, err := os.Stat(queuePath)
	if err != nil {
		t.Fatal(err)
	}
	previousGID := before.Sys().(*syscall.Stat_t).Gid
	configuredGID := 1000
	if previousGID == uint32(configuredGID) {
		configuredGID++
	}
	t.Setenv("REPLACE_CN_GUARD_GID", strconv.Itoa(configuredGID))

	if err := appendToQueue("DEMO-036", "qb"); err != nil {
		t.Fatal(err)
	}
	after, err := os.Stat(queuePath)
	if err != nil {
		t.Fatal(err)
	}
	if got := after.Mode().Perm(); got != 0o640 {
		t.Errorf("queue permissions = %04o, want 0640", got)
	}
	if got := after.Sys().(*syscall.Stat_t).Gid; got != previousGID {
		t.Errorf("queue GID = %d, want %d", got, previousGID)
	}
}
