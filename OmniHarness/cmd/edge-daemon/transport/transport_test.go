package transport_test

import (
	"context"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"reflect"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/edgepilot/omniharness/edge-daemon/transport"
	"github.com/gorilla/websocket"
)

const testTimeout = 5 * time.Second

var uuidV4 = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)

// eventually polls cond until it becomes true or the bound expires. Tests never
// infer completion from a fixed sleep.
func eventually(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(testTimeout)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("timed out after %s waiting for %s", testTimeout, what)
}

// newWSServer starts a real WebSocket server backed by httptest. handler owns
// the upgraded connection; when it returns the connection is closed.
func newWSServer(t *testing.T, handler func(*websocket.Conn, *http.Request)) (*httptest.Server, string) {
	t.Helper()
	upgrader := websocket.Upgrader{CheckOrigin: func(*http.Request) bool { return true }}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()
		handler(conn, r)
	}))
	t.Cleanup(srv.Close)
	return srv, "ws" + strings.TrimPrefix(srv.URL, "http")
}

func readText(conn *websocket.Conn) ([]byte, error) {
	_ = conn.SetReadDeadline(time.Now().Add(testTimeout))
	_, raw, err := conn.ReadMessage()
	return raw, err
}

func TestRejectsOversizeFrame(t *testing.T) {
	if _, err := transport.Decode(make([]byte, transport.MaxFrame+1)); err == nil {
		t.Fatal("expected Decode to reject an oversize frame")
	}
	oversize := map[string]any{"data": strings.Repeat("a", transport.MaxFrame)}
	if _, err := transport.Encode(oversize); err == nil {
		t.Fatal("expected Encode to reject an oversize frame")
	}
}

func TestDecodeRejectsNonObject(t *testing.T) {
	for _, raw := range []string{"null", "[]", `"text"`, "42", "true"} {
		if _, err := transport.Decode([]byte(raw)); err == nil {
			t.Errorf("Decode(%q) succeeded; want non-object error", raw)
		}
	}
	if _, err := transport.Encode(nil); err == nil {
		t.Fatal("expected Encode(nil) to reject a null frame")
	}
}

func TestEncodeDecodeRoundTrip(t *testing.T) {
	msg := map[string]any{
		"msg_id":       "2b9d1f4e-2f0d-4a52-9b0f-0f62a0f1c7d1",
		"workspace_id": "demo-ws",
		"operation":    "UPSERT",
		"revision":     float64(7),
		"flag":         true,
		"nullable":     nil,
		"unicode":      "你好",
		"manifest": []any{
			map[string]any{"path": "pkg/a.py", "sha256": "abc"},
		},
	}
	raw, err := transport.Encode(msg)
	if err != nil {
		t.Fatalf("Encode: %v", err)
	}
	decoded, err := transport.Decode(raw)
	if err != nil {
		t.Fatalf("Decode: %v", err)
	}
	if !reflect.DeepEqual(decoded, msg) {
		t.Fatalf("round trip mismatch:\n got: %#v\nwant: %#v", decoded, msg)
	}
}

