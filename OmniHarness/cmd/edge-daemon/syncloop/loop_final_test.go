package syncloop_test

import (
	"bytes"
	"context"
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
	"github.com/fsnotify/fsnotify"
	"github.com/gorilla/websocket"
)

func TestEmptyFileRoundTrip(t *testing.T) {
	loop, st, local, ft := newTestLoop(t, 2*time.Second)
	emptySHA := digest(nil)
	inboundID := "00000000-0000-4000-8000-000000000b01"

	loop.HandleMessage(context.Background(), upsertMessage(inboundID, "empty.txt", nil, ""))

	if data := readFile(t, local, "empty.txt"); len(data) != 0 {
		t.Fatalf("inbound empty file has %d bytes", len(data))
	}
	state, found, err := st.GetFile("empty.txt")
	if err != nil || !found || state.SHA256 != emptySHA {
		t.Fatalf("empty inbound state=%#v found=%v err=%v", state, found, err)
	}

	writeFile(t, local, "out.txt", nil)
	loop.HandleEvent(watcher.Event{Path: "out.txt", Op: "CREATE", SHA256: emptySHA})

	frames := ft.find("UPSERT", "out.txt")
	if len(frames) != 1 {
		t.Fatalf("empty outbound frames = %d, want 1", len(frames))
	}
	content := frames[0]["patch_or_content"].(map[string]any)
	if content["data_b64"] != "" || frames[0]["sha256"] != emptySHA {
		t.Fatalf("empty outbound payload = %#v", frames[0])
	}
}

func TestRetryableErrorRetriesFrameUntilAck(t *testing.T) {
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

	var mu sync.Mutex
	counts := make(map[string]int)
	acked := make(chan string, 1)
	upgrader := websocket.Upgrader{CheckOrigin: func(*http.Request) bool { return true }}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()
		_ = conn.SetReadDeadline(time.Now().Add(testTimeout))
		if _, _, err := conn.ReadMessage(); err != nil {
			return
		}
		rejected := false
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
			mu.Lock()
			counts[msgID]++
			count := counts[msgID]
			mu.Unlock()
			if !rejected {
				rejected = true
				payload := map[string]any{
					"msg_id":       "00000000-0000-4000-8000-000000000b11",
					"workspace_id": workspaceID,
					"device_id":    "cloud-gateway",
					"revision":     float64(0),
					"operation":    "ERROR",
					"code":         "engine_unavailable",
					"message":      "transient",
					"retryable":    true,
					"ack_msg_id":   msgID,
					"event_id":     eventID,
					"timestamp":    time.Now().UTC().Format(time.RFC3339),
				}
				encoded, _ := transport.Encode(payload)
				_ = conn.WriteMessage(websocket.TextMessage, encoded)
				continue
			}
			if count < 2 {
				continue
			}
			payload := map[string]any{
				"msg_id":           "00000000-0000-4000-8000-000000000b12",
				"workspace_id":     workspaceID,
				"device_id":        "cloud-gateway",
				"revision":         float64(2),
				"operation":        "SYNC_ACK",
				"ack_msg_id":       msgID,
				"applied_revision": float64(2),
				"timestamp":        time.Now().UTC().Format(time.RFC3339),
			}
			encoded, _ := transport.Encode(payload)
			_ = conn.WriteMessage(websocket.TextMessage, encoded)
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
		AckTimeout:  60 * time.Millisecond,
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

	writeFile(t, local, "a.py", []byte("retry\n"))
	loop.HandleEvent(watcher.Event{Path: "a.py", Op: "CREATE", SHA256: digest([]byte("retry\n"))})

	select {
	case msgID := <-acked:
		mu.Lock()
		count := counts[msgID]
		mu.Unlock()
		if count < 2 {
			t.Fatalf("frame was ACKed after %d sends", count)
		}
	case <-time.After(testTimeout):
		t.Fatal("timed out waiting for retryable error recovery")
	}
	eventually(t, "pending cleared after retry", func() bool {
		pending, _ := st.Pending()
		return len(pending) == 0
	})
}

type fakeWatcherSource struct {
	events chan fsnotify.Event
	errs   chan error
	added  chan string
}

func newFakeWatcherSource() *fakeWatcherSource {
	return &fakeWatcherSource{
		events: make(chan fsnotify.Event, 16),
		errs:   make(chan error, 4),
		added:  make(chan string, 64),
	}
}

