package syncloop

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/edgepilot/omniharness/edge-daemon/store"
	"github.com/edgepilot/omniharness/edge-daemon/watcher"
)

// repairTransport records outbound frames so the tests can assert that no
// DELETE is emitted and that an ACK is withheld.
type repairTransport struct {
	mu   sync.Mutex
	msgs []map[string]any
}

func (r *repairTransport) Send(_ context.Context, msg map[string]any) error {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.msgs = append(r.msgs, msg)
	return nil
}

func (r *repairTransport) find(op, path string) []map[string]any {
	r.mu.Lock()
	defer r.mu.Unlock()
	var out []map[string]any
	for _, msg := range r.msgs {
		if msg["operation"] != op {
			continue
		}
		if path != "" && msg["path"] != path {
			continue
		}
		out = append(out, msg)
	}
	return out
}

func repairDigest(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

type repairHarness struct {
	t      *testing.T
	loop   *Loop
	st     *store.Store
	local  string
	dbPath string
	tr     *repairTransport
}

func newRepairHarness(t *testing.T) *repairHarness {
	t.Helper()
	root := t.TempDir()
	local := filepath.Join(root, "local")
	if err := os.MkdirAll(local, 0o755); err != nil {
		t.Fatal(err)
	}
	h := &repairHarness{
		t:      t,
		local:  local,
		dbPath: filepath.Join(root, "sync.db"),
		tr:     &repairTransport{},
	}
	h.open()
	return h
}

func (h *repairHarness) open() {
	h.t.Helper()
	st, err := store.Open(h.dbPath)
	if err != nil {
		h.t.Fatal(err)
	}
	loop, err := New(Config{
		WorkspaceID: "ws1",
		LocalDir:    h.local,
		Store:       st,
		Transport:   h.tr,
		Ignore:      func(string) bool { return false },
		AckTimeout:  100 * time.Millisecond,
	})
	if err != nil {
		_ = st.Close()
		h.t.Fatal(err)
	}
	h.st = st
	h.loop = loop
}

func (h *repairHarness) close() {
	if h.st != nil {
		_ = h.st.Close()
		h.st = nil
	}
}

func (h *repairHarness) write(rel string, data []byte) {
	h.t.Helper()
	target := filepath.Join(h.local, filepath.FromSlash(rel))
	if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
		h.t.Fatal(err)
	}
	if err := os.WriteFile(target, data, 0o644); err != nil {
		h.t.Fatal(err)
	}
}

func (h *repairHarness) read(rel string) []byte {
	h.t.Helper()
	data, err := os.ReadFile(filepath.Join(h.local, filepath.FromSlash(rel)))
	if err != nil {
		h.t.Fatal(err)
	}
	return data
}

func (h *repairHarness) seedSynced(path string, data []byte) {
	h.t.Helper()
	eventID := "seed-" + path
	if err := h.st.Append(store.Event{EventID: eventID, Path: path, Op: "WRITE", SHA256: repairDigest(data)}); err != nil {
		h.t.Fatal(err)
	}
	if err := h.st.MarkAck(eventID, 1, repairDigest(data)); err != nil {
		h.t.Fatal(err)
	}
}

func repairUpsert(eventID, path string, data []byte, base string) map[string]any {
	msg := map[string]any{
		"msg_id":       "msg-" + eventID,
		"event_id":     eventID,
		"workspace_id": "ws1",
		"device_id":    "cloud-gateway",
		"revision":     float64(2),
		"operation":    "UPSERT",
		"path":         path,
		"sha256":       repairDigest(data),
		"patch_or_content": map[string]any{
			"kind":     "full",
			"sha256":   repairDigest(data),
			"data_b64": base64.StdEncoding.EncodeToString(data),
		},
	}
	if base != "" {
		msg["base_sha256"] = base
	}
	return msg
}

func reconcileWithRemote(t *testing.T, loop *Loop, path, sha string) {
	t.Helper()
	loop.HandleMessage(context.Background(), map[string]any{
		"msg_id":       "reconcile-msg",
		"workspace_id": "ws1",
		"device_id":    "cloud-gateway",
		"revision":     float64(3),
		"operation":    "RECONCILE",
		"manifest": []any{
			map[string]any{"path": path, "sha256": sha, "deleted": false},
		},
	})
}

func assertNoDelete(t *testing.T, tr *repairTransport) {
	t.Helper()
	if deletes := tr.find("DELETE", ""); len(deletes) != 0 {
		t.Fatalf("emitted %d DELETE frames after an unresolved local failure: %#v", len(deletes), deletes)
	}
}

