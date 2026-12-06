package main

import (
	"os"
	"path/filepath"
	"strconv"
	"testing"
)

func envFunc(values map[string]string) func(string) string {
	return func(key string) string { return values[key] }
}

func noEnv(string) string { return "" }

func requiredFlags(localDir string) []string {
	return []string{
		"--workspace-id", "demo-ws",
		"--local-dir", localDir,
		"--cloud-ws-url", "ws://127.0.0.1:8100/ws/sync/demo-ws",
		"--token", "flag-token",
	}
}

func TestParseConfigDefaultsAndEnv(t *testing.T) {
	localDir := filepath.Join(t.TempDir(), "workspace")
	env := map[string]string{
		"HARNESS_WORKSPACE_ID": "env-ws",
		"HARNESS_LOCAL_DIR":    localDir,
		"HARNESS_CLOUD_WS_URL": "ws://127.0.0.1:8100/ws/sync/env-ws",
		"HARNESS_SYNC_TOKEN":   "env-token",
	}

	cfg, err := parseConfig(nil, envFunc(env))
	if err != nil {
		t.Fatalf("parseConfig(env): %v", err)
	}
	if cfg.WorkspaceID != "env-ws" {
		t.Errorf("WorkspaceID = %q, want env-ws", cfg.WorkspaceID)
	}
	if cfg.LocalDir != localDir {
		t.Errorf("LocalDir = %q, want %q", cfg.LocalDir, localDir)
	}
	if cfg.CloudWSURL != env["HARNESS_CLOUD_WS_URL"] {
		t.Errorf("CloudWSURL = %q", cfg.CloudWSURL)
	}
	if cfg.Token != "env-token" {
		t.Errorf("Token = %q, want env-token", cfg.Token)
	}
	if cfg.DebounceMS != 200 {
		t.Errorf("DebounceMS = %d, want default 200", cfg.DebounceMS)
	}
	home, err := os.UserHomeDir()
	if err != nil {
		t.Fatalf("UserHomeDir: %v", err)
	}
	wantDB := filepath.Join(home, ".omniharness", "env-ws.db")
	if cfg.DBPath != wantDB {
		t.Errorf("DBPath = %q, want %q", cfg.DBPath, wantDB)
	}

	// Explicit flags override the environment, and an explicit --db is kept.
	dbPath := filepath.Join(t.TempDir(), "explicit.db")
	cfg, err = parseConfig([]string{
		"--workspace-id", "flag-ws",
		"--local-dir", localDir,
		"--cloud-ws-url", "ws://flag.example/ws/sync/flag-ws",
		"--token", "flag-token",
		"--db", dbPath,
		"--debounce-ms", "300",
	}, envFunc(env))
	if err != nil {
		t.Fatalf("parseConfig(flags): %v", err)
	}
	if cfg.WorkspaceID != "flag-ws" || cfg.Token != "flag-token" {
		t.Errorf("flags did not override env: %#v", cfg)
	}
	if cfg.CloudWSURL != "ws://flag.example/ws/sync/flag-ws" {
		t.Errorf("CloudWSURL = %q", cfg.CloudWSURL)
	}
	if cfg.DBPath != dbPath {
		t.Errorf("DBPath = %q, want %q", cfg.DBPath, dbPath)
	}
	if cfg.DebounceMS != 300 {
		t.Errorf("DebounceMS = %d, want 300", cfg.DebounceMS)
	}
}

