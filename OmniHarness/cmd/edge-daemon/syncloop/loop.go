// Package syncloop connects the edge daemon's watcher, WAL and transport.
//
// It owns the live sync behaviours that the individual layers deliberately do
// not: manifest construction with delete tombstones, watcher echo suppression,
// ACK tracking and timeout resend, atomic application of cloud UPSERT/DELETE
// frames, conflict materialisation, and the RECONCILE plan.
package syncloop

import (
	"bytes"
	"context"
	cryptorand "crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/edgepilot/omniharness/edge-daemon/reconciler"
	"github.com/edgepilot/omniharness/edge-daemon/store"
	"github.com/edgepilot/omniharness/edge-daemon/watcher"
)

const (
	defaultAckTimeout     = 5 * time.Second
	defaultSuppressWindow = 2 * time.Second
	chunkSize             = 262144
	chunksPerFrame        = 18
	// maxFullBytes keeps a full-content UPSERT under the 8 MiB JSON frame
	// limit after base64 expansion (4/3) and envelope overhead.
	maxFullBytes = 5 * 1024 * 1024
	maxFileBytes = 100 * 1024 * 1024
)

// Filesystem seams. Production uses the os implementations; tests override
// them to inject read, walk and rename failures deterministically instead of
// relying on platform-specific permission behaviour.
var (
	readFileFn   = os.ReadFile
	walkDirFn    = filepath.WalkDir
	atomicRename = os.Rename
	removeFileFn = os.Remove
)

// Store is the bbolt seam used by the loop.
type Store interface {
	Append(store.Event) error
	Pending() ([]store.Event, error)
	GetFile(string) (store.FileState, bool, error)
	MarkAck(eventID string, revision uint64, sha string) error
	DropEvent(eventID string) error
	GetMeta() (store.Meta, error)
	PutMeta(store.Meta) error
	PutConflict(store.Conflict) error
	PutBlocked(path string) error
	ClearBlocked(path string) error
	BlockedTombstones() (map[string]bool, error)
	Snapshot() (store.StoreSnapshot, error)
}

// Transport is the outbound WebSocket seam. transport.Client satisfies it.
type Transport interface {
	Send(ctx context.Context, msg map[string]any) error
}

// Config is the resolved loop configuration.
type Config struct {
	WorkspaceID    string
	DeviceID       string
	LocalDir       string
	Store          Store
	Transport      Transport
	Ignore         func(string) bool
	AckTimeout     time.Duration
	SuppressWindow time.Duration
	Logger         *log.Logger
}

type tracked struct {
	msg         map[string]any
	eventID     string
	sha         string
	storeBacked bool
	deadline    time.Time
	attempts    int
}

type chunkBuffer struct {
	path      string
	fullSHA   string
	totalSize int64
	chunks    map[int64][]byte
	msgIDs    []string
	revision  uint64
	base      *string
	updated   time.Time
}

// Loop is the single-writer sync coordinator for one local directory.
type Loop struct {
	cfg Config

	ctxMu sync.RWMutex
	ctx   context.Context

	mu               sync.Mutex
	exact            map[string]time.Time // path + NUL + sha -> expiry
	sent             map[string]*tracked
	sending          map[string]int // event_id -> in-progress sendPath calls
	reconcilePending bool

	chunkMu sync.Mutex
	chunks  map[string]*chunkBuffer
}

// New validates the configuration and returns a ready loop.
func New(cfg Config) (*Loop, error) {
	if strings.TrimSpace(cfg.WorkspaceID) == "" {
		return nil, errors.New("syncloop: workspace id is required")
	}
	if strings.TrimSpace(cfg.LocalDir) == "" {
		return nil, errors.New("syncloop: local dir is required")
	}
	if cfg.Store == nil {
		return nil, errors.New("syncloop: store is required")
	}
	if cfg.Transport == nil {
		return nil, errors.New("syncloop: transport is required")
	}
	if cfg.DeviceID == "" {
		cfg.DeviceID = "local"
	}
	if cfg.AckTimeout <= 0 {
		cfg.AckTimeout = defaultAckTimeout
	}
	if cfg.SuppressWindow <= 0 {
		cfg.SuppressWindow = defaultSuppressWindow
	}
	if cfg.Logger == nil {
		cfg.Logger = log.Default()
	}
	abs, err := filepath.Abs(cfg.LocalDir)
	if err != nil {
		return nil, fmt.Errorf("syncloop: resolve local dir: %w", err)
	}
	cfg.LocalDir = abs
	return &Loop{
		cfg:     cfg,
		ctx:     context.Background(),
		exact:   make(map[string]time.Time),
		sent:    make(map[string]*tracked),
		sending: make(map[string]int),
		chunks:  make(map[string]*chunkBuffer),
	}, nil
}

// loopContext returns the context Run was started with (Background before Run).
func (l *Loop) loopContext() context.Context {
	l.ctxMu.RLock()
	defer l.ctxMu.RUnlock()
	if l.ctx == nil {
		return context.Background()
	}
	return l.ctx
}

func (l *Loop) setContext(ctx context.Context) {
	if ctx == nil {
		ctx = context.Background()
	}
	l.ctxMu.Lock()
	l.ctx = ctx
	l.ctxMu.Unlock()
}

// Run resends unacknowledged data messages until ctx is canceled.
func (l *Loop) Run(ctx context.Context) error {
	l.setContext(ctx)
	interval := l.cfg.AckTimeout / 2
	if interval <= 0 {
		interval = 10 * time.Millisecond
	}
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-ticker.C:
			l.resendExpired(ctx)
		}
	}
}

// HandleEvent is the watcher emit callback. Suppressed cloud-applied writes are
// dropped here instead of being uploaded back as local changes.
func (l *Loop) HandleEvent(e watcher.Event) {
	if l.isSuppressed(e.Path, e.SHA256) {
		return
	}
	sha := e.SHA256
	if isDeleteOp(e.Op) {
		sha = ""
	}
	eventID, err := newUUID()
	if err != nil {
		l.cfg.Logger.Printf("syncloop: generate event id: %v", err)
		return
	}
	if err := l.cfg.Store.Append(store.Event{
		EventID: eventID,
		Path:    e.Path,
		Op:      e.Op,
		SHA256:  sha,
	}); err != nil {
		l.cfg.Logger.Printf("syncloop: append event for %s: %v", e.Path, err)
		return
	}
	l.sendPath(l.loopContext(), e.Path, eventID, sha, false)
}

// Hello builds the HELLO frame sent on every connection.
func (l *Loop) Hello() (map[string]any, error) {
	manifest, err := l.BuildManifest()
	if err != nil {
		return nil, err
	}
	meta, err := l.cfg.Store.GetMeta()
	if err != nil {
		return nil, err
	}
	entries := make([]any, 0, len(manifest.Entries))
	paths := make([]string, 0, len(manifest.Entries))
	for p := range manifest.Entries {
		paths = append(paths, p)
	}
	sort.Strings(paths)
	for _, p := range paths {
		entry := manifest.Entries[p]
		item := map[string]any{
			"path":               p,
			"sha256":             entry.SHA256,
			"last_synced_sha256": entry.LastSyncedSHA256,
			"deleted":            entry.Deleted,
		}
		if info, statErr := os.Stat(filepath.Join(l.cfg.LocalDir, filepath.FromSlash(p))); statErr == nil && !entry.Deleted {
			item["size"] = info.Size()
			item["mode"] = uint32(info.Mode().Perm())
		} else {
			item["size"] = 0
			item["mode"] = uint32(0)
		}
		entries = append(entries, item)
	}
	return map[string]any{
		"workspace_id":  l.cfg.WorkspaceID,
		"device_id":     l.cfg.DeviceID,
		"revision":      meta.LocalRevision,
		"operation":     "HELLO",
		"manifest_root": reconciler.ManifestRoot(manifest),
		"manifest":      entries,
		"timestamp":     time.Now().UTC().Format(time.RFC3339),
	}, nil
}