func (f *fakeWatcherSource) Add(path string) error {
	select {
	case f.added <- path:
	default:
	}
	return nil
}
func (f *fakeWatcherSource) Events() <-chan fsnotify.Event { return f.events }
func (f *fakeWatcherSource) Errors() <-chan error          { return f.errs }
func (f *fakeWatcherSource) Close() error                  { return nil }

func TestOverflowRequestsReconcileAndClearsFlag(t *testing.T) {
	loop, st, local, ft := newTestLoop(t, 100*time.Millisecond)
	src := newFakeWatcherSource()
	w, err := watcher.New(
		local,
		50*time.Millisecond,
		nil,
		loop.HandleEvent,
		watcher.WithNeedsFullReconcile(loop.RequestReconcile),
	)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() {
		defer close(done)
		w.RunWithSource(ctx, src)
	}()
	t.Cleanup(func() {
		cancel()
		select {
		case <-done:
		case <-time.After(testTimeout):
			t.Error("watcher did not stop")
		}
	})
	select {
	case <-src.added:
	case <-time.After(testTimeout):
		t.Fatal("watcher did not install a watch")
	}

	src.errs <- fsnotify.ErrEventOverflow

	eventually(t, "needs_full_reconcile persisted", func() bool {
		meta, _ := st.GetMeta()
		return meta.NeedsFullReconcile
	})
	loop.MaybeReconcile()

	hello := ft.find("HELLO", "")
	if len(hello) != 1 {
		t.Fatalf("HELLO frames = %d, want 1", len(hello))
	}
	if hello[0]["manifest_root"] == "" {
		t.Fatalf("HELLO missing manifest: %#v", hello[0])
	}

	loop.HandleMessage(context.Background(), map[string]any{
		"msg_id":       "00000000-0000-4000-8000-000000000b21",
		"workspace_id": workspaceID,
		"device_id":    "cloud-gateway",
		"revision":     float64(3),
		"operation":    "RECONCILE",
		"manifest":     []any{},
	})
	meta, _ := st.GetMeta()
	if meta.NeedsFullReconcile {
		t.Fatal("needs_full_reconcile was not cleared by RECONCILE")
	}
	if meta.LastServerRevision != 3 {
		t.Fatalf("last server revision = %d, want 3", meta.LastServerRevision)
	}
}

func conflictPush(base, localSHA, remoteSHA string) map[string]any {
	return map[string]any{
		"path":                "a.py",
		"local_sha256":        localSHA,
		"remote_sha256":       remoteSHA,
		"base_sha256":         base,
		"local_conflict_path": "a.py.local.conflict",
	}
}

func TestConflictUpsertPreservesNewerLocalEdit(t *testing.T) {
	loop, st, local, ft := newTestLoop(t, 2*time.Second)
	newer := []byte("newer local\n")
	writeFile(t, local, "a.py", newer)
	cloud := []byte("cloud version\n")
	msg := upsertMessage("00000000-0000-4000-8000-000000000b31", "a.py", cloud, digest([]byte("older local\n")))
	msg["conflict"] = conflictPush(digest([]byte("base\n")), digest([]byte("older local\n")), digest(cloud))

	loop.HandleMessage(context.Background(), msg)

	if got := readFile(t, local, "a.py"); !bytes.Equal(got, cloud) {
		t.Fatalf("cloud version = %q", got)
	}
	if got := readFile(t, local, "a.py.local.conflict"); !bytes.Equal(got, newer) {
		t.Fatalf("newer local version was lost: %q", got)
	}
	records, _ := st.Conflicts()
	if len(records) != 1 || records[0].LocalSHA256 != digest(newer) {
		t.Fatalf("conflict records = %#v", records)
	}
	emitted := ft.find("CONFLICT", "a.py")
	if len(emitted) == 0 {
		t.Fatal("fresh conflict was not emitted")
	}
	conflict := emitted[0]["conflict"].(map[string]any)
	if conflict["local_sha256"] != digest(newer) {
		t.Fatalf("emitted conflict = %#v", conflict)
	}
}

func TestConflictDeletePreservesNewerLocalEdit(t *testing.T) {
	loop, _, local, ft := newTestLoop(t, 2*time.Second)
	newer := []byte("newer local\n")
	writeFile(t, local, "a.py", newer)
	msg := map[string]any{
		"msg_id":       "00000000-0000-4000-8000-000000000b41",
		"event_id":     "00000000-0000-4000-8000-000000000b42",
		"workspace_id": workspaceID,
		"device_id":    "cloud-gateway",
		"revision":     float64(4),
		"operation":    "DELETE",
		"path":         "a.py",
		"base_sha256":  digest([]byte("older local\n")),
		"conflict":     conflictPush(digest([]byte("base\n")), digest([]byte("older local\n")), ""),
	}

	loop.HandleMessage(context.Background(), msg)

	if _, err := os.Stat(filepath.Join(local, "a.py")); !os.IsNotExist(err) {
		t.Fatalf("delete did not remove path: %v", err)
	}
	if got := readFile(t, local, "a.py.local.conflict"); !bytes.Equal(got, newer) {
		t.Fatalf("newer local version was lost: %q", got)
	}
	if len(ft.find("CONFLICT", "a.py")) == 0 {
		t.Fatal("delete conflict was not emitted")
	}
}