func TestReadErrorDoesNotDelete(t *testing.T) {
	h := newRepairHarness(t)
	defer h.close()

	lastSynced := []byte("last synced\n")
	h.seedSynced("unreadable.py", lastSynced)
	h.write("unreadable.py", []byte("newer local\n"))

	originalRead := readFileFn
	readFileFn = func(path string) ([]byte, error) {
		if filepath.Base(path) == "unreadable.py" {
			return nil, errors.New("injected read failure")
		}
		return os.ReadFile(path)
	}
	defer func() { readFileFn = originalRead }()

	manifest, err := h.loop.BuildManifest()
	if err != nil {
		t.Fatal(err)
	}
	entry, ok := manifest.Entries["unreadable.py"]
	if !ok {
		t.Fatal("unreadable path disappeared from the manifest")
	}
	if entry.Deleted {
		t.Fatalf("read error produced a delete tombstone: %#v", entry)
	}
	if entry.SHA256 != repairDigest(lastSynced) || entry.LastSyncedSHA256 != repairDigest(lastSynced) {
		t.Fatalf("read error did not retain the last-synced hash: %#v", entry)
	}

	reconcileWithRemote(t, h.loop, "unreadable.py", repairDigest(lastSynced))
	assertNoDelete(t, h.tr)
	if upserts := h.tr.find("UPSERT", "unreadable.py"); len(upserts) != 0 {
		t.Fatalf("unreadable path was re-uploaded: %#v", upserts)
	}
}

// causeInboundWriteFailure drives a real inbound conflict rename followed by an
// injected atomic-rename failure, returning the trust data used by the caller.
func causeInboundWriteFailure(t *testing.T, h *repairHarness) (base, localData []byte) {
	t.Helper()
	base = []byte("base\n")
	localData = []byte("local\n")
	h.seedSynced("a.py", base)
	h.write("a.py", localData)

	originalRename := atomicRename
	atomicRename = func(oldpath, newpath string) error {
		if newpath == filepath.Join(h.local, "a.py") {
			return errors.New("injected rename failure")
		}
		return os.Rename(oldpath, newpath)
	}
	t.Cleanup(func() { atomicRename = originalRename })

	cloud := []byte("cloud\n")
	h.loop.HandleMessage(context.Background(), repairUpsert("inbound-1", "a.py", cloud, repairDigest(base)))
	return base, localData
}

func TestInboundWriteFailureDoesNotDelete(t *testing.T) {
	h := newRepairHarness(t)
	defer h.close()

	base, localData := causeInboundWriteFailure(t, h)

	// The conflict rename must be rolled back: the original path may not be
	// left missing just because the cloud write failed.
	if got := h.read("a.py"); !bytes.Equal(got, localData) {
		t.Fatalf("local file was not restored after a failed inbound write: %q", got)
	}
	if _, err := os.Stat(filepath.Join(h.local, "a.py.local.conflict")); !os.IsNotExist(err) {
		t.Fatalf("conflict backup was left behind instead of restored: %v", err)
	}
	blocked, err := h.st.BlockedTombstones()
	if err != nil {
		t.Fatal(err)
	}
	if !blocked["a.py"] {
		t.Fatalf("failed inbound write did not persist a blocked tombstone: %#v", blocked)
	}
	if acks := h.tr.find("SYNC_ACK", ""); len(acks) != 0 {
		t.Fatalf("failed inbound write was ACKed: %#v", acks)
	}

	manifest, err := h.loop.BuildManifest()
	if err != nil {
		t.Fatal(err)
	}
	entry, ok := manifest.Entries["a.py"]
	if !ok || entry.Deleted {
		t.Fatalf("blocked path became a delete tombstone: %#v ok=%v", entry, ok)
	}
	if entry.SHA256 != repairDigest(base) {
		t.Fatalf("blocked path did not retain the last-synced hash: %#v", entry)
	}

	reconcileWithRemote(t, h.loop, "a.py", repairDigest(base))
	assertNoDelete(t, h.tr)
}

func TestBlockedTombstoneSurvivesRestart(t *testing.T) {
	h := newRepairHarness(t)

	base, localData := causeInboundWriteFailure(t, h)
	if got := h.read("a.py"); !bytes.Equal(got, localData) {
		t.Fatalf("local file was not restored before restart: %q", got)
	}

	// Rebuild the store and loop from the same database file, as a daemon
	// restart would.
	h.close()
	h.open()
	defer h.close()

	blocked, err := h.st.BlockedTombstones()
	if err != nil {
		t.Fatal(err)
	}
	if !blocked["a.py"] {
		t.Fatalf("blocked tombstone did not survive restart: %#v", blocked)
	}
	manifest, err := h.loop.BuildManifest()
	if err != nil {
		t.Fatal(err)
	}
	entry, ok := manifest.Entries["a.py"]
	if !ok || entry.Deleted {
		t.Fatalf("restarted blocked path became a delete tombstone: %#v ok=%v", entry, ok)
	}
	if entry.SHA256 != repairDigest(base) {
		t.Fatalf("restarted blocked path lost its last-synced hash: %#v", entry)
	}

	reconcileWithRemote(t, h.loop, "a.py", repairDigest(base))
	assertNoDelete(t, h.tr)
}