// BuildManifest scans the local directory and merges store metadata. Paths the
// store knows but the disk no longer has become Deleted tombstones; without
// those a reconnect would silently resurrect them.
//
// Three classes of paths are never tombstoned: paths whose read failed for a
// reason other than "not exist", paths under a directory whose walk failed for
// a reason other than "not exist", and paths with a persisted blocked tombstone
// from a failed inbound write. All retain their confirmed last-synced hash so
// reconciliation treats them as unchanged instead of deleting the cloud copy.
// An unreadable root returns the walk error rather than a tombstone manifest.
func (l *Loop) ignored(path string) bool {
	return l.cfg.Ignore != nil && l.cfg.Ignore(path)
}

func (l *Loop) BuildManifest() (reconciler.Manifest, error) {
	snapshot, err := l.cfg.Store.Snapshot()
	if err != nil {
		return reconciler.Manifest{}, err
	}
	blocked, err := l.cfg.Store.BlockedTombstones()
	if err != nil {
		return reconciler.Manifest{}, err
	}
	entries := make(map[string]reconciler.Entry)
	// unresolved paths must never be re-added as delete tombstones.
	unresolved := make(map[string]struct{})
	err = walkDirFn(l.cfg.LocalDir, func(path string, d os.DirEntry, walkErr error) error {
		rel, ok := l.relPath(path)
		if walkErr != nil {
			// An unreadable root says nothing about the files below it: every
			// known file would otherwise become a DELETE tombstone. Refuse to
			// build a manifest instead. A root that genuinely vanished is
			// still a real delete.
			if path == l.cfg.LocalDir {
				if !os.IsNotExist(walkErr) {
					return walkErr
				}
				return nil
			}
			if !ok || rel == "." {
				return nil
			}
			// A directory that cannot be read is unresolved as a whole: none
			// of the paths below it were inspected, so none may be tombstoned.
			if !os.IsNotExist(walkErr) {
				unresolved[rel] = struct{}{}
			}
			if d != nil && d.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}
		if !ok || rel == "." {
			return nil
		}
		if l.ignored(rel) {
			if d != nil && d.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}
		if d.Type()&os.ModeSymlink != 0 {
			if d.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}
		if d.IsDir() {
			return nil
		}
		if blocked[rel] {
			// A blocked path has an unresolved inbound failure. Do not read,
			// upload, or tombstone it; the store loop below keeps its confirmed
			// last-synced hash and never emits a cloud DELETE.
			unresolved[rel] = struct{}{}
			return nil
		}
		data, readErr := readFileFn(path)
		if readErr != nil {
			// A path that vanished is a genuine delete. Any other read error
			// (permissions, I/O) says nothing about deletion, so keep the
			// last-synced hash and let reconciliation treat it as unchanged.
			if !os.IsNotExist(readErr) {
				unresolved[rel] = struct{}{}
			}
			return nil
		}
		sum := sha256.Sum256(data)
		entry := reconciler.Entry{SHA256: hex.EncodeToString(sum[:])}
		if state, ok := snapshot.Files[rel]; ok {
			entry.LastSyncedSHA256 = state.LastSyncedSHA256
		}
		entries[rel] = entry
		return nil
	})
	if err != nil {
		return reconciler.Manifest{}, err
	}
	for p, state := range snapshot.Files {
		if _, ok := entries[p]; ok {
			continue
		}
		if l.ignored(p) {
			// Ignored paths (temp files, conflict copies, WAL files) must never
			// become Deleted tombstones: doing so would make RECONCILE delete
			// the cloud copy of an intentionally local-only file.
			continue
		}
		if blocked[p] {
			// A block outlives the file on disk (restore failed, or an inbound
			// delete removed it). The path must still never become a DELETE:
			// keep the confirmed hash, or omit the path when none exists yet.
			if state.LastSyncedSHA256 != "" {
				entries[p] = reconciler.Entry{
					SHA256:           state.LastSyncedSHA256,
					LastSyncedSHA256: state.LastSyncedSHA256,
				}
			}
			continue
		}
		if _, ok := unresolved[p]; ok {
			if state.LastSyncedSHA256 != "" {
				entries[p] = reconciler.Entry{
					SHA256:           state.LastSyncedSHA256,
					LastSyncedSHA256: state.LastSyncedSHA256,
				}
			}
			continue
		}
		if underUnresolvedDir(p, unresolved) {
			// The file was never inspected because a parent directory could not
			// be read. Keep the confirmed hash (or omit the path) instead of
			// claiming the cloud copy was deleted locally.
			if state.LastSyncedSHA256 != "" {
				entries[p] = reconciler.Entry{
					SHA256:           state.LastSyncedSHA256,
					LastSyncedSHA256: state.LastSyncedSHA256,
				}
			}
			continue
		}
		entries[p] = reconciler.Entry{Deleted: true, LastSyncedSHA256: state.LastSyncedSHA256}
	}
	return reconciler.Manifest{Entries: entries}, nil
}

// underUnresolvedDir reports whether path lives under a directory whose walk
// failed for a reason other than "not exist". The exact-path case is handled by
// the caller's unresolved lookup.
func underUnresolvedDir(path string, unresolved map[string]struct{}) bool {
	for dir := range unresolved {
		if strings.HasPrefix(path, dir+"/") {
			return true
		}
	}
	return false
}

// HandleMessage is the transport OnMessage callback. ctx is the callback's
// context; when nil (direct callers/tests) the loop's own Run context is used.
func (l *Loop) HandleMessage(ctx context.Context, msg map[string]any) {
	if ctx == nil {
		ctx = l.loopContext()
	}
	op, _ := msg["operation"].(string)
	switch op {
	case "SYNC_ACK":
		l.handleAck(ctx, msg)
	case "RECONCILE":
		l.handleReconcile(ctx, msg)
	case "UPSERT":
		l.handleInboundUpsert(ctx, msg)
	case "DELETE":
		l.handleInboundDelete(ctx, msg)
	case "ERROR":
		l.handleError(msg)
	default:
		l.cfg.Logger.Printf("syncloop: ignoring inbound operation %q", op)
	}
}

func (l *Loop) handleAck(ctx context.Context, msg map[string]any) {
	ackID, _ := msg["ack_msg_id"].(string)
	revision := asUint(msg["applied_revision"])
	needsFull, _ := msg["needs_full"].(bool)

	l.mu.Lock()
	entry := l.sent[ackID]
	if entry != nil {
		delete(l.sent, ackID)
	}
	l.mu.Unlock()
	if entry == nil {
		return
	}
	if needsFull && entry.storeBacked && entry.sha != "" {
		path, _ := entry.msg["path"].(string)
		if path != "" {
			l.sendPath(ctx, path, entry.eventID, entry.sha, true)
			return
		}
	}
	if !entry.storeBacked {
		return
	}
	if err := l.cfg.Store.MarkAck(entry.eventID, revision, entry.sha); err != nil &&
		!errors.Is(err, store.ErrUnknownEvent) {
		l.cfg.Logger.Printf("syncloop: mark ack %s: %v", entry.eventID, err)
	}
}