func TestClientSendsHelloWithBearerToken(t *testing.T) {
	type helloRecord struct {
		auth string
		msg  map[string]any
		err  error
	}
	records := make(chan helloRecord, 1)
	stop := make(chan struct{})

	_, url := newWSServer(t, func(conn *websocket.Conn, r *http.Request) {
		auth := r.Header.Get("Authorization")
		raw, err := readText(conn)
		if err != nil {
			select {
			case records <- helloRecord{auth: auth, err: err}:
			default:
			}
			return
		}
		msg, err := transport.Decode(raw)
		select {
		case records <- helloRecord{auth: auth, msg: msg, err: err}:
		default:
		}
		<-stop
	})

	client := &transport.Client{
		URL:         url,
		Token:       "test-token",
		WorkspaceID: "ws-1",
		DeviceID:    "dev-1",
	}
	ctx, cancel := context.WithCancel(context.Background())
	runDone := make(chan error, 1)
	go func() { runDone <- client.Run(ctx) }()
	t.Cleanup(func() {
		cancel()
		select {
		case <-runDone:
		case <-time.After(testTimeout):
			t.Errorf("client did not stop within %s", testTimeout)
		}
		close(stop)
	})

	var rec helloRecord
	select {
	case rec = <-records:
	case <-time.After(testTimeout):
		t.Fatal("timed out waiting for HELLO")
	}
	if rec.err != nil {
		t.Fatalf("read HELLO: %v", rec.err)
	}
	if rec.auth != "Bearer test-token" {
		t.Fatalf("Authorization = %q, want %q", rec.auth, "Bearer test-token")
	}
	if got := rec.msg["operation"]; got != "HELLO" {
		t.Fatalf("operation = %v, want HELLO", got)
	}
	if got := rec.msg["workspace_id"]; got != "ws-1" {
		t.Fatalf("workspace_id = %v, want ws-1", got)
	}
	if got := rec.msg["device_id"]; got != "dev-1" {
		t.Fatalf("device_id = %v, want dev-1", got)
	}
	if got := rec.msg["revision"]; got != float64(0) {
		t.Fatalf("revision = %v, want 0", got)
	}
	id, _ := rec.msg["msg_id"].(string)
	if !uuidV4.MatchString(id) {
		t.Fatalf("msg_id = %q, want UUID v4", id)
	}
	ts, _ := rec.msg["timestamp"].(string)
	if _, err := time.Parse(time.RFC3339, ts); err != nil {
		t.Fatalf("timestamp = %q is not RFC3339: %v", ts, err)
	}
	manifest, ok := rec.msg["manifest"].([]any)
	if !ok || len(manifest) != 0 {
		t.Fatalf("manifest = %#v, want empty array", rec.msg["manifest"])
	}
	root, _ := rec.msg["manifest_root"].(string)
	const emptyRoot = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
	if root != emptyRoot {
		t.Fatalf("manifest_root = %q, want %q", root, emptyRoot)
	}
}

func TestClientReconnectsAndFlushesQueuedMessages(t *testing.T) {
	var connections atomic.Int32
	firstDropped := make(chan struct{})
	var dropOnce sync.Once
	received := make(chan map[string]any, 16)

	_, url := newWSServer(t, func(conn *websocket.Conn, r *http.Request) {
		n := connections.Add(1)
		// The first frame on every connection is HELLO.
		if _, err := readText(conn); err != nil {
			return
		}
		if n == 1 {
			// Send a TCP reset so writes after this point fail instead of
			// being silently buffered into a half-dead socket.
			if tcp, ok := conn.UnderlyingConn().(*net.TCPConn); ok {
				_ = tcp.SetLinger(0)
			}
			_ = conn.Close()
			dropOnce.Do(func() { close(firstDropped) })
			return
		}
		for {
			raw, err := readText(conn)
			if err != nil {
				return
			}
			msg, err := transport.Decode(raw)
			if err != nil {
				continue
			}
			select {
			case received <- msg:
			default:
			}
		}
	})

	client := &transport.Client{
		URL:         url,
		Token:       "test-token",
		WorkspaceID: "ws-1",
		DeviceID:    "dev-1",
	}
	ctx, cancel := context.WithCancel(context.Background())
	runDone := make(chan error, 1)
	go func() { runDone <- client.Run(ctx) }()
	t.Cleanup(func() {
		cancel()
		select {
		case <-runDone:
		case <-time.After(testTimeout):
			t.Errorf("client did not stop within %s", testTimeout)
		}
	})

	select {
	case <-firstDropped:
	case <-time.After(testTimeout):
		t.Fatal("timed out waiting for the server to drop the first connection")
	}

	// These messages are queued while the client is between connections (or
	// while its first connection is already reset). They must survive into the
	// next connection instead of being dropped.
	for _, id := range []string{"queued-1", "queued-2"} {
		if err := client.Send(context.Background(), map[string]any{"msg_id": id, "operation": "UPSERT"}); err != nil {
			t.Fatalf("Send(%s): %v", id, err)
		}
	}

	seen := map[string]bool{}
	eventually(t, "queued messages after reconnect", func() bool {
		for {
			select {
			case msg := <-received:
				if id, ok := msg["msg_id"].(string); ok {
					seen[id] = true
				}
			default:
				return seen["queued-1"] && seen["queued-2"]
			}
		}
	})
	if got := connections.Load(); got < 2 {
		t.Fatalf("connections = %d, want at least 2", got)
	}
}

