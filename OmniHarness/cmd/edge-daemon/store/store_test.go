package store_test

import (
	"errors"
	"path/filepath"
	"reflect"
	"testing"

	"github.com/edgepilot/omniharness/edge-daemon/store"
)

func openStore(t *testing.T) *store.Store {
	t.Helper()
	s, err := store.Open(filepath.Join(t.TempDir(), "sync.db"))
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	t.Cleanup(func() {
		if err := s.Close(); err != nil {
			t.Errorf("Close: %v", err)
		}
	})
	return s
}

func TestReopenReplaysPendingEvents(t *testing.T) {
	path := filepath.Join(t.TempDir(), "sync.db")
	s, err := store.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	for _, p := range []string{"a.py", "b.py", "c.py"} {
		if err := s.Append(store.Event{EventID: p, Path: p, SHA256: "x", Op: "WRITE"}); err != nil {
			t.Fatal(err)
		}
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s, err = store.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	pending, err := s.Pending()
	if err != nil {
		t.Fatal(err)
	}
	if len(pending) != 3 || pending[0].Path != "a.py" || pending[2].Path != "c.py" {
		t.Fatalf("unexpected pending: %#v", pending)
	}
}

func TestAckUpdatesLastSyncedHash(t *testing.T) {
	path := filepath.Join(t.TempDir(), "sync.db")
	s, err := store.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := s.Append(store.Event{EventID: "e1", Path: "a.py", SHA256: "new", Op: "WRITE"}); err != nil {
		t.Fatal(err)
	}
	if err := s.MarkAck("e1", 1, "new"); err != nil {
		t.Fatal(err)
	}
	file, ok, err := s.GetFile("a.py")
	if err != nil {
		t.Fatal(err)
	}
	if !ok || file.LastSyncedSHA256 != "new" || file.SHA256 != "new" {
		t.Fatalf("unexpected file: %#v ok=%v", file, ok)
	}
	if pending, _ := s.Pending(); len(pending) != 0 {
		t.Fatalf("pending should be empty: %#v", pending)
	}

	// The ACK record must survive a restart so a replayed SYNC_ACK stays a
	// no-op instead of resurrecting the event or advancing state twice.
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s, err = store.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	if err := s.MarkAck("e1", 1, "new"); err != nil {
		t.Fatalf("replayed ACK: %v", err)
	}
	if pending, _ := s.Pending(); len(pending) != 0 {
		t.Fatalf("pending after replayed ACK: %#v", pending)
	}
	if file, ok, _ := s.GetFile("a.py"); !ok || file.LastSyncedSHA256 != "new" {
		t.Fatalf("file after replayed ACK: %#v ok=%v", file, ok)
	}
}

func TestAckDoesNotRegressNewerPendingHash(t *testing.T) {
	s := openStore(t)
	if err := s.Append(store.Event{EventID: "e1", Path: "a.py", SHA256: "A", Op: "WRITE"}); err != nil {
		t.Fatal(err)
	}
	if err := s.Append(store.Event{EventID: "e2", Path: "a.py", SHA256: "B", Op: "WRITE"}); err != nil {
		t.Fatal(err)
	}
	if err := s.MarkAck("e1", 1, "A"); err != nil {
		t.Fatal(err)
	}
	file, ok, err := s.GetFile("a.py")
	if err != nil {
		t.Fatal(err)
	}
	if !ok || file.SHA256 != "B" || file.LastSyncedSHA256 != "A" {
		t.Fatalf("unexpected file after ACK: %#v ok=%v", file, ok)
	}
	pending, err := s.Pending()
	if err != nil {
		t.Fatal(err)
	}
	if len(pending) != 1 || pending[0].EventID != "e2" {
		t.Fatalf("pending after ACK = %#v, want only e2", pending)
	}
}

func TestDuplicateEventIsIdempotent(t *testing.T) {
	s := openStore(t)
	first := store.Event{EventID: "e1", Path: "a.py", SHA256: "one", Op: "WRITE"}
	if err := s.Append(first); err != nil {
		t.Fatal(err)
	}
	// A duplicate event_id must not enqueue a second pending event or update
	// file state from the duplicate payload.
	if err := s.Append(store.Event{EventID: "e1", Path: "b.py", SHA256: "two", Op: "WRITE"}); err != nil {
		t.Fatal(err)
	}
	pending, err := s.Pending()
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(pending, []store.Event{first}) {
		t.Fatalf("pending after duplicate: %#v", pending)
	}
	if file, ok, _ := s.GetFile("a.py"); !ok || file.SHA256 != "one" {
		t.Fatalf("file a.py after duplicate: %#v ok=%v", file, ok)
	}
	if _, ok, _ := s.GetFile("b.py"); ok {
		t.Fatal("duplicate Append created file state for b.py")
	}

	if err := s.MarkAck("e1", 7, "one"); err != nil {
		t.Fatal(err)
	}
	// Re-appending an already acknowledged event must not resurrect it.
	if err := s.Append(first); err != nil {
		t.Fatal(err)
	}
	if pending, _ := s.Pending(); len(pending) != 0 {
		t.Fatalf("acked event was resurrected: %#v", pending)
	}
	// A replayed ACK with a different revision must not advance state again.
	if err := s.MarkAck("e1", 99, "two"); err != nil {
		t.Fatalf("replayed ACK: %v", err)
	}
	snap, err := s.Snapshot()
	if err != nil {
		t.Fatal(err)
	}
	if snap.Meta.LocalRevision != 7 {
		t.Fatalf("local_revision = %d, want 7", snap.Meta.LocalRevision)
	}
	if file := snap.Files["a.py"]; file.SHA256 != "one" || file.LastSyncedSHA256 != "one" {
		t.Fatalf("file after replayed ACK: %#v", file)
	}
}

func TestSnapshotIncludesMetaFilesAndConflicts(t *testing.T) {
	path := filepath.Join(t.TempDir(), "sync.db")
	s, err := store.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	meta := store.Meta{
		WorkspaceID:        "ws-1",
		LocalRevision:      7,
		LastServerRevision: 5,
		NeedsFullReconcile: true,
	}
	if err := s.PutMeta(meta); err != nil {
		t.Fatal(err)
	}
	if got, err := s.GetMeta(); err != nil || got != meta {
		t.Fatalf("GetMeta = %#v, %v; want %#v", got, err, meta)
	}
	if err := s.Append(store.Event{EventID: "e1", Path: "a.py", SHA256: "aaa", Op: "WRITE"}); err != nil {
		t.Fatal(err)
	}
	if err := s.Append(store.Event{EventID: "e2", Path: "b.py", SHA256: "bbb", Op: "WRITE"}); err != nil {
		t.Fatal(err)
	}
	conflict := store.Conflict{
		EventID:           "c1",
		Path:              "a.py",
		LocalSHA256:       "aaa",
		RemoteSHA256:      "bbb",
		BaseSHA256:        "ccc",
		LocalConflictPath: "a.py.local.conflict",
	}
	if err := s.PutConflict(conflict); err != nil {
		t.Fatal(err)
	}
	if got, err := s.Conflicts(); err != nil || len(got) != 1 || got[0].EventID != "c1" {
		t.Fatalf("Conflicts = %#v, %v", got, err)
	}

	assertSnapshot := func(t *testing.T, s *store.Store) {
		t.Helper()
		snap, err := s.Snapshot()
		if err != nil {
			t.Fatal(err)
		}
		if len(snap.Pending) != 2 || snap.Pending[0].EventID != "e1" || snap.Pending[1].EventID != "e2" {
			t.Fatalf("pending = %#v", snap.Pending)
		}
		if len(snap.Files) != 2 {
			t.Fatalf("files = %#v", snap.Files)
		}
		if file := snap.Files["a.py"]; file.SHA256 != "aaa" {
			t.Fatalf("files[a.py] = %#v", file)
		}
		if snap.Meta != meta {
			t.Fatalf("meta = %#v, want %#v", snap.Meta, meta)
		}
		if len(snap.Conflicts) != 1 || snap.Conflicts[0] != conflict {
			t.Fatalf("conflicts = %#v, want %#v", snap.Conflicts, conflict)
		}
	}

	assertSnapshot(t, s)
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s, err = store.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	assertSnapshot(t, s)
}

func TestMissingAckReturnsTypedError(t *testing.T) {
	s := openStore(t)
	if err := s.MarkAck("does-not-exist", 3, "sha"); !errors.Is(err, store.ErrUnknownEvent) {
		t.Fatalf("MarkAck unknown event = %v, want ErrUnknownEvent", err)
	}
	if pending, _ := s.Pending(); len(pending) != 0 {
		t.Fatalf("pending = %#v", pending)
	}
	if _, ok, _ := s.GetFile("does-not-exist"); ok {
		t.Fatal("unknown ACK created file state")
	}
	if meta, _ := s.GetMeta(); meta.LocalRevision != 0 {
		t.Fatalf("local_revision = %d, want 0", meta.LocalRevision)
	}
}

func TestOpenRejectsEmptyPath(t *testing.T) {
	if _, err := store.Open(""); !errors.Is(err, store.ErrEmptyPath) {
		t.Fatalf("Open(\"\") = %v, want ErrEmptyPath", err)
	}
}

func TestOpenFailsWhileDatabaseIsLocked(t *testing.T) {
	path := filepath.Join(t.TempDir(), "sync.db")
	first, err := store.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if second, err := store.Open(path); err == nil {
		_ = second.Close()
		_ = first.Close()
		t.Fatal("Open succeeded while the database was already locked")
	}
	if err := first.Close(); err != nil {
		t.Fatal(err)
	}
	reopened, err := store.Open(path)
	if err != nil {
		t.Fatalf("Open after releasing the lock: %v", err)
	}
	defer reopened.Close()
}

func TestBlockedTombstonesPersistAcrossRestart(t *testing.T) {
	path := filepath.Join(t.TempDir(), "sync.db")
	s, err := store.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := s.PutBlocked("a.py"); err != nil {
		t.Fatal(err)
	}
	if err := s.PutBlocked("nested/b.py"); err != nil {
		t.Fatal(err)
	}
	if err := s.ClearBlocked("a.py"); err != nil {
		t.Fatal(err)
	}
	// Clearing an absent block is a no-op, not an error.
	if err := s.ClearBlocked("missing.py"); err != nil {
		t.Fatalf("ClearBlocked(missing) = %v", err)
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}

	s, err = store.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	blocked, err := s.BlockedTombstones()
	if err != nil {
		t.Fatal(err)
	}
	if len(blocked) != 1 || !blocked["nested/b.py"] || blocked["a.py"] {
		t.Fatalf("blocked tombstones after restart = %#v", blocked)
	}
}

func TestReplayedOlderAckDoesNotRegressLastSynced(t *testing.T) {
	s := openStore(t)
	base := "1111111111111111111111111111111111111111111111111111111111111111"
	first := "2222222222222222222222222222222222222222222222222222222222222222"
	second := "3333333333333333333333333333333333333333333333333333333333333333"
	if err := s.Append(store.Event{EventID: "base", Path: "a.py", Op: "WRITE", SHA256: base}); err != nil {
		t.Fatal(err)
	}
	if err := s.MarkAck("base", 1, base); err != nil {
		t.Fatal(err)
	}
	if err := s.Append(store.Event{EventID: "e1", Path: "a.py", Op: "WRITE", SHA256: first}); err != nil {
		t.Fatal(err)
	}
	if err := s.Append(store.Event{EventID: "e2", Path: "a.py", Op: "WRITE", SHA256: second}); err != nil {
		t.Fatal(err)
	}
	if err := s.MarkAck("e2", 2, second); err != nil {
		t.Fatal(err)
	}
	// e1's ACK was lost; a replayed rev1 ACK must remove the pending event but
	// must not regress the trusted base from e2.
	if err := s.MarkAck("e1", 1, first); err != nil {
		t.Fatal(err)
	}
	state, found, err := s.GetFile("a.py")
	if err != nil || !found {
		t.Fatalf("GetFile: %v found=%v", err, found)
	}
	if state.LastSyncedSHA256 != second {
		t.Fatalf("last_synced = %s, want %s", state.LastSyncedSHA256, second)
	}
	if state.AckRevision != 2 {
		t.Fatalf("ack revision = %d, want 2", state.AckRevision)
	}
	pending, err := s.Pending()
	if err != nil || len(pending) != 0 {
		t.Fatalf("pending = %#v err=%v", pending, err)
	}
}