func (l *Loop) handleError(msg map[string]any) {
	code := stringField(msg, "code")
	message := stringField(msg, "message")
	retryable, _ := msg["retryable"].(bool)
	ackID := stringField(msg, "ack_msg_id")
	eventID := stringField(msg, "event_id")
	path := stringField(msg, "path")
	now := time.Now()

	l.mu.Lock()
	if ackID != "" {
		if entry := l.sent[ackID]; entry != nil {
			if eventID == "" {
				eventID = entry.eventID
			}
			if path == "" {
				path = stringField(entry.msg, "path")
			}
		}
	}
	if path == "" && eventID != "" {
		for _, entry := range l.sent {
			if entry.eventID == eventID {
				if value := stringField(entry.msg, "path"); value != "" {
					path = value
					break
				}
			}
		}
	}
	storeBacked := false
	if retryable {
		// Transient failures must keep the frames tracked so the ACK-timeout
		// loop retries them.  Chunk uploads have several msg_ids per event.
		for _, entry := range l.sent {
			if eventID != "" && entry.eventID != eventID {
				continue
			}
			if ackID != "" && eventID == "" && entry != l.sent[ackID] {
				continue
			}
			entry.deadline = now.Add(l.cfg.AckTimeout)
		}
		l.mu.Unlock()
		l.cfg.Logger.Printf("syncloop: retryable cloud error %s: %s", code, message)
		return
	}
	if eventID != "" {
		// A chunked upload has many msg_ids sharing one event_id. A permanent
		// rejection of any frame must clear every sibling, or the rest keep
		// resending forever.
		for id, entry := range l.sent {
			if entry.eventID != eventID {
				continue
			}
			if entry.storeBacked {
				storeBacked = true
			}
			delete(l.sent, id)
		}
	} else if ackID != "" {
		if entry := l.sent[ackID]; entry != nil {
			storeBacked = entry.storeBacked
			delete(l.sent, ackID)
		}
	}
	if storeBacked && path != "" {
		// A permanent rejection invalidates every upload queued for the same
		// path, not just the rejected event: older frames can be chunk siblings
		// or superseded versions that would only collide again.
		for id, entry := range l.sent {
			if stringField(entry.msg, "path") == path {
				delete(l.sent, id)
			}
		}
	}
	l.mu.Unlock()

	if code == "sync_conflict" {
		// Request the reconcile before dropping pending events: observers that
		// poll for an empty pending queue must not catch the wait between the
		// drop and the flag update.
		l.RequestReconcile()
	}
	if storeBacked {
		// Drop the pending chain without touching last_synced_sha256: nothing
		// was applied, and a reconcile must compare against the trusted base.
		l.dropPendingForPath(path, eventID)
	}
	l.cfg.Logger.Printf("syncloop: cloud error %s: %s", code, message)
}

// dropPendingForPath removes every pending event for path (plus eventID when
// the path is unknown) and its chunk assembly state. A permanent rejection
// requires rebuilding the path from one clean reconcile instead of retrying a
// stale chain.
func (l *Loop) dropPendingForPath(path, eventID string) {
	pending, err := l.cfg.Store.Pending()
	if err != nil {
		l.cfg.Logger.Printf("syncloop: list pending for dropped path %q: %v", path, err)
		if eventID != "" {
			if dropErr := l.cfg.Store.DropEvent(eventID); dropErr != nil &&
				!errors.Is(dropErr, store.ErrUnknownEvent) {
				l.cfg.Logger.Printf("syncloop: drop rejected event %s: %v", eventID, dropErr)
			}
		}
		return
	}
	drop := make(map[string]bool)
	if eventID != "" {
		drop[eventID] = true
	}
	if path != "" {
		for _, event := range pending {
			if event.Path == path {
				drop[event.EventID] = true
			}
		}
	}
	for id := range drop {
		if err := l.cfg.Store.DropEvent(id); err != nil &&
			!errors.Is(err, store.ErrUnknownEvent) {
			l.cfg.Logger.Printf("syncloop: drop rejected event %s: %v", id, err)
		}
		l.chunkMu.Lock()
		delete(l.chunks, id)
		l.chunkMu.Unlock()
	}
}

// RequestReconcile persists the full-reconcile flag and schedules a fresh HELLO
// after the watcher batch currently being drained. MaybeReconcile sends it.
func (l *Loop) RequestReconcile() {
	meta, err := l.cfg.Store.GetMeta()
	if err != nil {
		l.cfg.Logger.Printf("syncloop: read meta for reconcile: %v", err)
		return
	}
	if !meta.NeedsFullReconcile {
		meta.NeedsFullReconcile = true
		if err := l.cfg.Store.PutMeta(meta); err != nil {
			l.cfg.Logger.Printf("syncloop: persist needs_full_reconcile: %v", err)
		}
	}
	l.mu.Lock()
	l.reconcilePending = true
	l.mu.Unlock()
}

// MaybeReconcile sends HELLO when a reconcile was requested and the watcher
// batch has drained. It is a no-op otherwise.
func (l *Loop) MaybeReconcile() {
	l.mu.Lock()
	pending := l.reconcilePending
	l.mu.Unlock()
	if !pending {
		return
	}
	hello, err := l.Hello()
	if err != nil {
		l.cfg.Logger.Printf("syncloop: build reconcile HELLO: %v", err)
		return
	}
	msgID, err := newUUID()
	if err != nil {
		return
	}
	hello["msg_id"] = msgID
	hello["operation"] = "HELLO"
	if err := l.cfg.Transport.Send(l.loopContext(), hello); err != nil {
		l.cfg.Logger.Printf("syncloop: send reconcile HELLO: %v", err)
		return
	}
	l.mu.Lock()
	l.reconcilePending = false
	l.mu.Unlock()
}

func (l *Loop) resendExpired(ctx context.Context) {
	now := time.Now()
	var resend []*tracked
	l.mu.Lock()
	for key, expires := range l.exact {
		if !now.Before(expires) {
			delete(l.exact, key)
		}
	}
	for _, entry := range l.sent {
		if l.sending[entry.eventID] > 0 {
			// A burst for this event is still being assembled; endSend will
			// restart its deadline when all frames are queued.
			continue
		}
		if now.Before(entry.deadline) {
			continue
		}
		entry.deadline = now.Add(l.cfg.AckTimeout)
		entry.attempts++
		resend = append(resend, entry)
	}
	l.mu.Unlock()
	for _, entry := range resend {
		l.mu.Lock()
		busy := l.sending[entry.eventID] > 0
		l.mu.Unlock()
		if busy {
			continue
		}
		if err := l.cfg.Transport.Send(ctx, entry.msg); err != nil {
			l.cfg.Logger.Printf("syncloop: resend %s: %v", entry.eventID, err)
		}
	}
}

// --- outbound ---------------------------------------------------------------

