package syncloop_test

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/edgepilot/omniharness/edge-daemon/store"
	"github.com/edgepilot/omniharness/edge-daemon/syncloop"
	"github.com/edgepilot/omniharness/edge-daemon/transport"
	"github.com/edgepilot/omniharness/edge-daemon/watcher"
	"github.com/gorilla/websocket"
)

const (
	workspaceID = "ws1"
	testTimeout = 5 * time.Second
)

type fakeTransport struct {
	mu   sync.Mutex
	msgs []map[string]any
}

func (f *fakeTransport) Send(_ context.Context, msg map[string]any) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.msgs = append(f.msgs, msg)
	return nil
}

func (f *fakeTransport) messages() []map[string]any {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := make([]map[string]any, len(f.msgs))
	copy(out, f.msgs)
	return out
}

func (f *fakeTransport) find(op, path string) []map[string]any {
	var out []map[string]any
	for _, msg := range f.messages() {
		if msg["operation"] == op && (path == "" || msg["path"] == path) {
			out = append(out, msg)
		}
	}
	return out
}

func eventually(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(testTimeout)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s", what)
}

func newTestLoop(t *testing.T, suppress time.Duration) (*syncloop.Loop, *store.Store, string, *fakeTransport) {
	t.Helper()
	root := t.TempDir()
	local := filepath.Join(root, "local")
	if err := os.MkdirAll(local, 0o755); err != nil {
		t.Fatal(err)
	}
	st, err := store.Open(filepath.Join(root, "sync.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	watcherInstance, err := watcher.New(local, 100*time.Millisecond, nil, func(watcher.Event) {})
	if err != nil {
		t.Fatal(err)
	}
	ft := &fakeTransport{}
	loop, err := syncloop.New(syncloop.Config{
		WorkspaceID:    workspaceID,
		LocalDir:       local,
		Store:          st,
		Transport:      ft,
		Ignore:         watcherInstance.Ignored,
		AckTimeout:     50 * time.Millisecond,
		SuppressWindow: suppress,
	})
	if err != nil {
		t.Fatal(err)
	}
	return loop, st, local, ft
}

func writeFile(t *testing.T, root, rel string, data []byte) {
	t.Helper()
	target := filepath.Join(root, filepath.FromSlash(rel))
	if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(target, data, 0o644); err != nil {
		t.Fatal(err)
	}
}

func readFile(t *testing.T, root, rel string) []byte {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(root, filepath.FromSlash(rel)))
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func digest(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

func b64(data []byte) string {
	return base64.StdEncoding.EncodeToString(data)
}

func upsertMessage(eventID, path string, data []byte, base string) map[string]any {
	return map[string]any{
		"msg_id":       "00000000-0000-4000-8000-000000000001",
		"event_id":     eventID,
		"workspace_id": workspaceID,
		"device_id":    "cloud-gateway",
		"revision":     float64(3),
		"operation":    "UPSERT",
		"path":         path,
		"sha256":       digest(data),
		"base_sha256":  base,
		"patch_or_content": map[string]any{
			"kind":     "full",
			"sha256":   digest(data),
			"data_b64": b64(data),
		},
	}
}

func TestManifestIncludesStoreTombstones(t *testing.T) {
	loop, st, local, _ := newTestLoop(t, 100*time.Millisecond)
	live := []byte("live\n")
	writeFile(t, local, "live.py", live)
	if err := st.Append(store.Event{EventID: "00000000-0000-4000-8000-0000000000a1", Path: "live.py", Op: "WRITE", SHA256: digest(live)}); err != nil {
		t.Fatal(err)
	}
	if err := st.MarkAck("00000000-0000-4000-8000-0000000000a1", 1, digest(live)); err != nil {
		t.Fatal(err)
	}
	gone := []byte("gone\n")
	if err := st.Append(store.Event{EventID: "00000000-0000-4000-8000-0000000000a2", Path: "gone.py", Op: "WRITE", SHA256: digest(gone)}); err != nil {
		t.Fatal(err)
	}
	if err := st.MarkAck("00000000-0000-4000-8000-0000000000a2", 2, digest(gone)); err != nil {
		t.Fatal(err)
	}

	manifest, err := loop.BuildManifest()
	if err != nil {
		t.Fatal(err)
	}
	if entry, ok := manifest.Entries["live.py"]; !ok || entry.Deleted || entry.SHA256 != digest(live) {
		t.Fatalf("live entry = %#v", entry)
	}
	tombstone, ok := manifest.Entries["gone.py"]
	if !ok {
		t.Fatal("missing delete tombstone for gone.py")
	}
	if !tombstone.Deleted || tombstone.LastSyncedSHA256 != digest(gone) {
		t.Fatalf("tombstone = %#v", tombstone)
	}

	hello, err := loop.Hello()
	if err != nil {
		t.Fatal(err)
	}
	if hello["revision"] != uint64(2) {
		t.Fatalf("hello revision = %#v, want 2", hello["revision"])
	}
	items := hello["manifest"].([]any)
	found := false
	for _, raw := range items {
		item := raw.(map[string]any)
		if item["path"] == "gone.py" {
			found = true
			if item["deleted"] != true {
				t.Fatalf("hello tombstone = %#v", item)
			}
		}
	}
	if !found {
		t.Fatal("HELLO manifest omitted the tombstone")
	}
}

func TestInboundIgnoredPathIsAckedWithoutApplying(t *testing.T) {
	loop, st, local, ft := newTestLoop(t, 2*time.Second)
	path := "x.local.conflict"
	sentinel := []byte("local sentinel\n")
	writeFile(t, local, path, sentinel)
	msg := upsertMessage("00000000-0000-4000-8000-000000000901", path, []byte("cloud bytes\n"), "")

	loop.HandleMessage(context.Background(), msg)

	if got := readFile(t, local, path); !bytes.Equal(got, sentinel) {
		t.Fatalf("ignored path was overwritten: %q", got)
	}
	if _, found, err := st.GetFile(path); err != nil || found {
		t.Fatalf("ignored path entered the store: found=%v err=%v", found, err)
	}
	pending, err := st.Pending()
	if err != nil {
		t.Fatal(err)
	}
	if len(pending) != 0 {
		t.Fatalf("ignored path created pending events: %#v", pending)
	}
	acks := ft.find("SYNC_ACK", "")
	if len(acks) != 1 || acks[0]["ack_msg_id"] != msg["msg_id"] {
		t.Fatalf("ignored upsert was not ACKed: %#v", acks)
	}

	del := map[string]any{
		"msg_id":       "00000000-0000-4000-8000-000000000902",
		"event_id":     "00000000-0000-4000-8000-000000000903",
		"workspace_id": workspaceID,
		"device_id":    "cloud-gateway",
		"revision":     float64(1),
		"operation":    "DELETE",
		"path":         path,
	}
	loop.HandleMessage(context.Background(), del)
	if got := readFile(t, local, path); !bytes.Equal(got, sentinel) {
		t.Fatalf("ignored delete removed the local file: %q", got)
	}
	if _, found, err := st.GetFile(path); err != nil || found {
		t.Fatalf("ignored delete changed the store: found=%v err=%v", found, err)
	}
	pending, err = st.Pending()
	if err != nil {
		t.Fatal(err)
	}
	if len(pending) != 0 {
		t.Fatalf("ignored delete created pending events: %#v", pending)
	}
	acks = ft.find("SYNC_ACK", "")
	if len(acks) != 2 || acks[1]["ack_msg_id"] != del["msg_id"] {
		t.Fatalf("ignored delete was not ACKed: %#v", acks)
	}
}

func TestManifestSkipsIgnoredTombstones(t *testing.T) {
	loop, st, _, _ := newTestLoop(t, 100*time.Millisecond)
	for index, path := range []string{"x.local.conflict", "x.local.conflict.1"} {
		eventID := fmt.Sprintf("00000000-0000-4000-8000-%012d", 601+index)
		hash := digest([]byte(path))
		if err := st.Append(store.Event{EventID: eventID, Path: path, Op: "WRITE", SHA256: hash}); err != nil {
			t.Fatal(err)
		}
		if err := st.MarkAck(eventID, uint64(index+1), hash); err != nil {
			t.Fatal(err)
		}
	}

	manifest, err := loop.BuildManifest()
	if err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{"x.local.conflict", "x.local.conflict.1"} {
		if entry, ok := manifest.Entries[path]; ok {
			t.Fatalf("ignored path %q became a manifest entry: %#v", path, entry)
		}
	}
}

func TestInboundUpsertSuppressesWatcherEcho(t *testing.T) {
	loop, st, local, ft := newTestLoop(t, 2*time.Second)
	data := []byte("cloud\n")
	eventID := "00000000-0000-4000-8000-0000000000b1"

	loop.HandleMessage(context.Background(), upsertMessage(eventID, "a.py", data, ""))

	if got := readFile(t, local, "a.py"); !bytes.Equal(got, data) {
		t.Fatalf("file = %q, want %q", got, data)
	}
	if rev, _ := st.GetMeta(); rev.LocalRevision != 3 {
		t.Fatalf("local revision = %d, want 3", rev.LocalRevision)
	}

	loop.HandleEvent(watcher.Event{Path: "a.py", Op: "WRITE", SHA256: digest(data)})

	pending, err := st.Pending()
	if err != nil {
		t.Fatal(err)
	}
	if len(pending) != 0 {
		t.Fatalf("echo produced pending events: %#v", pending)
	}
	if upserts := ft.find("UPSERT", "a.py"); len(upserts) != 0 {
		t.Fatalf("echo uploaded %d UPSERT frames", len(upserts))
	}

	// A different hash is a real local edit inside the same 2s window and
	// must not be swallowed by a path-wide suppress key.
	different := []byte("local\n")
	writeFile(t, local, "a.py", different)
	loop.HandleEvent(watcher.Event{Path: "a.py", Op: "WRITE", SHA256: digest(different)})
	pending, err = st.Pending()
	if err != nil {
		t.Fatal(err)
	}
	if len(pending) != 1 {
		t.Fatalf("different-hash edit produced %d pending events", len(pending))
	}
	upserts := ft.find("UPSERT", "a.py")
	if len(upserts) != 1 || upserts[0]["sha256"] != digest(different) {
		t.Fatalf("different-hash edit was not uploaded: %#v", upserts)
	}
}

func TestInboundUpsertIsAtomicAndValidated(t *testing.T) {
	loop, _, local, _ := newTestLoop(t, 100*time.Millisecond)
	original := []byte("original\n")
	writeFile(t, local, "a.py", original)

	bad := upsertMessage("00000000-0000-4000-8000-0000000000c1", "a.py", []byte("new\n"), "")
	bad["sha256"] = strings.Repeat("f", 64)
	loop.HandleMessage(context.Background(), bad)
	if got := readFile(t, local, "a.py"); !bytes.Equal(got, original) {
		t.Fatalf("bad upsert modified the file: %q", got)
	}

	escape := upsertMessage("00000000-0000-4000-8000-0000000000c2", ".git/config", []byte("evil\n"), "")
	loop.HandleMessage(context.Background(), escape)
	if _, err := os.Stat(filepath.Join(local, ".git", "config")); !os.IsNotExist(err) {
		t.Fatalf("reserved path was written: %v", err)
	}

	good := upsertMessage("00000000-0000-4000-8000-0000000000c3", "a.py", []byte("new\n"), "")
	loop.HandleMessage(context.Background(), good)
	if got := readFile(t, local, "a.py"); string(got) != "new\n" {
		t.Fatalf("valid upsert = %q", got)
	}
	entries, err := os.ReadDir(local)
	if err != nil {
		t.Fatal(err)
	}
	for _, entry := range entries {
		if strings.HasPrefix(entry.Name(), ".harness-sync-") {
			t.Fatalf("temporary file left behind: %s", entry.Name())
		}
	}
}

func TestInboundDeleteRemovesFileAndRecordsTombstone(t *testing.T) {
	loop, st, local, _ := newTestLoop(t, 100*time.Millisecond)
	data := []byte("delete me\n")
	writeFile(t, local, "a.py", data)
	msg := map[string]any{
		"msg_id":       "00000000-0000-4000-8000-0000000000d1",
		"event_id":     "00000000-0000-4000-8000-0000000000d2",
		"workspace_id": workspaceID,
		"device_id":    "cloud-gateway",
		"revision":     float64(9),
		"operation":    "DELETE",
		"path":         "a.py",
		"base_sha256":  digest(data),
	}

	loop.HandleMessage(context.Background(), msg)

	if _, err := os.Stat(filepath.Join(local, "a.py")); !os.IsNotExist(err) {
		t.Fatalf("file still exists: %v", err)
	}
	manifest, err := loop.BuildManifest()
	if err != nil {
		t.Fatal(err)
	}
	if !manifest.Entries["a.py"].Deleted {
		t.Fatalf("manifest after delete = %#v", manifest.Entries["a.py"])
	}
	meta, _ := st.GetMeta()
	if meta.LocalRevision != 9 {
		t.Fatalf("revision = %d, want 9", meta.LocalRevision)
	}
}

func TestReconcileUploadsLocalChangeWithBase(t *testing.T) {
	loop, st, local, ft := newTestLoop(t, 100*time.Millisecond)
	base := []byte("base\n")
	if err := st.Append(store.Event{EventID: "00000000-0000-4000-8000-0000000000e1", Path: "a.py", Op: "WRITE", SHA256: digest(base)}); err != nil {
		t.Fatal(err)
	}
	if err := st.MarkAck("00000000-0000-4000-8000-0000000000e1", 1, digest(base)); err != nil {
		t.Fatal(err)
	}
	localData := []byte("local\n")
	writeFile(t, local, "a.py", localData)

	loop.HandleMessage(context.Background(), map[string]any{
		"msg_id":        "00000000-0000-4000-8000-0000000000e2",
		"workspace_id":  workspaceID,
		"device_id":     "cloud-gateway",
		"revision":      float64(4),
		"operation":     "RECONCILE",
		"manifest_root": "unused",
		"manifest": []any{
			map[string]any{"path": "a.py", "sha256": digest(base), "deleted": false},
		},
	})

	upserts := ft.find("UPSERT", "a.py")
	if len(upserts) != 1 {
		t.Fatalf("UPSERT frames = %d, want 1", len(upserts))
	}
	msg := upserts[0]
	if msg["sha256"] != digest(localData) {
		t.Fatalf("sha = %v", msg["sha256"])
	}
	if msg["base_sha256"] != digest(base) {
		t.Fatalf("base = %v, want %s", msg["base_sha256"], digest(base))
	}
	pending, _ := st.Pending()
	if len(pending) != 1 || pending[0].Path != "a.py" {
		t.Fatalf("pending = %#v", pending)
	}
}

func TestReconcileConflictRenamesLocalAndPushesCloudVersion(t *testing.T) {
	loop, st, local, ft := newTestLoop(t, 100*time.Millisecond)
	base := []byte("base\n")
	if err := st.Append(store.Event{EventID: "00000000-0000-4000-8000-0000000000f1", Path: "a.py", Op: "WRITE", SHA256: digest(base)}); err != nil {
		t.Fatal(err)
	}
	if err := st.MarkAck("00000000-0000-4000-8000-0000000000f1", 1, digest(base)); err != nil {
		t.Fatal(err)
	}
	localData := []byte("LOCAL\n")
	cloudData := []byte("CLOUD\n")
	writeFile(t, local, "a.py", localData)

	loop.HandleMessage(context.Background(), map[string]any{
		"msg_id":        "00000000-0000-4000-8000-0000000000f2",
		"workspace_id":  workspaceID,
		"device_id":     "cloud-gateway",
		"revision":      float64(5),
		"operation":     "RECONCILE",
		"manifest_root": "unused",
		"manifest": []any{
			map[string]any{"path": "a.py", "sha256": digest(cloudData), "deleted": false},
		},
	})

	conflicts := ft.find("CONFLICT", "a.py")
	if len(conflicts) != 1 {
		t.Fatalf("CONFLICT frames = %d, want 1", len(conflicts))
	}
	if got := readFile(t, local, "a.py.local.conflict"); !bytes.Equal(got, localData) {
		t.Fatalf("conflict file = %q", got)
	}
	if _, err := os.Stat(filepath.Join(local, "a.py")); err == nil {
		t.Fatal("path should be free for the cloud version")
	}
	records, err := st.Conflicts()
	if err != nil {
		t.Fatal(err)
	}
	if len(records) != 1 || records[0].LocalConflictPath != "a.py.local.conflict" {
		t.Fatalf("conflicts = %#v", records)
	}

	// The gateway now pushes the cloud bytes with conflict metadata.
	push := upsertMessage("00000000-0000-4000-8000-0000000000f3", "a.py", cloudData, digest(localData))
	push["conflict"] = map[string]any{
		"path":                "a.py",
		"local_sha256":        digest(localData),
		"remote_sha256":       digest(cloudData),
		"base_sha256":         digest(base),
		"local_conflict_path": "a.py.local.conflict",
	}
	loop.HandleMessage(context.Background(), push)

	if got := readFile(t, local, "a.py"); !bytes.Equal(got, cloudData) {
		t.Fatalf("cloud version = %q", got)
	}
	if got := readFile(t, local, "a.py.local.conflict"); !bytes.Equal(got, localData) {
		t.Fatalf("local version changed: %q", got)
	}
	if len(ft.find("CONFLICT", "a.py")) < 1 {
		t.Fatal("inbound conflict did not emit CONFLICT")
	}
}

func TestInboundMultiFrameChunksOverEightMiB(t *testing.T) {
	loop, st, local, ft := newTestLoop(t, 100*time.Millisecond)
	// 9 MiB forces multiple chunk frames and cannot fit one 8 MiB frame.
	data := bytes.Repeat([]byte("0123456789abcdef"), (9*1024*1024)/16)
	eventID := "00000000-0000-4000-8000-000000000101"
	frames := chunkFrames(eventID, "big.bin", data, 18, "")

	for index, frame := range frames {
		loop.HandleMessage(context.Background(), frame)
		_, err := os.Stat(filepath.Join(local, "big.bin"))
		if index < len(frames)-1 && !os.IsNotExist(err) {
			t.Fatalf("file written before the final chunk frame (frame %d)", index)
		}
	}

	if got := readFile(t, local, "big.bin"); !bytes.Equal(got, data) {
		t.Fatalf("assembled file differs (%d vs %d bytes)", len(got), len(data))
	}
	if rev, _ := st.GetMeta(); rev.LocalRevision != 7 {
		t.Fatalf("revision = %d, want 7", rev.LocalRevision)
	}
	acks := ft.find("SYNC_ACK", "")
	if len(acks) != len(frames) {
		t.Fatalf("ACK frames = %d, want %d", len(acks), len(frames))
	}
}

func chunkFrames(eventID, path string, data []byte, perFrame int, base string) []map[string]any {
	chunkSize := 262144
	var all []map[string]any
	pieces := make([]any, 0, (len(data)+chunkSize-1)/chunkSize)
	for offset := 0; offset < len(data); offset += chunkSize {
		end := offset + chunkSize
		if end > len(data) {
			end = len(data)
		}
		piece := data[offset:end]
		pieces = append(pieces, map[string]any{
			"offset":   offset,
			"sha256":   digest(piece),
			"data_b64": b64(piece),
		})
	}
	totalFrames := (len(pieces) + perFrame - 1) / perFrame
	for start := 0; start < len(pieces); start += perFrame {
		end := start + perFrame
		if end > len(pieces) {
			end = len(pieces)
		}
		frame := map[string]any{
			"msg_id":       fmt.Sprintf("00000000-0000-4000-8000-%012d", len(all)+1),
			"event_id":     eventID,
			"workspace_id": workspaceID,
			"device_id":    "cloud-gateway",
			"revision":     float64(7),
			"operation":    "UPSERT",
			"path":         path,
			"sha256":       digest(data),
			"patch_or_content": map[string]any{
				"kind":        "chunks",
				"chunk_size":  chunkSize,
				"full_sha256": digest(data),
				"total_size":  len(data),
				"chunks":      pieces[start:end],
			},
			"chunk_index": len(all),
			"chunk_count": totalFrames,
		}
		if base != "" {
			frame["base_sha256"] = base
		}
		all = append(all, frame)
	}
	return all
}

func TestChunkedUploadCarriesBaseOnEveryFrame(t *testing.T) {
	loop, st, local, ft := newTestLoop(t, 100*time.Millisecond)
	base := []byte("base\n")
	if err := st.Append(store.Event{EventID: "00000000-0000-4000-8000-000000000301", Path: "big.bin", Op: "WRITE", SHA256: digest(base)}); err != nil {
		t.Fatal(err)
	}
	if err := st.MarkAck("00000000-0000-4000-8000-000000000301", 1, digest(base)); err != nil {
		t.Fatal(err)
	}
	data := bytes.Repeat([]byte("abcdefgh"), (6*1024*1024)/8)
	writeFile(t, local, "big.bin", data)

	loop.HandleEvent(watcher.Event{Path: "big.bin", Op: "CREATE", SHA256: digest(data)})

	frames := ft.find("UPSERT", "big.bin")
	if len(frames) < 2 {
		t.Fatalf("chunked upload frames = %d, want >=2", len(frames))
	}
	for index, frame := range frames {
		if frame["base_sha256"] != digest(base) {
			t.Fatalf("frame %d base = %#v, want %s", index, frame["base_sha256"], digest(base))
		}
		if frame["event_id"] != frames[0]["event_id"] {
			t.Fatalf("frame %d event_id changed", index)
		}
	}
}

func TestInboundChunkedConflictWithStaleBasePreservesLocalVersion(t *testing.T) {
	loop, _, local, ft := newTestLoop(t, 100*time.Millisecond)
	localData := []byte("LOCAL\n")
	writeFile(t, local, "big.bin", localData)
	// >5 MiB forces chunk frames; the cloud was based on a different version.
	cloudData := bytes.Repeat([]byte("0123456789abcdef"), (6*1024*1024)/16)
	staleBase := digest([]byte("stale\n"))
	eventID := "00000000-0000-4000-8000-000000000401"
	frames := chunkFrames(eventID, "big.bin", cloudData, 18, staleBase)

	for index, frame := range frames {
		loop.HandleMessage(context.Background(), frame)
		if index < len(frames)-1 {
			if _, err := os.Stat(filepath.Join(local, "big.bin.local.conflict")); err == nil {
				t.Fatal("conflict file created before the final frame")
			}
		}
	}

	if got := readFile(t, local, "big.bin"); !bytes.Equal(got, cloudData) {
		t.Fatalf("cloud version not applied (%d bytes)", len(got))
	}
	if got := readFile(t, local, "big.bin.local.conflict"); !bytes.Equal(got, localData) {
		t.Fatalf("local version was not preserved: %q", got)
	}
	if len(ft.find("CONFLICT", "big.bin")) == 0 {
		t.Fatal("chunked conflict did not emit CONFLICT")
	}
}

func TestPendingPredecessorNeverUsedAsBase(t *testing.T) {
	loop, st, local, ft := newTestLoop(t, 100*time.Millisecond)
	base := []byte("base\n")
	if err := st.Append(store.Event{EventID: "00000000-0000-4000-8000-000000000501", Path: "a.py", Op: "WRITE", SHA256: digest(base)}); err != nil {
		t.Fatal(err)
	}
	if err := st.MarkAck("00000000-0000-4000-8000-000000000501", 1, digest(base)); err != nil {
		t.Fatal(err)
	}
	// E1 was sent but its ACK was lost, so it remains pending. E2 is a second
	// offline edit. The contract is base only on the confirmed LastSyncedSHA256:
	// never on the unconfirmed pending predecessor E1.
	firstEdit := []byte("first\n")
	if err := st.Append(store.Event{EventID: "00000000-0000-4000-8000-000000000502", Path: "a.py", Op: "WRITE", SHA256: digest(firstEdit)}); err != nil {
		t.Fatal(err)
	}
	secondEdit := []byte("second\n")
	writeFile(t, local, "a.py", secondEdit)

	loop.HandleEvent(watcher.Event{Path: "a.py", Op: "WRITE", SHA256: digest(secondEdit)})

	frames := ft.find("UPSERT", "a.py")
	if len(frames) != 1 {
		t.Fatalf("UPSERT frames = %d, want 1", len(frames))
	}
	if frames[0]["base_sha256"] != digest(base) {
		t.Fatalf("base = %#v, want the confirmed last-synced hash %s", frames[0]["base_sha256"], digest(base))
	}
	if frames[0]["base_sha256"] == digest(firstEdit) {
		t.Fatalf("base used the unconfirmed pending predecessor %s", digest(firstEdit))
	}
	pending, err := st.Pending()
	if err != nil {
		t.Fatal(err)
	}
	if len(pending) != 1 || pending[0].SHA256 != digest(secondEdit) {
		t.Fatalf("pending = %#v, want only the newest version", pending)
	}
}

func TestSamePathPendingEventsMergeBeforeSend(t *testing.T) {
	loop, st, local, ft := newTestLoop(t, 100*time.Millisecond)
	base := []byte("base\n")
	if err := st.Append(store.Event{EventID: "00000000-0000-4000-8000-000000000511", Path: "a.py", Op: "WRITE", SHA256: digest(base)}); err != nil {
		t.Fatal(err)
	}
	if err := st.MarkAck("00000000-0000-4000-8000-000000000511", 1, digest(base)); err != nil {
		t.Fatal(err)
	}

	// First local edit is sent but never ACKed, so it stays pending.
	firstEdit := []byte("first\n")
	writeFile(t, local, "a.py", firstEdit)
	loop.HandleEvent(watcher.Event{Path: "a.py", Op: "WRITE", SHA256: digest(firstEdit)})
	if pending, _ := st.Pending(); len(pending) != 1 {
		t.Fatalf("pending after first edit = %#v", pending)
	}

	// A newer edit for the same path must replace the unsent predecessor rather
	// than queue behind it; the second upload must not carry the first as base.
	secondEdit := []byte("second\n")
	writeFile(t, local, "a.py", secondEdit)
	loop.HandleEvent(watcher.Event{Path: "a.py", Op: "WRITE", SHA256: digest(secondEdit)})

	pending, err := st.Pending()
	if err != nil {
		t.Fatal(err)
	}
	if len(pending) != 1 {
		t.Fatalf("pending after merge = %#v, want only the newest event", pending)
	}
	if pending[0].SHA256 != digest(secondEdit) {
		t.Fatalf("pending sha = %s, want newest %s", pending[0].SHA256, digest(secondEdit))
	}
	frames := ft.find("UPSERT", "a.py")
	if len(frames) < 2 {
		t.Fatalf("UPSERT frames = %d, want the first edit plus the merged second", len(frames))
	}
	newest := frames[len(frames)-1]
	if newest["sha256"] != digest(secondEdit) {
		t.Fatalf("newest frame sha = %#v", newest["sha256"])
	}
	if newest["base_sha256"] != digest(base) {
		t.Fatalf("newest frame base = %#v, want last-synced %s", newest["base_sha256"], digest(base))
	}
	if newest["base_sha256"] == digest(firstEdit) {
		t.Fatalf("newest frame used the superseded pending event as base")
	}
}

func TestPermanentConflictDropsSupersededPending(t *testing.T) {
	loop, st, local, ft := newTestLoop(t, 100*time.Millisecond)
	base := []byte("base\n")
	if err := st.Append(store.Event{EventID: "00000000-0000-4000-8000-000000000521", Path: "a.py", Op: "WRITE", SHA256: digest(base)}); err != nil {
		t.Fatal(err)
	}
	if err := st.MarkAck("00000000-0000-4000-8000-000000000521", 1, digest(base)); err != nil {
		t.Fatal(err)
	}

	firstEdit := []byte("first\n")
	writeFile(t, local, "a.py", firstEdit)
	loop.HandleEvent(watcher.Event{Path: "a.py", Op: "WRITE", SHA256: digest(firstEdit)})
	frames := ft.find("UPSERT", "a.py")
	if len(frames) != 1 {
		t.Fatalf("UPSERT frames = %d, want 1", len(frames))
	}
	pending, err := st.Pending()
	if err != nil || len(pending) != 1 {
		t.Fatalf("pending = %#v err=%v", pending, err)
	}
	rejectedID := pending[0].EventID

	// A second, newer event is queued but not sent yet (simulating an offline
	// edit racing the rejection). A permanent conflict on the first event must
	// drop every pending event for the path, or the stale chain survives.
	secondEdit := []byte("second\n")
	writeFile(t, local, "a.py", secondEdit)
	if err := st.Append(store.Event{EventID: "00000000-0000-4000-8000-000000000522", Path: "a.py", Op: "WRITE", SHA256: digest(secondEdit)}); err != nil {
		t.Fatal(err)
	}

	loop.HandleMessage(context.Background(), map[string]any{
		"msg_id":       "00000000-0000-4000-8000-000000000523",
		"workspace_id": workspaceID,
		"device_id":    "cloud-gateway",
		"revision":     float64(1),
		"operation":    "ERROR",
		"code":         "sync_conflict",
		"message":      "stale base",
		"ack_msg_id":   frames[0]["msg_id"],
		"event_id":     rejectedID,
	})

	pending, err = st.Pending()
	if err != nil {
		t.Fatal(err)
	}
	if len(pending) != 0 {
		t.Fatalf("superseded pending events survived a permanent conflict: %#v", pending)
	}
	state, found, err := st.GetFile("a.py")
	if err != nil || !found || state.LastSyncedSHA256 != digest(base) {
		t.Fatalf("trusted base changed on conflict: %#v found=%v err=%v", state, found, err)
	}
	meta, _ := st.GetMeta()
	if !meta.NeedsFullReconcile {
		t.Fatal("permanent conflict did not request a reconcile")
	}
}

func TestChunkedPermanentErrorStopsSiblingResends(t *testing.T) {
	root := t.TempDir()
	local := filepath.Join(root, "local")
	if err := os.MkdirAll(local, 0o755); err != nil {
		t.Fatal(err)
	}
	st, err := store.Open(filepath.Join(root, "sync.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })

	type counters struct {
		mu     sync.Mutex
		counts map[string]int
		final  chan struct{}
		dupes  chan string
	}
	state := &counters{
		counts: make(map[string]int),
		final:  make(chan struct{}),
		dupes:  make(chan string, 16),
	}
	var finalOnce sync.Once

	upgrader := websocket.Upgrader{CheckOrigin: func(*http.Request) bool { return true }}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()
		_ = conn.SetReadDeadline(time.Now().Add(testTimeout))
		if _, _, err := conn.ReadMessage(); err != nil { // HELLO
			return
		}
		for {
			_, raw, err := conn.ReadMessage()
			if err != nil {
				return
			}
			msg, err := transport.Decode(raw)
			if err != nil || msg["operation"] != "UPSERT" {
				continue
			}
			msgID, _ := msg["msg_id"].(string)
			eventID, _ := msg["event_id"].(string)
			state.mu.Lock()
			state.counts[msgID]++
			count := state.counts[msgID]
			state.mu.Unlock()
			if count > 1 {
				select {
				case state.dupes <- msgID:
				default:
				}
			}

			// Frame sequence metadata lives on the envelope for chunks
			// produced by this daemon.
			frameIndex, _ := msg["chunk_index"].(float64)
			frameCount, _ := msg["chunk_count"].(float64)
			if frameCount > 0 && frameIndex == frameCount-1 {
				finalOnce.Do(func() { close(state.final) })
				ack := map[string]any{
					"msg_id":       "00000000-0000-4000-8000-000000000801",
					"workspace_id": workspaceID,
					"device_id":    "cloud-gateway",
					"revision":     float64(1),
					"operation":    "ERROR",
					"code":         "sync_conflict",
					"message":      "stale base",
					"ack_msg_id":   msgID,
					"event_id":     eventID,
					"timestamp":    time.Now().UTC().Format(time.RFC3339),
				}
				rawAck, _ := transport.Encode(ack)
				_ = conn.WriteMessage(websocket.TextMessage, rawAck)
			}
		}
	}))
	t.Cleanup(srv.Close)

	client := &transport.Client{
		URL:         "ws" + strings.TrimPrefix(srv.URL, "http"),
		WorkspaceID: workspaceID,
		DeviceID:    "local",
	}
	ackTimeout := 200 * time.Millisecond
	loop, err := syncloop.New(syncloop.Config{
		WorkspaceID: workspaceID,
		LocalDir:    local,
		Store:       st,
		Transport:   client,
		Ignore:      func(string) bool { return false },
		AckTimeout:  ackTimeout,
	})
	if err != nil {
		t.Fatal(err)
	}
	client.OnMessage = loop.HandleMessage
	client.Hello = loop.Hello

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() { _ = client.Run(ctx) }()
	go func() { _ = loop.Run(ctx) }()

	data := bytes.Repeat([]byte("abcdefgh"), (6*1024*1024)/8)
	writeFile(t, local, "big.bin", data)
	loop.HandleEvent(watcher.Event{Path: "big.bin", Op: "CREATE", SHA256: digest(data)})

	select {
	case <-state.final:
	case <-time.After(testTimeout):
		t.Fatal("timed out waiting for the final chunk frame")
	}
	eventually(t, "rejected pending event to clear", func() bool {
		pending, _ := st.Pending()
		return len(pending) == 0
	})

	// No sibling frame may be resent after the permanent rejection. Observe
	// four ACK timeouts so even a late scheduler wakeup cannot hide a resend.
	select {
	case msgID := <-state.dupes:
		t.Fatalf("frame %s was resent after a permanent rejection", msgID)
	case <-time.After(4 * ackTimeout):
	}
}

func TestAckTimeoutResendsSameMessageID(t *testing.T) {
	root := t.TempDir()
	local := filepath.Join(root, "local")
	if err := os.MkdirAll(local, 0o755); err != nil {
		t.Fatal(err)
	}
	st, err := store.Open(filepath.Join(root, "sync.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })

	type seen struct {
		mu     sync.Mutex
		counts map[string]int
	}
	recorded := &seen{counts: make(map[string]int)}
	acked := make(chan string, 4)

	upgrader := websocket.Upgrader{CheckOrigin: func(*http.Request) bool { return true }}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()
		_ = conn.SetReadDeadline(time.Now().Add(testTimeout))
		if _, _, err := conn.ReadMessage(); err != nil { // HELLO
			return
		}
		for {
			_, raw, err := conn.ReadMessage()
			if err != nil {
				return
			}
			msg, err := transport.Decode(raw)
			if err != nil {
				continue
			}
			if msg["operation"] != "UPSERT" {
				continue
			}
			msgID, _ := msg["msg_id"].(string)
			recorded.mu.Lock()
			recorded.counts[msgID]++
			attempt := recorded.counts[msgID]
			recorded.mu.Unlock()
			if attempt == 1 {
				continue // drop the first ACK
			}
			ack := map[string]any{
				"msg_id":           "00000000-0000-4000-8000-000000000201",
				"workspace_id":     workspaceID,
				"device_id":        "cloud-gateway",
				"revision":         float64(11),
				"operation":        "SYNC_ACK",
				"ack_msg_id":       msgID,
				"applied_revision": float64(11),
				"timestamp":        time.Now().UTC().Format(time.RFC3339),
			}
			rawAck, _ := transport.Encode(ack)
			if err := conn.WriteMessage(websocket.TextMessage, rawAck); err != nil {
				return
			}
			select {
			case acked <- msgID:
			default:
			}
			return
		}
	}))
	t.Cleanup(srv.Close)

	client := &transport.Client{
		URL:         "ws" + strings.TrimPrefix(srv.URL, "http"),
		WorkspaceID: workspaceID,
		DeviceID:    "local",
	}
	loop, err := syncloop.New(syncloop.Config{
		WorkspaceID: workspaceID,
		LocalDir:    local,
		Store:       st,
		Transport:   client,
		AckTimeout:  50 * time.Millisecond,
	})
	if err != nil {
		t.Fatal(err)
	}
	client.OnMessage = loop.HandleMessage
	client.Hello = loop.Hello

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() { _ = client.Run(ctx) }()
	go func() { _ = loop.Run(ctx) }()
	writeFile(t, local, "a.py", []byte("resend\n"))
	loop.HandleEvent(watcher.Event{Path: "a.py", Op: "CREATE", SHA256: digest([]byte("resend\n"))})

	select {
	case msgID := <-acked:
		recorded.mu.Lock()
		count := recorded.counts[msgID]
		recorded.mu.Unlock()
		if count < 2 {
			t.Fatalf("message %s was ACKed after %d sends", msgID, count)
		}
	case <-time.After(testTimeout):
		t.Fatal("timed out waiting for the resent ACK")
	}

	eventually(t, "pending queue cleared", func() bool {
		pending, _ := st.Pending()
		return len(pending) == 0
	})
	state, found, err := st.GetFile("a.py")
	if err != nil || !found {
		t.Fatalf("file state: %v found=%v", err, found)
	}
	if state.LastSyncedSHA256 != digest([]byte("resend\n")) {
		t.Fatalf("last synced = %s", state.LastSyncedSHA256)
	}
}