func repairDelete(eventID, path, base string) map[string]any {
	msg := map[string]any{
		"msg_id":       "msg-" + eventID,
		"event_id":     eventID,
		"workspace_id": "ws1",
		"device_id":    "cloud-gateway",
		"revision":     float64(4),
		"operation":    "DELETE",
		"path":         path,
	}
	if base != "" {
		msg["base_sha256"] = base
	}
	return msg
}

func TestBlockedMissingPathDoesNotDelete(t *testing.T) {
	h := newRepairHarness(t)
	defer h.close()

	lastSynced := []byte("gone\n")
	h.seedSynced("gone.py", lastSynced)
	// The file does not exist on disk (restore failed or a delete removed it)
	// but the persisted block must still suppress the cloud DELETE.
	if err := h.st.PutBlocked("gone.py"); err != nil {
		t.Fatal(err)
	}

	manifest, err := h.loop.BuildManifest()
	if err != nil {
		t.Fatal(err)
	}
	entry, ok := manifest.Entries["gone.py"]
	if !ok {
		t.Fatal("blocked missing path was omitted instead of retaining its hash")
	}
	if entry.Deleted {
		t.Fatalf("blocked missing path became a delete tombstone: %#v", entry)
	}
	if entry.SHA256 != repairDigest(lastSynced) || entry.LastSyncedSHA256 != repairDigest(lastSynced) {
		t.Fatalf("blocked missing path did not retain the last-synced hash: %#v", entry)
	}

	reconcileWithRemote(t, h.loop, "gone.py", repairDigest(lastSynced))
	assertNoDelete(t, h.tr)
}

func TestBlockedPathSkipsOutboundDelete(t *testing.T) {
	h := newRepairHarness(t)
	defer h.close()

	data := []byte("blocked\n")
	h.seedSynced("a.py", data)
	if err := h.st.PutBlocked("a.py"); err != nil {
		t.Fatal(err)
	}

	// A local removal for a blocked path must not reach the cloud as a DELETE.
	h.loop.HandleEvent(watcher.Event{Path: "a.py", Op: "REMOVE"})

	assertNoDelete(t, h.tr)
	if upserts := h.tr.find("UPSERT", "a.py"); len(upserts) != 0 {
		t.Fatalf("blocked path emitted an UPSERT: %#v", upserts)
	}
}

func TestInboundDeleteFailureRestoresBackup(t *testing.T) {
	h := newRepairHarness(t)
	defer h.close()

	base := []byte("base\n")
	localData := []byte("local\n")
	h.seedSynced("a.py", base)
	h.write("a.py", localData)

	originalRemove := removeFileFn
	removeFileFn = func(path string) error {
		if path == filepath.Join(h.local, "a.py") {
			return errors.New("injected remove failure")
		}
		return os.Remove(path)
	}
	defer func() { removeFileFn = originalRemove }()

	h.loop.HandleMessage(context.Background(), repairDelete("inbound-delete-1", "a.py", repairDigest(base)))

	if got := h.read("a.py"); !bytes.Equal(got, localData) {
		t.Fatalf("local file was not restored after a failed inbound delete: %q", got)
	}
	if _, err := os.Stat(filepath.Join(h.local, "a.py.local.conflict")); !os.IsNotExist(err) {
		t.Fatalf("conflict backup was left behind instead of restored: %v", err)
	}
	blocked, err := h.st.BlockedTombstones()
	if err != nil {
		t.Fatal(err)
	}
	if !blocked["a.py"] {
		t.Fatalf("failed inbound delete did not persist a blocked tombstone: %#v", blocked)
	}
	if acks := h.tr.find("SYNC_ACK", ""); len(acks) != 0 {
		t.Fatalf("failed inbound delete was ACKed: %#v", acks)
	}

	manifest, err := h.loop.BuildManifest()
	if err != nil {
		t.Fatal(err)
	}
	entry, ok := manifest.Entries["a.py"]
	if !ok || entry.Deleted {
		t.Fatalf("blocked path became a delete tombstone after failed inbound delete: %#v ok=%v", entry, ok)
	}
	if entry.SHA256 != repairDigest(base) {
		t.Fatalf("blocked path lost its last-synced hash after failed inbound delete: %#v", entry)
	}
}

// injectWalkError makes the walk fail for directories matching match. The
// permission bits cannot be used portably (and do not stop root), so the seam
// reproduces exactly what WalkDir reports for an unreadable directory.
func injectWalkError(t *testing.T, match func(path string, d fs.DirEntry) bool) {
	t.Helper()
	original := walkDirFn
	walkDirFn = func(root string, fn fs.WalkDirFunc) error {
		return filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
			if err == nil && d != nil && match(path, d) {
				return fn(path, d, errors.New("injected walk failure"))
			}
			return fn(path, d, err)
		})
	}
	t.Cleanup(func() { walkDirFn = original })
}