func (l *Loop) sendPath(ctx context.Context, path, eventID, sha string, forceFull bool) {
	blocked, err := l.cfg.Store.BlockedTombstones()
	if err != nil {
		// Fail closed: without the blocked set a blocked path could be
		// clobbered by an UPSERT or DELETE before its block is resolved.
		l.cfg.Logger.Printf("syncloop: read blocked paths before send %s: %v", path, err)
		return
	}
	if blocked[path] {
		// A blocked path has no trustworthy local state. Sending either an
		// UPSERT or a DELETE would clobber the cloud copy before the block is
		// resolved by a successful inbound write.
		l.cfg.Logger.Printf("syncloop: skip outbound change for blocked path %s", path)
		return
	}
	l.beginSend(eventID)
	defer l.endSend(eventID)

	file, found, err := l.cfg.Store.GetFile(path)
	if err != nil {
		l.cfg.Logger.Printf("syncloop: read file state %s: %v", path, err)
		return
	}
	var base *string
	// The base is only ever the confirmed version the cloud acknowledged. A
	// pending predecessor may never have reached the cloud (or its ACK may
	// have been lost), so using it as base fabricates a version the server
	// does not have and turns a normal retry into a bogus conflict.
	if found && file.LastSyncedSHA256 != "" {
		value := file.LastSyncedSHA256
		base = &value
	}
	meta, _ := l.cfg.Store.GetMeta()

	if sha == "" {
		l.dropOlderPending(path, eventID)
		msg := l.envelope("DELETE", path, eventID, meta.LocalRevision)
		if base != nil {
			msg["base_sha256"] = *base
		}
		l.sendTracked(ctx, msg, eventID, "", true)
		return
	}

	data, err := os.ReadFile(filepath.Join(l.cfg.LocalDir, filepath.FromSlash(path)))
	if err != nil {
		l.cfg.Logger.Printf("syncloop: read %s: %v", path, err)
		return
	}
	if len(data) > maxFileBytes {
		l.cfg.Logger.Printf("syncloop: %s exceeds the 100 MiB limit (%d bytes)", path, len(data))
		return
	}
	digest := sha256Hex(data)
	if digest != sha {
		// The file changed after the watcher computed its hash; send the
		// current content under the current hash instead of a stale one.
		sha = digest
	}
	if !forceFull && len(data) <= maxFullBytes {
		l.dropOlderPending(path, eventID)
		msg := l.envelope("UPSERT", path, eventID, meta.LocalRevision)
		msg["sha256"] = digest
		if base != nil {
			msg["base_sha256"] = *base
		}
		msg["patch_or_content"] = map[string]any{
			"kind":     "full",
			"sha256":   digest,
			"data_b64": base64.StdEncoding.EncodeToString(data),
		}
		l.sendTracked(ctx, msg, eventID, digest, true)
		return
	}

	l.dropOlderPending(path, eventID)
	chunks := splitChunks(data)
	totalFrames := (len(chunks) + chunksPerFrame - 1) / chunksPerFrame
	frameIndex := 0
	for index := 0; index < len(chunks); index += chunksPerFrame {
		end := index + chunksPerFrame
		if end > len(chunks) {
			end = len(chunks)
		}
		batch := chunks[index:end]
		msg := l.envelope("UPSERT", path, eventID, meta.LocalRevision)
		msg["sha256"] = digest
		if base != nil {
			msg["base_sha256"] = *base
		}
		msg["patch_or_content"] = map[string]any{
			"kind":        "chunks",
			"chunk_size":  chunkSize,
			"full_sha256": digest,
			"total_size":  len(data),
			"chunks":      batch,
		}
		msg["chunk_index"] = frameIndex
		msg["chunk_count"] = totalFrames
		frameIndex++
		l.sendTracked(ctx, msg, eventID, digest, true)
	}
}

// beginSend/endSend bracket one sendPath burst. While a burst is in progress
// the ACK-timeout loop must not resend its frames: assembling and queueing a
// large chunked upload can take longer than AckTimeout, and resending frame
// one while frame N is still being encoded produces duplicates at the cloud.
// endSend restarts every frame's deadline once the whole event has been handed
// to the transport.
func (l *Loop) beginSend(eventID string) {
	l.mu.Lock()
	l.sending[eventID]++
	l.mu.Unlock()
}

func (l *Loop) endSend(eventID string) {
	deadline := time.Now().Add(l.cfg.AckTimeout)
	l.mu.Lock()
	if l.sending[eventID] > 0 {
		l.sending[eventID]--
		if l.sending[eventID] == 0 {
			delete(l.sending, eventID)
		}
	}
	for _, entry := range l.sent {
		if entry.eventID == eventID {
			entry.deadline = deadline
		}
	}
	l.mu.Unlock()
}

// dropOlderPending merges same-path local edits before sending: only the newest
// event for a path may remain queued. Older pending events are dropped together
// with any tracked frames or chunk state so a superseded version is never
// resent behind the newer one.
func (l *Loop) dropOlderPending(path, eventID string) {
	pending, err := l.cfg.Store.Pending()
	if err != nil {
		l.cfg.Logger.Printf("syncloop: list pending to merge %s: %v", path, err)
		return
	}
	current := -1
	for index, event := range pending {
		if event.EventID == eventID {
			current = index
			break
		}
	}
	if current <= 0 {
		return
	}
	for _, event := range pending[:current] {
		if event.Path != path {
			continue
		}
		if err := l.cfg.Store.DropEvent(event.EventID); err != nil {
			if !errors.Is(err, store.ErrUnknownEvent) {
				l.cfg.Logger.Printf("syncloop: drop superseded event %s: %v", event.EventID, err)
			}
			continue
		}
		l.mu.Lock()
		for id, entry := range l.sent {
			if entry.eventID == event.EventID {
				delete(l.sent, id)
			}
		}
		l.mu.Unlock()
		l.chunkMu.Lock()
		delete(l.chunks, event.EventID)
		l.chunkMu.Unlock()
	}
}

func splitChunks(data []byte) []any {
	out := make([]any, 0, (len(data)+chunkSize-1)/chunkSize)
	for offset := 0; offset < len(data); offset += chunkSize {
		end := offset + chunkSize
		if end > len(data) {
			end = len(data)
		}
		piece := data[offset:end]
		out = append(out, map[string]any{
			"offset":   offset,
			"sha256":   sha256Hex(piece),
			"data_b64": base64.StdEncoding.EncodeToString(piece),
		})
	}
	return out
}

func (l *Loop) envelope(op, path, eventID string, revision uint64) map[string]any {
	msgID, _ := newUUID()
	return map[string]any{
		"msg_id":       msgID,
		"event_id":     eventID,
		"workspace_id": l.cfg.WorkspaceID,
		"device_id":    l.cfg.DeviceID,
		"revision":     revision,
		"operation":    op,
		"path":         path,
		"timestamp":    time.Now().UTC().Format(time.RFC3339),
	}
}

func (l *Loop) sendTracked(ctx context.Context, msg map[string]any, eventID, sha string, storeBacked bool) {
	msgID, _ := msg["msg_id"].(string)
	if msgID == "" {
		return
	}
	l.mu.Lock()
	l.sent[msgID] = &tracked{
		msg:         cloneMap(msg),
		eventID:     eventID,
		sha:         sha,
		storeBacked: storeBacked,
		deadline:    time.Now().Add(l.cfg.AckTimeout),
	}
	l.mu.Unlock()
	if err := l.cfg.Transport.Send(ctx, msg); err != nil {
		l.cfg.Logger.Printf("syncloop: send %s: %v", eventID, err)
	}
}

// --- reconcile --------------------------------------------------------------

func (l *Loop) handleReconcile(ctx context.Context, msg map[string]any) {
	remote, err := parseManifest(msg["manifest"])
	if err != nil {
		l.cfg.Logger.Printf("syncloop: invalid RECONCILE manifest: %v", err)
		return
	}
	local, err := l.BuildManifest()
	if err != nil {
		l.cfg.Logger.Printf("syncloop: build local manifest: %v", err)
		return
	}
	plan := reconciler.Plan(local, remote)

	meta, _ := l.cfg.Store.GetMeta()
	if revision := asUint(msg["revision"]); revision > meta.LastServerRevision {
		meta.LastServerRevision = revision
	}
	// A successful RECONCILE is the only place the full-reconcile flag clears.
	meta.NeedsFullReconcile = false
	if err := l.cfg.Store.PutMeta(meta); err != nil {
		l.cfg.Logger.Printf("syncloop: update reconcile meta: %v", err)
	}
	l.mu.Lock()
	l.reconcilePending = false
	l.mu.Unlock()

	for _, path := range plan.ToUpload {
		entry := local.Entries[path]
		sha := entry.SHA256
		if entry.Deleted {
			sha = ""
		}
		eventID := l.ensureEvent(path, sha)
		if eventID == "" {
			continue
		}
		l.sendPath(ctx, path, eventID, sha, false)
	}
	for _, conflict := range plan.Conflicts {
		l.applyConflict(ctx, conflict)
	}
}