func TestParseConfigRejectsDBInsideLocalDir(t *testing.T) {
	root := t.TempDir()
	localDir := filepath.Join(root, "workspace")
	if err := os.MkdirAll(localDir, 0o755); err != nil {
		t.Fatal(err)
	}

	withDB := func(db string) []string {
		return append(requiredFlags(localDir), "--db", db)
	}

	for _, db := range []string{
		filepath.Join(localDir, "sync.db"),
		filepath.Join(localDir, "nested", "sync.db"),
		localDir,
	} {
		if _, err := parseConfig(withDB(db), noEnv); err == nil {
			t.Errorf("parseConfig accepted --db %q inside --local-dir %q", db, localDir)
		}
	}

	if _, err := parseConfig(withDB(filepath.Join(root, "sync.db")), noEnv); err != nil {
		t.Errorf("parseConfig rejected a database outside --local-dir: %v", err)
	}

	// A symlinked local directory must not hide the database's real location.
	realLocal := filepath.Join(root, "real-workspace")
	if err := os.MkdirAll(realLocal, 0o755); err != nil {
		t.Fatal(err)
	}
	linkedLocal := filepath.Join(root, "linked-workspace")
	if err := os.Symlink(realLocal, linkedLocal); err != nil {
		t.Logf("skipping symlink containment case: %v", err)
		return
	}
	args := []string{
		"--workspace-id", "demo-ws",
		"--local-dir", linkedLocal,
		"--cloud-ws-url", "ws://127.0.0.1:8100/ws/sync/demo-ws",
		"--token", "flag-token",
		"--db", filepath.Join(realLocal, "sync.db"),
	}
	if _, err := parseConfig(args, noEnv); err == nil {
		t.Errorf("parseConfig followed a symlinked local dir and accepted an inside --db")
	}
}

func TestParseConfigContainerDefaultDB(t *testing.T) {
	root := t.TempDir()
	localDir := filepath.Join(root, "workspace")
	if err := os.MkdirAll(localDir, 0o755); err != nil {
		t.Fatal(err)
	}
	dbDir := filepath.Join(root, "edge-data")
	env := map[string]string{"HARNESS_DEFAULT_DB_DIR": dbDir}

	cfg, err := parseConfig(requiredFlags(localDir), envFunc(env))
	if err != nil {
		t.Fatalf("parseConfig: %v", err)
	}
	if want := filepath.Join(dbDir, ".harness_sync.db"); cfg.DBPath != want {
		t.Errorf("DBPath = %q, want %q", cfg.DBPath, want)
	}

	// An explicit --db still wins over the container default.
	explicit := filepath.Join(root, "explicit.db")
	cfg, err = parseConfig(append(requiredFlags(localDir), "--db", explicit), envFunc(env))
	if err != nil {
		t.Fatalf("parseConfig(explicit): %v", err)
	}
	if cfg.DBPath != explicit {
		t.Errorf("DBPath = %q, want %q", cfg.DBPath, explicit)
	}
}

func TestParseConfigClampsDebounce(t *testing.T) {
	root := t.TempDir()
	localDir := filepath.Join(root, "workspace")
	if err := os.MkdirAll(localDir, 0o755); err != nil {
		t.Fatal(err)
	}
	dbPath := filepath.Join(root, "sync.db")

	for _, tc := range []struct {
		in   int
		want int
	}{
		{in: -5, want: 50},
		{in: 10, want: 50},
		{in: 50, want: 50},
		{in: 200, want: 200},
		{in: 1999, want: 1999},
		{in: 2000, want: 2000},
		{in: 5000, want: 2000},
	} {
		args := append(requiredFlags(localDir), "--db", dbPath, "--debounce-ms", strconv.Itoa(tc.in))
		cfg, err := parseConfig(args, noEnv)
		if err != nil {
			t.Fatalf("parseConfig(debounce=%d): %v", tc.in, err)
		}
		if cfg.DebounceMS != tc.want {
			t.Errorf("DebounceMS for %d = %d, want %d", tc.in, cfg.DebounceMS, tc.want)
		}
	}
}

func TestParseConfigRejectsEmptyRequired(t *testing.T) {
	localDir := t.TempDir()
	dbPath := filepath.Join(t.TempDir(), "sync.db")
	cases := map[string][]string{
		"workspace": {"--local-dir", localDir, "--cloud-ws-url", "ws://x", "--db", dbPath},
		"local":     {"--workspace-id", "ws", "--cloud-ws-url", "ws://x", "--db", dbPath},
		"cloud url": {"--workspace-id", "ws", "--local-dir", localDir, "--db", dbPath},
	}
	for name, args := range cases {
		if _, err := parseConfig(args, noEnv); err == nil {
			t.Errorf("parseConfig accepted missing %s", name)
		}
	}
}
