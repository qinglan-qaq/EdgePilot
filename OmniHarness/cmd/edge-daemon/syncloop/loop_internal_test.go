package syncloop

import (
	"path/filepath"
	"testing"
	"time"

	"github.com/edgepilot/omniharness/edge-daemon/store"
)

type nopTransport struct{}

func (nopTransport) Send(map[string]any) error { return nil }

func TestPermanentErrorDropsSiblingFramesAndChunkBuffer(t *testing.T) {
	root := t.TempDir()
	local := filepath.Join(root, "local")
	st, err := store.Open(filepath.Join(root, "sync.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	loop, err := New(Config{
		WorkspaceID: "ws1",
		LocalDir:    local,
		Store:       st,
		Transport:   nopTransport{},
		AckTimeout:  time.Second,
	})
	if err != nil {
		t.Fatal(err)
	}

	eventID := "00000000-0000-4000-8000-000000000701"
	loop.mu.Lock()
	loop.sent["frame-1"] = &tracked{eventID: eventID, storeBacked: true}
	loop.sent["frame-2"] = &tracked{eventID: eventID, storeBacked: true}
	loop.sent["other"] = &tracked{eventID: "other-event", storeBacked: true}
	loop.mu.Unlock()
	loop.chunkMu.Lock()
	loop.chunks[eventID] = &chunkBuffer{path: "big.bin", chunks: map[int64][]byte{0: []byte("x")}}
	loop.chunkMu.Unlock()

	loop.handleError(map[string]any{
		"operation":  "ERROR",
		"code":       "sync_conflict",
		"message":    "stale base",
		"ack_msg_id": "frame-2",
		"event_id":   eventID,
		"retryable":  false,
	})

	loop.mu.Lock()
	remaining := len(loop.sent)
	_, otherStillTracked := loop.sent["other"]
	loop.mu.Unlock()
	if remaining != 1 || !otherStillTracked {
		t.Fatalf("sibling frames not cleared: remaining=%d other=%v", remaining, otherStillTracked)
	}
	loop.chunkMu.Lock()
	_, bufferStillThere := loop.chunks[eventID]
	loop.chunkMu.Unlock()
	if bufferStillThere {
		t.Fatal("chunk buffer for the rejected event was not dropped")
	}
}