func TestUnreadableSubdirDoesNotDelete(t *testing.T) {
	h := newRepairHarness(t)
	defer h.close()

	lastSynced := []byte("hidden\n")
	h.seedSynced("locked/secret.py", lastSynced)
	h.write("locked/secret.py", []byte("still there\n"))

	injectWalkError(t, func(path string, d fs.DirEntry) bool {
		return d.IsDir() && filepath.Base(path) == "locked"
	})

	manifest, err := h.loop.BuildManifest()
	if err != nil {
		t.Fatal(err)
	}
	entry, ok := manifest.Entries["locked/secret.py"]
	if !ok {
		t.Fatal("file under an unreadable directory was omitted instead of retaining its hash")
	}
	if entry.Deleted {
		t.Fatalf("unreadable directory produced a delete tombstone: %#v", entry)
	}
	if entry.SHA256 != repairDigest(lastSynced) || entry.LastSyncedSHA256 != repairDigest(lastSynced) {
		t.Fatalf("file under an unreadable directory lost its last-synced hash: %#v", entry)
	}

	reconcileWithRemote(t, h.loop, "locked/secret.py", repairDigest(lastSynced))
	assertNoDelete(t, h.tr)
}

func TestUnreadableRootReturnsError(t *testing.T) {
	h := newRepairHarness(t)
	defer h.close()

	data := []byte("x\n")
	h.seedSynced("a.py", data)
	h.write("a.py", data)

	original := walkDirFn
	walkDirFn = func(root string, fn fs.WalkDirFunc) error {
		return fn(root, nil, errors.New("injected root failure"))
	}
	t.Cleanup(func() { walkDirFn = original })

	if _, err := h.loop.BuildManifest(); err == nil {
		t.Fatal("unreadable root did not return the walk error")
	}
	if deletes := h.tr.find("DELETE", ""); len(deletes) != 0 {
		t.Fatalf("unreadable root emitted a DELETE: %#v", deletes)
	}
}

func TestSuccessfulInboundDeleteClearsBlocked(t *testing.T) {
	h := newRepairHarness(t)
	defer h.close()

	local := []byte("local\n")
	h.seedSynced("a.py", local)
	h.write("a.py", local)
	if err := h.st.PutBlocked("a.py"); err != nil {
		t.Fatal(err)
	}

	h.loop.HandleMessage(context.Background(), repairDelete("inbound-delete-clear", "a.py", repairDigest(local)))

	if _, err := os.Stat(filepath.Join(h.local, "a.py")); !os.IsNotExist(err) {
		t.Fatalf("successful inbound delete did not remove the local file: %v", err)
	}
	blocked, err := h.st.BlockedTombstones()
	if err != nil {
		t.Fatal(err)
	}
	if blocked["a.py"] {
		t.Fatalf("successful inbound delete left the path blocked: %#v", blocked)
	}
	if acks := h.tr.find("SYNC_ACK", ""); len(acks) != 1 {
		t.Fatalf("successful inbound delete ACK count = %d, want 1: %#v", len(acks), acks)
	}

	recreated := []byte("recreated\n")
	h.write("a.py", recreated)
	h.loop.HandleEvent(watcher.Event{Path: "a.py", Op: "WRITE", SHA256: repairDigest(recreated)})
	if upserts := h.tr.find("UPSERT", "a.py"); len(upserts) == 0 {
		t.Fatal("recreated path did not UPSERT after the block was cleared")
	}
}

// blockedReadErrorStore fails only the blocked-tombstone read; every other
// operation reaches the real bbolt store.
type blockedReadErrorStore struct {
	*store.Store
}

func (s blockedReadErrorStore) BlockedTombstones() (map[string]bool, error) {
	return nil, errors.New("injected blocked read failure")
}

func TestSendPathFailsClosedOnBlockedReadError(t *testing.T) {
	h := newRepairHarness(t)
	defer h.close()

	data := []byte("local\n")
	h.write("a.py", data)
	h.loop.cfg.Store = blockedReadErrorStore{Store: h.st}

	h.loop.HandleEvent(watcher.Event{Path: "a.py", Op: "WRITE", SHA256: repairDigest(data)})

	if msgs := h.tr.find("UPSERT", "a.py"); len(msgs) != 0 {
		t.Fatalf("blocked-read failure emitted an UPSERT: %#v", msgs)
	}
	if msgs := h.tr.find("DELETE", ""); len(msgs) != 0 {
		t.Fatalf("blocked-read failure emitted a DELETE: %#v", msgs)
	}
}