// applyConflict renames the local version and records the conflict. The cloud
// version at Path is written when the gateway pushes it (with conflict
// metadata); this function never overwrites either side.
func (l *Loop) applyConflict(ctx context.Context, c reconciler.Conflict) {
	conflictPath := ""
	localSHA := c.LocalSHA
	if localSHA != "" {
		renamed, err := reconciler.ApplyConflict(l.cfg.LocalDir, c)
		switch {
		case err == nil:
			conflictPath = renamed
			l.markSuppressed(c.Path, "")
			l.markSuppressed(renamed, localSHA)
		case errors.Is(err, reconciler.ErrLocalFileMissing):
			// Local delete vs remote change: nothing to rename.
		default:
			l.cfg.Logger.Printf("syncloop: conflict materialisation for %s: %v", c.Path, err)
		}
	}
	if conflictPath == "" {
		conflictPath = c.Path + ".local.conflict"
	}
	eventID := l.ensureConflictEvent(c)
	record := store.Conflict{
		EventID:           eventID,
		Path:              c.Path,
		LocalSHA256:       c.LocalSHA,
		RemoteSHA256:      c.RemoteSHA,
		BaseSHA256:        c.BaseSHA,
		LocalConflictPath: conflictPath,
	}
	if err := l.cfg.Store.PutConflict(record); err != nil {
		l.cfg.Logger.Printf("syncloop: record conflict %s: %v", c.Path, err)
	}
	msg := l.envelope("CONFLICT", c.Path, eventID, asUintFromMeta(l))
	if c.RemoteSHA != "" {
		msg["sha256"] = c.RemoteSHA
	}
	if c.BaseSHA != "" {
		msg["base_sha256"] = c.BaseSHA
	}
	msg["conflict"] = map[string]any{
		"path":                c.Path,
		"local_sha256":        c.LocalSHA,
		"remote_sha256":       c.RemoteSHA,
		"base_sha256":         c.BaseSHA,
		"local_conflict_path": conflictPath,
	}
	l.sendTracked(ctx, msg, eventID, "", false)
}

func (l *Loop) ensureConflictEvent(c reconciler.Conflict) string {
	// Reuse an existing conflict record's event id when possible so a repeated
	// RECONCILE does not multiply records.
	snapshot, err := l.cfg.Store.Snapshot()
	if err == nil {
		for _, record := range snapshot.Conflicts {
			if record.Path == c.Path && record.RemoteSHA256 == c.RemoteSHA {
				return record.EventID
			}
		}
	}
	id, _ := newUUID()
	return id
}

func (l *Loop) ensureEvent(path, sha string) string {
	pending, err := l.cfg.Store.Pending()
	if err == nil {
		for i := len(pending) - 1; i >= 0; i-- {
			event := pending[i]
			if event.Path == path && event.SHA256 == sha {
				return event.EventID
			}
		}
	}
	id, err := newUUID()
	if err != nil {
		return ""
	}
	op := "WRITE"
	if sha == "" {
		op = "REMOVE"
	}
	if err := l.cfg.Store.Append(store.Event{
		EventID: id,
		Path:    path,
		Op:      op,
		SHA256:  sha,
	}); err != nil {
		l.cfg.Logger.Printf("syncloop: append reconcile event %s: %v", path, err)
		return ""
	}
	return id
}

// --- inbound ----------------------------------------------------------------

func (l *Loop) trustedBase(path string) (string, bool) {
	state, found, err := l.cfg.Store.GetFile(path)
	if err != nil || !found || state.LastSyncedSHA256 == "" {
		return "", false
	}
	return state.LastSyncedSHA256, true
}

func (l *Loop) handleInboundUpsert(ctx context.Context, msg map[string]any) {
	path, err := validateRelPath(stringField(msg, "path"))
	if err != nil {
		l.cfg.Logger.Printf("syncloop: reject inbound path: %v", err)
		return
	}
	if l.ignored(path) {
		// The path is local-only by rule (temp files, conflict copies, build
		// output). A cloud frame for it must be acknowledged and ignored, not
		// written or recorded, or it can overwrite/delete local ignored files.
		l.sendAck(ctx, stringField(msg, "msg_id"), msg)
		return
	}
	sha := strings.ToLower(stringField(msg, "sha256"))
	if !isHex64(sha) {
		l.cfg.Logger.Printf("syncloop: reject inbound upsert %s: invalid sha256", path)
		return
	}
	content, ok := msg["patch_or_content"].(map[string]any)
	if !ok {
		l.cfg.Logger.Printf("syncloop: reject inbound upsert %s: missing content", path)
		return
	}

	var data []byte
	var pendingACKs []string
	var chunkBase *string
	kind := stringField(content, "kind")
	switch kind {
	case "full":
		data, err = decodeFull(content, sha)
	case "chunks":
		var done bool
		data, pendingACKs, chunkBase, done, err = l.accumulateChunks(msg, content, path)
		if err == nil && !done {
			return
		}
	default:
		l.cfg.Logger.Printf("syncloop: unsupported inbound content kind %q for %s", kind, path)
		return
	}
	if err != nil {
		l.cfg.Logger.Printf("syncloop: decode inbound %s: %v", path, err)
		return
	}
	if int64(len(data)) > maxFileBytes {
		l.cfg.Logger.Printf("syncloop: inbound %s exceeds 100 MiB", path)
		return
	}

	current, _ := l.currentHash(path)
	base, hasBase := msg["base_sha256"].(string)
	hasBase = hasBase && base != ""
	if !hasBase && chunkBase != nil {
		base = *chunkBase
		hasBase = base != ""
	}
	if !hasBase {
		base, hasBase = l.trustedBase(path)
	}
	conflictInfo, hasConflict := parseConflict(msg["conflict"])
	if hasConflict && conflictInfo.Path != path {
		l.cfg.Logger.Printf("syncloop: conflict path %q does not match envelope %q", conflictInfo.Path, path)
		return
	}
	if !hasConflict {
		switch {
		case hasBase && base != current && sha != current:
			conflictInfo = conflictRecord(path, current, sha, base)
			hasConflict = true
		case !hasBase && current != "" && current != sha:
			// No trustworthy base and an existing local file: create-only would
			// lose local content, so preserve it as a conflict.
			conflictInfo = conflictRecord(path, current, sha, "")
			hasConflict = true
		}
	}
	effective := conflictInfo
	conflictPath := ""
	materialised := false
	if hasConflict {
		effective, conflictPath, materialised, err = l.preserveInboundConflict(
			path, current, sha, conflictInfo,
		)
		if err != nil {
			l.cfg.Logger.Printf("syncloop: inbound conflict %s: %v", path, err)
			return
		}
	}

	if err := l.writeAtomic(path, data); err != nil {
		l.cfg.Logger.Printf("syncloop: write inbound %s: %v", path, err)
		// preserveInboundConflict renamed the local file to its conflict name.
		// The cloud write failed, so the local version must be restored instead
		// of leaving the path missing, and the path is blocked until a later
		// inbound write succeeds. No ACK is sent, so the cloud will retry.
		if conflictPath != "" {
			if restoreErr := l.restoreConflictBackup(conflictPath, path); restoreErr != nil {
				l.cfg.Logger.Printf("syncloop: restore local version %s -> %s: %v", conflictPath, path, restoreErr)
			} else {
				l.markSuppressed(path, current)
			}
		}
		if blockErr := l.cfg.Store.PutBlocked(path); blockErr != nil {
			l.cfg.Logger.Printf("syncloop: persist blocked path %s: %v", path, blockErr)
		}
		return
	}
	if err := l.cfg.Store.ClearBlocked(path); err != nil {
		l.cfg.Logger.Printf("syncloop: clear blocked path %s: %v", path, err)
	}
	l.markSuppressed(path, sha)
	l.recordInbound(msg, path, sha)
	if materialised {
		l.persistConflict(msg, path, sha, effective, conflictPath)
		l.sendConflict(ctx, effective, msg, conflictPath)
	}
	if len(pendingACKs) > 0 {
		for _, ackMsgID := range pendingACKs {
			l.sendAck(ctx, ackMsgID, msg)
		}
	} else {
		l.sendAck(ctx, stringField(msg, "msg_id"), msg)
	}
}

