// Command edge-daemon is the OmniHarness edge sync daemon.
//
// It assembles the config, bbolt WAL, filesystem watcher, WebSocket transport,
// and the syncloop coordinator that connects watcher events to the durable WAL
// and the cloud gateway. SIGINT/SIGTERM stops the watcher, drains its debounce
// flush, waits for readers, then closes bbolt.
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
	"github.com/edgepilot/omniharness/edge-daemon/syncloop"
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
// canceled the context, the watcher has flushed, and the store has been closed
// (flushing bbolt).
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
	// Close runs after every goroutine that may write to bbolt has been joined.
	defer func() {
		_ = st.Close()
	}()

	// The watcher emits into a bounded channel. On shutdown it flushes the
	// current debounce window before Run returns, so the channel is closed only
	// after that flush.
	events := make(chan watcher.Event, 256)
	var loop *syncloop.Loop
	w, err := watcher.New(
		cfg.LocalDir,
		time.Duration(cfg.DebounceMS)*time.Millisecond,
		nil,
		func(event watcher.Event) { events <- event },
		watcher.WithNeedsFullReconcile(func() {
			if loop != nil {
				loop.RequestReconcile()
			}
		}),
	)
	if err != nil {
		return fmt.Errorf("start watcher: %w", err)
	}

	client := &transport.Client{
		URL:         cfg.CloudWSURL,
		Token:       cfg.Token,
		WorkspaceID: cfg.WorkspaceID,
		DeviceID:    "local",
	}
	loop, err = syncloop.New(syncloop.Config{
		WorkspaceID: cfg.WorkspaceID,
		DeviceID:    "local",
		LocalDir:    cfg.LocalDir,
		Store:       st,
		Transport:   client,
		Ignore:      w.Ignored,
	})
	if err != nil {
		return err
	}
	client.OnMessage = loop.HandleMessage
	client.Hello = loop.Hello

	transportErr := make(chan error, 1)
	go func() { transportErr <- client.Run(ctx) }()

	loopErr := make(chan error, 1)
	go func() { loopErr <- loop.Run(ctx) }()

	watchDone := make(chan struct{})
	go func() {
		defer close(watchDone)
		w.Run(ctx)
		close(events)
	}()

	eventDone := make(chan struct{})
	go func() {
		defer close(eventDone)
		for event := range events {
			loop.HandleEvent(event)
			if len(events) == 0 {
				loop.MaybeReconcile()
			}
		}
	}()

	// An overflow can fire with no queued event to piggyback on; poll while the
	// channel is drained so the reconcile HELLO is not starved.
	go func() {
		ticker := time.NewTicker(100 * time.Millisecond)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				if len(events) == 0 {
					loop.MaybeReconcile()
				}
			}
		}
	}()

	var transportFailure error
	transportReturned := false
	select {
	case <-ctx.Done():
	case err := <-transportErr:
		transportReturned = true
		if err != nil && !errors.Is(err, context.Canceled) {
			transportFailure = fmt.Errorf("transport: %w", err)
		}
		// Stop the watcher and transport together rather than leaving one half
		// running after the other failed.
		stop()
	}

	// Wait for the watcher's final flush, the forwarding goroutine, and any
	// in-flight transport reader before returning (and closing bbolt).
	<-watchDone
	<-eventDone
	if !transportReturned {
		<-transportErr
	}
	<-loopErr
	if transportFailure != nil {
		return transportFailure
	}
	return nil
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
		if dir := strings.TrimSpace(getenv("HARNESS_DEFAULT_DB_DIR")); dir != "" {
			// Container convention from spec §7.2.2: a fixed WAL outside the
			// synced tree, independent of the process home directory.
			cfg.DBPath = filepath.Join(dir, ".harness_sync.db")
		} else {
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