func TestSendBlocksWhenQueueFull(t *testing.T) {
	var mu sync.Mutex
	got := make(map[float64]bool)

	_, url := newWSServer(t, func(conn *websocket.Conn, r *http.Request) {
		for {
			raw, err := readText(conn)
			if err != nil {
				return
			}
			msg, err := transport.Decode(raw)
			if err != nil {
				continue
			}
			if seq, ok := msg["seq"].(float64); ok {
				mu.Lock()
				got[seq] = true
				mu.Unlock()
			}
		}
	})

	client := &transport.Client{
		URL:         url,
		Token:       "test-token",
		WorkspaceID: "ws-1",
		DeviceID:    "dev-1",
	}

	for i := 0; i < transport.SendQueueSize; i++ {
		if err := client.Send(context.Background(), map[string]any{"seq": i}); err != nil {
			t.Fatalf("Send(%d): %v", i, err)
		}
	}

	sendDone := make(chan error, 1)
	go func() {
		sendDone <- client.Send(context.Background(), map[string]any{"seq": transport.SendQueueSize})
	}()

	select {
	case err := <-sendDone:
		t.Fatalf("Send returned while the queue was full: %v", err)
	case <-time.After(300 * time.Millisecond):
	}

	ctx, cancel := context.WithCancel(context.Background())
	runDone := make(chan error, 1)
	go func() { runDone <- client.Run(ctx) }()
	t.Cleanup(func() {
		cancel()
		select {
		case <-runDone:
		case <-time.After(testTimeout):
			t.Errorf("client did not stop within %s", testTimeout)
		}
	})

	select {
	case err := <-sendDone:
		if err != nil {
			t.Fatalf("blocked Send failed: %v", err)
		}
	case <-time.After(testTimeout):
		t.Fatal("blocked Send did not unblock after the queue drained")
	}

	eventually(t, "server to receive the message that was blocked", func() bool {
		mu.Lock()
		defer mu.Unlock()
		return got[float64(transport.SendQueueSize)]
	})
}

func TestSendUnblocksOnContextCancelWhenQueueFull(t *testing.T) {
	client := &transport.Client{
		URL:         "ws://unused.invalid",
		Token:       "test-token",
		WorkspaceID: "ws-1",
		DeviceID:    "dev-1",
	}

	// Fill the bounded queue without a running client so the next Send has to
	// block waiting for capacity.
	for i := 0; i < transport.SendQueueSize; i++ {
		if err := client.Send(context.Background(), map[string]any{"seq": i}); err != nil {
			t.Fatalf("Send(%d): %v", i, err)
		}
	}

	ctx, cancel := context.WithCancel(context.Background())
	sendDone := make(chan error, 1)
	go func() {
		sendDone <- client.Send(ctx, map[string]any{"seq": transport.SendQueueSize})
	}()

	// Give the blocked Send a moment to reach the queue-full select, then cancel.
	time.Sleep(50 * time.Millisecond)
	cancel()

	select {
	case err := <-sendDone:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("Send after cancel = %v, want context.Canceled", err)
		}
	case <-time.After(time.Second):
		t.Fatal("Send did not unblock within 1s after context cancellation")
	}
}