func (l *Loop) handleInboundDelete(ctx context.Context, msg map[string]any) {
	path, err := validateRelPath(stringField(msg, "path"))
	if err != nil {
		l.cfg.Logger.Printf("syncloop: reject inbound delete path: %v", err)
		return
	}
	if l.ignored(path) {
		l.sendAck(ctx, stringField(msg, "msg_id"), msg)
		return
	}
	current, exists := l.currentHash(path)
	base, hasBase := msg["base_sha256"].(string)
	hasBase = hasBase && base != ""
	if !hasBase {
		base, hasBase = l.trustedBase(path)
	}
	conflictInfo, hasConflict := parseConflict(msg["conflict"])
	if hasConflict && conflictInfo.Path != path {
		l.cfg.Logger.Printf("syncloop: conflict path %q does not match envelope %q", conflictInfo.Path, path)
		return
	}
	if !hasConflict {
		switch {
		case hasBase && exists && base != current:
			conflictInfo = conflictRecord(path, current, "", base)
			hasConflict = true
		case !hasBase && exists:
			// Absent base means absent-only DELETE. A local file exists, so the
			// delete cannot be trusted; preserve it.
			conflictInfo = conflictRecord(path, current, "", "")
			hasConflict = true
		}
	}
	effective := conflictInfo
	conflictPath := ""
	materialised := false
	if hasConflict {
		effective, conflictPath, materialised, err = l.preserveInboundConflict(
			path, current, "", conflictInfo,
		)
		if err != nil {
			l.cfg.Logger.Printf("syncloop: delete conflict %s: %v", path, err)
			return
		}
	}
	if exists {
		target := filepath.Join(l.cfg.LocalDir, filepath.FromSlash(path))
		if err := removeFileFn(target); err != nil && !os.IsNotExist(err) {
			l.cfg.Logger.Printf("syncloop: remove inbound %s: %v", path, err)
			// preserveInboundConflict may have renamed the local file away.
			// A failed remove must not strand it under the conflict name.
			if conflictPath != "" {
				if restoreErr := l.restoreConflictBackup(conflictPath, path); restoreErr != nil {
					l.cfg.Logger.Printf("syncloop: restore local version %s -> %s: %v", conflictPath, path, restoreErr)
				} else {
					l.markSuppressed(path, current)
				}
			}
			if blockErr := l.cfg.Store.PutBlocked(path); blockErr != nil {
				l.cfg.Logger.Printf("syncloop: persist blocked path %s: %v", path, blockErr)
			}
			return
		}
	}
	if err := l.cfg.Store.ClearBlocked(path); err != nil {
		l.cfg.Logger.Printf("syncloop: clear blocked path %s: %v", path, err)
	}
	l.markSuppressed(path, "")
	l.recordInbound(msg, path, "")
	if materialised {
		l.persistConflict(msg, path, "", effective, conflictPath)
		l.sendConflict(ctx, effective, msg, conflictPath)
	}
	l.sendAck(ctx, stringField(msg, "msg_id"), msg)
}

// preserveInboundConflict materialises whatever local version currently exists
// before the cloud version is written. A local edit after HELLO has a different
// hash than the conflict metadata; it still gets a fresh .local.conflict rather
// than being overwritten.
func (l *Loop) preserveInboundConflict(
	path, current, incomingSHA string,
	declared reconciler.Conflict,
) (reconciler.Conflict, string, bool, error) {
	if current == "" || (incomingSHA != "" && current == incomingSHA) {
		return declared, "", false, nil
	}
	effective := declared
	if declared.LocalSHA != current {
		effective = reconciler.Conflict{
			Path:      path,
			LocalSHA:  current,
			RemoteSHA: incomingSHA,
			BaseSHA:   declared.BaseSHA,
		}
	}
	renamed, err := reconciler.ApplyConflict(l.cfg.LocalDir, effective)
	if err != nil {
		if errors.Is(err, reconciler.ErrLocalFileMissing) {
			return effective, "", false, nil
		}
		return effective, "", false, err
	}
	l.markSuppressed(path, "")
	l.markSuppressed(renamed, current)
	return effective, renamed, true, nil
}

// restoreConflictBackup moves a renamed local conflict copy back to its
// original path after the cloud write failed. Nothing else may occupy the
// original path at that point: writeAtomic either failed before its rename or
// left the target untouched.
func (l *Loop) restoreConflictBackup(conflictPath, path string) error {
	from, err := secureJoin(l.cfg.LocalDir, conflictPath)
	if err != nil {
		return err
	}
	to, err := secureJoin(l.cfg.LocalDir, path)
	if err != nil {
		return err
	}
	if _, err := os.Lstat(to); err == nil {
		return fmt.Errorf("syncloop: original path %s exists; refusing to overwrite", path)
	} else if !os.IsNotExist(err) {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(to), 0o755); err != nil {
		return err
	}
	return os.Rename(from, to)
}

// persistConflict records a materialised inbound conflict. It is written only
// after the cloud version was applied successfully, so a failed write does not
// leave a conflict record pointing at a backup that was restored.
func (l *Loop) persistConflict(
	msg map[string]any, path, incomingSHA string,
	effective reconciler.Conflict,
	conflictPath string,
) {
	eventID := stringField(msg, "event_id")
	if eventID == "" {
		eventID, _ = newUUID()
	}
	record := store.Conflict{
		EventID:           eventID,
		Path:              path,
		LocalSHA256:       effective.LocalSHA,
		RemoteSHA256:      incomingSHA,
		BaseSHA256:        effective.BaseSHA,
		LocalConflictPath: conflictPath,
	}
	if err := l.cfg.Store.PutConflict(record); err != nil {
		l.cfg.Logger.Printf("syncloop: record inbound conflict %s: %v", path, err)
	}
}

func (l *Loop) sendConflict(ctx context.Context, c reconciler.Conflict, inbound map[string]any, conflictPath string) {
	eventID := stringField(inbound, "event_id")
	if eventID == "" {
		eventID, _ = newUUID()
	}
	if conflictPath == "" {
		conflictPath = c.Path + ".local.conflict"
	}
	msg := l.envelope("CONFLICT", c.Path, eventID, asUint(inbound["revision"]))
	if c.RemoteSHA != "" {
		msg["sha256"] = c.RemoteSHA
	}
	if c.BaseSHA != "" {
		msg["base_sha256"] = c.BaseSHA
	}
	msg["conflict"] = map[string]any{
		"path":                c.Path,
		"local_sha256":        c.LocalSHA,
		"remote_sha256":       c.RemoteSHA,
		"base_sha256":         c.BaseSHA,
		"local_conflict_path": conflictPath,
	}
	l.sendTracked(ctx, msg, eventID, "", false)
}

func (l *Loop) recordInbound(msg map[string]any, path, sha string) {
	eventID := stringField(msg, "event_id")
	if eventID == "" {
		return
	}
	op := "WRITE"
	if sha == "" {
		op = "REMOVE"
	}
	if err := l.cfg.Store.Append(store.Event{
		EventID: eventID,
		Path:    path,
		Op:      op,
		SHA256:  sha,
	}); err != nil && !errors.Is(err, store.ErrEmptyEventID) {
		l.cfg.Logger.Printf("syncloop: record inbound event %s: %v", eventID, err)
	}
	if err := l.cfg.Store.MarkAck(eventID, asUint(msg["revision"]), sha); err != nil &&
		!errors.Is(err, store.ErrUnknownEvent) {
		l.cfg.Logger.Printf("syncloop: ack inbound event %s: %v", eventID, err)
	}
}

