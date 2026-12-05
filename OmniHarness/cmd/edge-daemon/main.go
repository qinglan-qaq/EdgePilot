// Command edge-daemon is the OmniHarness edge sync daemon.
//
// It assembles the config, bbolt WAL, filesystem watcher, and WebSocket
// transport. The reconcile/sync loop that connects watcher events to store and
// transport is added in Task 9; this task stops at process assembly.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"github.com/edgepilot/omniharness/edge-daemon/store"
	"github.com/edgepilot/omniharness/edge-daemon/transport"
	"github.com/edgepilot/omniharness/edge-daemon/watcher"
)

const (
	debounceDefaultMS = 200
	debounceMinMS     = 50
	debounceMaxMS     = 2000
)

// Config is the resolved daemon configuration from flags and environment.
type Config struct {
	WorkspaceID string
	LocalDir    string
	CloudWSURL  string
	Token       string
	DBPath      string
	DebounceMS  int
}

func main() {
	if err := run(os.Args[1:], os.Getenv); err != nil {
		fmt.Fprintf(os.Stderr, "edge-daemon: %v\n", err)
		os.Exit(1)
	}
}

// run is the process assembly seam. It returns after SIGINT/SIGTERM has
// canceled the context and the store has been closed (flushing bbolt).
func run(args []string, getenv func(string) string) error {
	cfg, err := parseConfig(args, getenv)
	if err != nil {
		return err
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	st, err := store.Open(cfg.DBPath)
	if err != nil {
		return fmt.Errorf("open store: %w", err)
	}
	// Close runs bbolt's close path, which flushes the WAL before exit.
	defer func() {
		_ = st.Close()
	}()

	// The emit callback is intentionally empty in Task 6. Task 9 wires these
	// events into store.Append and transport.Send.
	w, err := watcher.New(cfg.LocalDir, time.Duration(cfg.DebounceMS)*time.Millisecond, nil, func(watcher.Event) {})
	if err != nil {
		return fmt.Errorf("start watcher: %w", err)
	}

	client := &transport.Client{
		URL:         cfg.CloudWSURL,
		Token:       cfg.Token,
		WorkspaceID: cfg.WorkspaceID,
		DeviceID:    "local",
	}

	transportErr := make(chan error, 1)
	go func() { transportErr <- client.Run(ctx) }()
	go w.Run(ctx)

	select {
	case <-ctx.Done():
		// Wait for the transport to observe cancellation and close its socket
		// before the deferred store.Close flushes the WAL.
		<-transportErr
		return nil
	case err := <-transportErr:
		if err != nil && !errors.Is(err, context.Canceled) {
			return fmt.Errorf("transport: %w", err)
		}
		return nil
	}
}

// parseConfig resolves flags with environment fallbacks, validates the required
// connection fields, clamps the debounce window, and enforces that --db lives
// outside --local-dir.
func parseConfig(args []string, getenv func(string) string) (Config, error) {
	if getenv == nil {
		getenv = func(string) string { return "" }
	}

	fs := flag.NewFlagSet("edge-daemon", flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	workspaceID := fs.String("workspace-id", "", "workspace id")
	localDir := fs.String("local-dir", "", "local workspace directory")
	cloudURL := fs.String("cloud-ws-url", "", "cloud WebSocket URL")
	token := fs.String("token", "", "sync bearer token")
	dbPath := fs.String("db", "", "bbolt database path (outside --local-dir)")
	debounceMS := fs.Int("debounce-ms", debounceDefaultMS, "debounce window in milliseconds (clamped to 50..2000)")
	if err := fs.Parse(args); err != nil {
		return Config{}, err
	}

	cfg := Config{
		WorkspaceID: *workspaceID,
		LocalDir:    *localDir,
		CloudWSURL:  *cloudURL,
		Token:       *token,
		DBPath:      *dbPath,
		DebounceMS:  *debounceMS,
	}
	if cfg.WorkspaceID == "" {
		cfg.WorkspaceID = getenv("HARNESS_WORKSPACE_ID")
	}
	if cfg.LocalDir == "" {
		cfg.LocalDir = getenv("HARNESS_LOCAL_DIR")
	}
	if cfg.CloudWSURL == "" {
		cfg.CloudWSURL = getenv("HARNESS_CLOUD_WS_URL")
	}
	if cfg.Token == "" {
		cfg.Token = getenv("HARNESS_SYNC_TOKEN")
	}

	if strings.TrimSpace(cfg.WorkspaceID) == "" {
		return Config{}, errors.New("workspace id is required (--workspace-id or HARNESS_WORKSPACE_ID)")
	}
	if strings.TrimSpace(cfg.LocalDir) == "" {
		return Config{}, errors.New("local dir is required (--local-dir or HARNESS_LOCAL_DIR)")
	}
	if strings.TrimSpace(cfg.CloudWSURL) == "" {
		return Config{}, errors.New("cloud WebSocket URL is required (--cloud-ws-url or HARNESS_CLOUD_WS_URL)")
	}

	cfg.DebounceMS = clampDuration(cfg.DebounceMS, debounceMinMS, debounceMaxMS)

	if cfg.DBPath == "" {
		home, err := os.UserHomeDir()
		if err != nil {
			return Config{}, fmt.Errorf("resolve default db path: %w", err)
		}
		base := filepath.Join(home, ".omniharness")
		candidate := filepath.Join(base, cfg.WorkspaceID+".db")
		// Keep a workspace id with traversal segments from escaping the
		// default database directory.
		if !pathWithin(resolvePath(base), resolvePath(candidate)) {
			return Config{}, fmt.Errorf("workspace id %q is not a safe default database name; pass --db", cfg.WorkspaceID)
		}
		cfg.DBPath = candidate
	}

	if err := ensureDBOutsideLocalDir(cfg.LocalDir, cfg.DBPath); err != nil {
		return Config{}, err
	}
	return cfg, nil
}

func clampDuration(value, min, max int) int {
	if value < min {
		return min
	}
	if value > max {
		return max
	}
	return value
}

// ensureDBOutsideLocalDir rejects a database inside the synced tree. Both
// paths are resolved through symlinks (as far as they exist) before the
// containment check so a linked local dir cannot hide an inside database.
func ensureDBOutsideLocalDir(localDir, dbPath string) error {
	local := resolvePath(localDir)
	db := resolvePath(dbPath)
	if pathWithin(local, db) {
		return fmt.Errorf("--db %q must be outside --local-dir %q", dbPath, localDir)
	}
	return nil
}

// resolvePath absolutizes p and resolves every symlink in the longest existing
// prefix. Nonexistent trailing components are appended lexically.
func resolvePath(p string) string {
	abs, err := filepath.Abs(p)
	if err != nil {
		return filepath.Clean(p)
	}

	dir := abs
	var suffix []string
	for {
		if resolved, err := filepath.EvalSymlinks(dir); err == nil {
			for i := len(suffix) - 1; i >= 0; i-- {
				resolved = filepath.Join(resolved, suffix[i])
			}
			return filepath.Clean(resolved)
		}
		parent := filepath.Dir(dir)
		if parent == dir {
			return filepath.Clean(abs)
		}
		suffix = append(suffix, filepath.Base(dir))
		dir = parent
	}
}

// pathWithin reports whether candidate is root or lies inside root.
func pathWithin(root, candidate string) bool {
	rel, err := filepath.Rel(root, candidate)
	if err != nil {
		return false
	}
	if rel == "." {
		return true
	}
	if rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
		return false
	}
	return !filepath.IsAbs(rel)
}