func TestCloudPushWithoutBaseOntoExistingLocalConflicts(t *testing.T) {
	loop, _, local, _ := newTestLoop(t, 2*time.Second)
	localData := []byte("local\n")
	writeFile(t, local, "a.py", localData)
	cloud := []byte("cloud\n")

	loop.HandleMessage(context.Background(), upsertMessage("00000000-0000-4000-8000-000000000b51", "a.py", cloud, ""))

	if got := readFile(t, local, "a.py"); !bytes.Equal(got, cloud) {
		t.Fatalf("cloud version = %q", got)
	}
	if got := readFile(t, local, "a.py.local.conflict"); !bytes.Equal(got, localData) {
		t.Fatalf("base-less push overwrote local content: %q", got)
	}
}

func TestPermanentSyncConflictForcesReconcileWithoutClearingBase(t *testing.T) {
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
	baseData := []byte("base\n")
	if err := st.Append(store.Event{EventID: "00000000-0000-4000-8000-000000000b61", Path: "a.py", Op: "WRITE", SHA256: digest(baseData)}); err != nil {
		t.Fatal(err)
	}
	if err := st.MarkAck("00000000-0000-4000-8000-000000000b61", 1, digest(baseData)); err != nil {
		t.Fatal(err)
	}

	helloSeen := make(chan struct{}, 1)
	upgrader := websocket.Upgrader{CheckOrigin: func(*http.Request) bool { return true }}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()
		_ = conn.SetReadDeadline(time.Now().Add(testTimeout))
		if _, _, err := conn.ReadMessage(); err != nil { // initial HELLO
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
			switch msg["operation"] {
			case "UPSERT":
				payload := map[string]any{
					"msg_id":       "00000000-0000-4000-8000-000000000b62",
					"workspace_id": workspaceID,
					"device_id":    "cloud-gateway",
					"revision":     float64(1),
					"operation":    "ERROR",
					"code":         "sync_conflict",
					"message":      "stale base",
					"ack_msg_id":   msg["msg_id"],
					"event_id":     msg["event_id"],
					"timestamp":    time.Now().UTC().Format(time.RFC3339),
				}
				encoded, _ := transport.Encode(payload)
				_ = conn.WriteMessage(websocket.TextMessage, encoded)
			case "HELLO":
				select {
				case helloSeen <- struct{}{}:
				default:
				}
			}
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
		AckTimeout:  100 * time.Millisecond,
	})
	if err != nil {
		t.Fatal(err)
	}
	client.OnMessage = loop.HandleMessage
	client.Hello = loop.Hello
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() { _ = client.Run(ctx) }()

	writeFile(t, local, "a.py", []byte("edited\n"))
	loop.HandleEvent(watcher.Event{Path: "a.py", Op: "WRITE", SHA256: digest([]byte("edited\n"))})

	eventually(t, "rejected event dropped", func() bool {
		pending, _ := st.Pending()
		return len(pending) == 0
	})
	state, found, _ := st.GetFile("a.py")
	if !found || state.LastSyncedSHA256 != digest(baseData) {
		t.Fatalf("last_synced was cleared by permanent conflict: %#v", state)
	}
	meta, _ := st.GetMeta()
	if !meta.NeedsFullReconcile {
		t.Fatal("permanent sync_conflict did not persist needs_full_reconcile")
	}
	loop.MaybeReconcile()
	select {
	case <-helloSeen:
	case <-time.After(testTimeout):
		t.Fatal("reconcile HELLO was not sent")
	}
	loop.HandleMessage(context.Background(), map[string]any{
		"msg_id":       "00000000-0000-4000-8000-000000000b63",
		"workspace_id": workspaceID,
		"device_id":    "cloud-gateway",
		"revision":     float64(2),
		"operation":    "RECONCILE",
		"manifest":     []any{},
	})
	meta, _ = st.GetMeta()
	if meta.NeedsFullReconcile {
		t.Fatal("reconcile flag did not clear")
	}
}