func (l *Loop) sendAck(ctx context.Context, ackMsgID string, inbound map[string]any) {
	if ackMsgID == "" {
		return
	}
	msgID, err := newUUID()
	if err != nil {
		return
	}
	revision := asUint(inbound["revision"])
	msg := map[string]any{
		"msg_id":           msgID,
		"workspace_id":     l.cfg.WorkspaceID,
		"device_id":        l.cfg.DeviceID,
		"revision":         revision,
		"operation":        "SYNC_ACK",
		"ack_msg_id":       ackMsgID,
		"applied_revision": revision,
		"timestamp":        time.Now().UTC().Format(time.RFC3339),
	}
	if err := l.cfg.Transport.Send(ctx, msg); err != nil {
		l.cfg.Logger.Printf("syncloop: send ack %s: %v", ackMsgID, err)
	}
}

const (
	chunkBufferTTL  = 5 * time.Minute
	maxChunkBuffers = 8
)

func (l *Loop) accumulateChunks(
	msg map[string]any, content map[string]any, path string,
) ([]byte, []string, *string, bool, error) {
	fullSHA := strings.ToLower(stringField(content, "full_sha256"))
	if !isHex64(fullSHA) {
		return nil, nil, nil, false, errors.New("chunks require full_sha256")
	}
	if envelopeSHA := strings.ToLower(stringField(msg, "sha256")); envelopeSHA != fullSHA {
		return nil, nil, nil, false, errors.New("chunk full_sha256 does not match envelope sha256")
	}
	totalSize, ok := asInt64(content["total_size"])
	if !ok || totalSize < 0 {
		return nil, nil, nil, false, errors.New("chunk frames require total_size")
	}
	if totalSize > maxFileBytes {
		return nil, nil, nil, false, errors.New("file exceeds 100 MiB")
	}
	if chunkSizeValue, ok := asInt64(content["chunk_size"]); !ok || chunkSizeValue != chunkSize {
		return nil, nil, nil, false, errors.New("chunks require chunk_size 262144")
	}

	eventID := stringField(msg, "event_id")
	now := time.Now()
	l.chunkMu.Lock()
	defer l.chunkMu.Unlock()
	l.pruneChunkBuffersLocked(now)
	buffer := l.chunks[eventID]
	if buffer == nil {
		if len(l.chunks) >= maxChunkBuffers {
			l.evictOldestChunkBufferLocked()
		}
		buffer = &chunkBuffer{
			path:      path,
			fullSHA:   fullSHA,
			totalSize: totalSize,
			chunks:    make(map[int64][]byte),
			revision:  asUint(msg["revision"]),
			updated:   now,
		}
		l.chunks[eventID] = buffer
	} else if buffer.path != path || buffer.fullSHA != fullSHA || buffer.totalSize != totalSize {
		delete(l.chunks, eventID)
		return nil, nil, nil, false, errors.New("chunk frames disagree on path, sha256 or total_size")
	} else {
		buffer.updated = now
	}
	if base, ok := msg["base_sha256"].(string); ok && base != "" {
		if buffer.base != nil && *buffer.base != base {
			delete(l.chunks, eventID)
			return nil, nil, nil, false, errors.New("chunk frames disagree on base_sha256")
		}
		if buffer.base == nil {
			value := base
			buffer.base = &value
		}
	}

	rawChunks, ok := content["chunks"].([]any)
	if !ok || len(rawChunks) == 0 {
		return nil, nil, nil, false, errors.New("chunk frames require chunks")
	}
	for _, raw := range rawChunks {
		chunk, ok := raw.(map[string]any)
		if !ok {
			return nil, nil, nil, false, errors.New("chunk must be an object")
		}
		offset, ok := asInt64(chunk["offset"])
		if !ok || offset < 0 {
			return nil, nil, nil, false, errors.New("chunk offset must be non-negative")
		}
		encoded, _ := chunk["data_b64"].(string)
		piece, err := base64.StdEncoding.DecodeString(encoded)
		if err != nil {
			return nil, nil, nil, false, fmt.Errorf("chunk data_b64: %w", err)
		}
		if len(piece) > chunkSize {
			return nil, nil, nil, false, errors.New("chunk exceeds 262144 bytes")
		}
		declared := strings.ToLower(stringField(chunk, "sha256"))
		if declared != sha256Hex(piece) {
			return nil, nil, nil, false, errors.New("chunk sha256 mismatch")
		}
		if offset+int64(len(piece)) > totalSize {
			delete(l.chunks, eventID)
			return nil, nil, nil, false, errors.New("chunk extends past total_size")
		}
		if existing, ok := buffer.chunks[offset]; ok && !bytes.Equal(existing, piece) {
			delete(l.chunks, eventID)
			return nil, nil, nil, false, errors.New("chunk offset reused with different bytes")
		}
		buffer.chunks[offset] = piece
	}
	buffer.msgIDs = append(buffer.msgIDs, stringField(msg, "msg_id"))

	assembled := make([]byte, 0, totalSize)
	for offset := int64(0); offset < totalSize; {
		piece, ok := buffer.chunks[offset]
		if !ok {
			return nil, nil, nil, false, nil
		}
		assembled = append(assembled, piece...)
		offset += int64(len(piece))
	}
	if int64(len(assembled)) != totalSize {
		return nil, nil, nil, false, nil
	}
	if sha256Hex(assembled) != fullSHA {
		delete(l.chunks, eventID)
		return nil, nil, nil, false, errors.New("assembled full_sha256 mismatch")
	}
	delete(l.chunks, eventID)
	return assembled, append([]string(nil), buffer.msgIDs...), buffer.base, true, nil
}

func (l *Loop) pruneChunkBuffersLocked(now time.Time) {
	for eventID, buffer := range l.chunks {
		if now.Sub(buffer.updated) > chunkBufferTTL {
			delete(l.chunks, eventID)
		}
	}
}

func (l *Loop) evictOldestChunkBufferLocked() {
	var oldestID string
	var oldest time.Time
	for eventID, buffer := range l.chunks {
		if oldestID == "" || buffer.updated.Before(oldest) {
			oldestID = eventID
			oldest = buffer.updated
		}
	}
	if oldestID != "" {
		delete(l.chunks, oldestID)
	}
}

// --- filesystem -------------------------------------------------------------

func (l *Loop) currentHash(rel string) (string, bool) {
	path := filepath.Join(l.cfg.LocalDir, filepath.FromSlash(rel))
	info, err := os.Lstat(path)
	if err != nil || info.Mode()&os.ModeSymlink != 0 || !info.Mode().IsRegular() {
		return "", false
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return "", false
	}
	return sha256Hex(data), true
}

func (l *Loop) writeAtomic(rel string, data []byte) error {
	target, err := secureJoin(l.cfg.LocalDir, rel)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
		return err
	}
	mode := os.FileMode(0o644)
	if info, err := os.Stat(target); err == nil {
		mode = info.Mode().Perm()
	}
	tmp, err := os.CreateTemp(filepath.Dir(target), ".harness-sync-*")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	cleanup := func() {
		_ = tmp.Close()
		_ = os.Remove(tmpName)
	}
	if _, err := tmp.Write(data); err != nil {
		cleanup()
		return err
	}
	if err := tmp.Sync(); err != nil {
		cleanup()
		return err
	}
	if err := tmp.Close(); err != nil {
		_ = os.Remove(tmpName)
		return err
	}
	if err := os.Chmod(tmpName, mode); err != nil {
		_ = os.Remove(tmpName)
		return err
	}
	if err := atomicRename(tmpName, target); err != nil {
		_ = os.Remove(tmpName)
		return err
	}
	return nil
}

func secureJoin(root, rel string) (string, error) {
	if _, err := validateRelPath(rel); err != nil {
		return "", err
	}
	rootAbs, err := filepath.Abs(root)
	if err != nil {
		return "", err
	}
	target := filepath.Join(rootAbs, filepath.FromSlash(rel))
	inside, err := filepath.Rel(rootAbs, target)
	if err != nil || inside == ".." || strings.HasPrefix(inside, ".."+string(filepath.Separator)) || filepath.IsAbs(inside) {
		return "", fmt.Errorf("syncloop: path escapes local dir: %q", rel)
	}
	current := rootAbs
	for _, part := range strings.Split(rel, "/") {
		current = filepath.Join(current, part)
		info, err := os.Lstat(current)
		if err != nil {
			if os.IsNotExist(err) {
				break
			}
			return "", err
		}
		if info.Mode()&os.ModeSymlink != 0 {
			return "", fmt.Errorf("syncloop: symlink component in %q", rel)
		}
	}
	return target, nil
}

func validateRelPath(rel string) (string, error) {
	if rel == "" || strings.ContainsRune(rel, 0) || strings.ContainsRune(rel, '\\') {
		return "", fmt.Errorf("syncloop: invalid path %q", rel)
	}
	if strings.HasPrefix(rel, "/") || filepath.IsAbs(rel) || filepath.VolumeName(rel) != "" {
		return "", fmt.Errorf("syncloop: absolute path %q", rel)
	}
	if filepath.ToSlash(filepath.Clean(rel)) != rel {
		return "", fmt.Errorf("syncloop: non-clean path %q", rel)
	}
	for _, part := range strings.Split(rel, "/") {
		if part == "" || part == "." || part == ".." {
			return "", fmt.Errorf("syncloop: invalid segment in %q", rel)
		}
		if part == ".git" || part == ".harness_git" {
			return "", fmt.Errorf("syncloop: reserved path %q", rel)
		}
	}
	return rel, nil
}

// --- suppression ------------------------------------------------------------

func (l *Loop) markSuppressed(path, sha string) {
	expires := time.Now().Add(l.cfg.SuppressWindow)
	l.mu.Lock()
	l.exact[path+"\x00"+sha] = expires
	l.mu.Unlock()
}

func (l *Loop) isSuppressed(path, sha string) bool {
	now := time.Now()
	key := path + "\x00" + sha
	l.mu.Lock()
	defer l.mu.Unlock()
	if expires, ok := l.exact[key]; ok {
		if now.Before(expires) {
			return true
		}
		delete(l.exact, key)
	}
	return false
}

// --- helpers ----------------------------------------------------------------

func (l *Loop) relPath(name string) (string, bool) {
	rel, err := filepath.Rel(l.cfg.LocalDir, name)
	if err != nil {
		return "", false
	}
	rel = filepath.ToSlash(rel)
	if rel == ".." || strings.HasPrefix(rel, "../") {
		return "", false
	}
	return rel, true
}

func parseManifest(raw any) (reconciler.Manifest, error) {
	items, ok := raw.([]any)
	if !ok {
		return reconciler.Manifest{}, errors.New("manifest must be an array")
	}
	entries := make(map[string]reconciler.Entry, len(items))
	for _, item := range items {
		entry, ok := item.(map[string]any)
		if !ok {
			return reconciler.Manifest{}, errors.New("manifest entry must be an object")
		}
		path, err := validateRelPath(stringField(entry, "path"))
		if err != nil {
			return reconciler.Manifest{}, err
		}
		sha := strings.ToLower(stringField(entry, "sha256"))
		if sha != "" && !isHex64(sha) {
			return reconciler.Manifest{}, fmt.Errorf("manifest sha256 for %s is invalid", path)
		}
		deleted, _ := entry["deleted"].(bool)
		entries[path] = reconciler.Entry{
			SHA256:           sha,
			LastSyncedSHA256: strings.ToLower(stringField(entry, "last_synced_sha256")),
			Deleted:          deleted || sha == "",
		}
	}
	return reconciler.Manifest{Entries: entries}, nil
}

func decodeFull(content map[string]any, expected string) ([]byte, error) {
	encoded, ok := content["data_b64"].(string)
	if !ok {
		return nil, errors.New("full content requires data_b64")
	}
	data, err := base64.StdEncoding.DecodeString(encoded)
	if err != nil {
		return nil, fmt.Errorf("data_b64: %w", err)
	}
	if int64(len(data)) > maxFileBytes {
		return nil, errors.New("file exceeds 100 MiB")
	}
	if actual := sha256Hex(data); actual != expected {
		return nil, fmt.Errorf("sha256 mismatch: expected %s, got %s", expected, actual)
	}
	return data, nil
}

func parseConflict(raw any) (reconciler.Conflict, bool) {
	value, ok := raw.(map[string]any)
	if !ok {
		return reconciler.Conflict{}, false
	}
	path, err := validateRelPath(stringField(value, "path"))
	if err != nil {
		return reconciler.Conflict{}, false
	}
	return reconciler.Conflict{
		Path:      path,
		LocalSHA:  strings.ToLower(stringField(value, "local_sha256")),
		RemoteSHA: strings.ToLower(stringField(value, "remote_sha256")),
		BaseSHA:   strings.ToLower(stringField(value, "base_sha256")),
	}, true
}

func conflictRecord(path, localSHA, remoteSHA, baseSHA string) reconciler.Conflict {
	return reconciler.Conflict{Path: path, LocalSHA: localSHA, RemoteSHA: remoteSHA, BaseSHA: baseSHA}
}

func asUintFromMeta(l *Loop) uint64 {
	meta, err := l.cfg.Store.GetMeta()
	if err != nil {
		return 0
	}
	return meta.LocalRevision
}

func isDeleteOp(op string) bool {
	return strings.Contains(op, "REMOVE") || strings.Contains(op, "RENAME")
}

func stringField(m map[string]any, key string) string {
	value, _ := m[key].(string)
	return value
}

func asUint(value any) uint64 {
	switch typed := value.(type) {
	case uint64:
		return typed
	case int:
		if typed < 0 {
			return 0
		}
		return uint64(typed)
	case int64:
		if typed < 0 {
			return 0
		}
		return uint64(typed)
	case float64:
		if typed < 0 {
			return 0
		}
		return uint64(typed)
	case json.Number:
		parsed, _ := typed.Int64()
		if parsed < 0 {
			return 0
		}
		return uint64(parsed)
	default:
		return 0
	}
}

func asInt64(value any) (int64, bool) {
	switch typed := value.(type) {
	case int:
		return int64(typed), true
	case int64:
		return typed, true
	case float64:
		return int64(typed), true
	case json.Number:
		parsed, err := typed.Int64()
		return parsed, err == nil
	default:
		return 0, false
	}
}

func isHex64(value string) bool {
	if len(value) != 64 {
		return false
	}
	for _, c := range value {
		if (c < '0' || c > '9') && (c < 'a' || c > 'f') {
			return false
		}
	}
	return true
}

func sha256Hex(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

func cloneMap(src map[string]any) map[string]any {
	raw, err := json.Marshal(src)
	if err != nil {
		return src
	}
	var out map[string]any
	if err := json.Unmarshal(raw, &out); err != nil {
		return src
	}
	return out
}

func newUUID() (string, error) {
	var b [16]byte
	if _, err := io.ReadFull(cryptorand.Reader, b[:]); err != nil {
		return "", err
	}
	b[6] = (b[6] & 0x0f) | 0x40
	b[8] = (b[8] & 0x3f) | 0x80
	return fmt.Sprintf("%x-%x-%x-%x-%x", b[0:4], b[4:6], b[6:8], b[8:10], b[10:16]), nil
}
