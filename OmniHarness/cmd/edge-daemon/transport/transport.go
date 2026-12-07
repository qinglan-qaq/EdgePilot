// Package transport implements the edge daemon's WebSocket transport.
//
// It provides the JSON frame codec from spec §7.1.1/§7.2.5 and a reconnecting
// client that authenticates with a Bearer token, sends HELLO on every
// connection, keeps a bounded send queue that survives disconnects, and runs
// the 30s ping / 60s pong heartbeat with a 10s write deadline and 70s read
// deadline.
package transport

import (
	"bytes"
	"context"
	cryptorand "crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	mathrand "math/rand"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/gorilla/websocket"
)

const (
	// MaxFrame is the largest accepted JSON frame, 8 MiB (spec §7.2.5).
	MaxFrame = 8 * 1024 * 1024

	// SendQueueSize is the bounded outbound queue capacity (spec §7.2.5).
	// Send blocks instead of dropping when the queue is full.
	SendQueueSize = 1024

	writeWait  = 10 * time.Second
	readWait   = 70 * time.Second
	pingPeriod = 30 * time.Second
	pongWait   = 60 * time.Second

	minBackoff = 500 * time.Millisecond
	maxBackoff = 30 * time.Second
)

// emptyManifestRoot is sha256(""), the manifest root of an empty manifest
// (spec §7.1.3).
const emptyManifestRoot = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

// Codec errors.
var (
	// ErrFrameTooLarge is returned for frames larger than MaxFrame in either
	// direction.
	ErrFrameTooLarge = errors.New("transport: frame exceeds 8 MiB")
	// ErrNotObject is returned when a frame is not a JSON object.
	ErrNotObject = errors.New("transport: frame is not a JSON object")
	// ErrClosed is returned by Send after Run has stopped.
	ErrClosed = errors.New("transport: client closed")
)

// Encode marshals msg as a JSON object and rejects frames over MaxFrame.
func Encode(msg map[string]any) ([]byte, error) {
	if msg == nil {
		return nil, ErrNotObject
	}
	raw, err := json.Marshal(msg)
	if err != nil {
		return nil, err
	}
	if len(raw) > MaxFrame {
		return nil, ErrFrameTooLarge
	}
	if len(raw) == 0 || raw[0] != '{' {
		return nil, ErrNotObject
	}
	return raw, nil
}

// Decode parses a JSON object frame and rejects frames over MaxFrame.
func Decode(raw []byte) (map[string]any, error) {
	if len(raw) > MaxFrame {
		return nil, ErrFrameTooLarge
	}
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || trimmed[0] != '{' {
		return nil, ErrNotObject
	}
	var msg map[string]any
	if err := json.Unmarshal(trimmed, &msg); err != nil {
		return nil, err
	}
	if msg == nil {
		return nil, ErrNotObject
	}
	return msg, nil
}

// Client is a reconnecting WebSocket client for one workspace.
//
// Configure the exported fields before calling Run; they are read without
// synchronization afterwards. Run must be called at most once and must not be
// run concurrently with itself. A Client must not be copied after first use.
type Client struct {
	// URL is the cloud WebSocket endpoint.
	URL string
	// Token is sent as "Authorization: Bearer <Token>".
	Token string
	// WorkspaceID and DeviceID populate the HELLO envelope.
	WorkspaceID string
	DeviceID    string
	// OnMessage receives decoded inbound object frames. It is called from the
	// reader goroutine with the ctx passed to Run and may block that connection;
	// keep it fast or hand off.
	OnMessage func(context.Context, map[string]any)
	// Hello returns the HELLO payload sent as the first frame of every
	// connection. It may return the real local revision and manifest; the
	// client fills in msg_id/workspace_id/device_id/timestamp.
	Hello func() (map[string]any, error)

	initOnce  sync.Once
	queue     chan []byte
	done      chan struct{}
	closeOnce sync.Once
}

func (c *Client) init() {
	c.initOnce.Do(func() {
		c.queue = make(chan []byte, SendQueueSize)
		c.done = make(chan struct{})
	})
}

// Send encodes msg and enqueues it for delivery, blocking while the bounded
// queue is full. Blocking ends when the queue has room, ctx is canceled, or the
// client is closed. The queue survives reconnects, so a message queued during a
// disconnect is written after the next successful connection. Send returns
// ctx.Err() when ctx is canceled and ErrClosed once Run has stopped.
func (c *Client) Send(ctx context.Context, msg map[string]any) error {
	if ctx == nil {
		ctx = context.Background()
	}
	raw, err := Encode(msg)
	if err != nil {
		return err
	}
	c.init()
	select {
	case <-c.done:
		return ErrClosed
	case <-ctx.Done():
		return ctx.Err()
	default:
	}
	select {
	case c.queue <- raw:
		return nil
	case <-c.done:
		return ErrClosed
	case <-ctx.Done():
		return ctx.Err()
	}
}

// Run connects, sends HELLO, and pumps queued messages until ctx is canceled.
// Connection failures are retried with exponential backoff from 500ms to 30s
// with ±20% jitter; the delay resets after every successful connect.
func (c *Client) Run(ctx context.Context) error {
	c.init()
	defer func() {
		c.closeOnce.Do(func() { close(c.done) })
	}()

	if ctx == nil {
		ctx = context.Background()
	}
	delay := minBackoff
	// inflight is the message handed to a connection that failed mid-write.
	// Keeping it outside the per-connection loop is what prevents a disconnect
	// from losing a message.
	var inflight []byte

	for {
		if err := ctx.Err(); err != nil {
			return err
		}
		conn, err := c.dial(ctx)
		if err != nil {
			if ctx.Err() != nil {
				return ctx.Err()
			}
			if !sleep(ctx, jitter(delay)) {
				return ctx.Err()
			}
			delay = nextBackoff(delay)
			continue
		}

		// A successful connection resets the backoff sequence.
		delay = minBackoff
		inflight, err = c.serve(ctx, conn, inflight)
		_ = conn.Close()
		if ctx.Err() != nil {
			return ctx.Err()
		}
		_ = err // the connection error is expected; reconnect rather than exit
		if !sleep(ctx, jitter(delay)) {
			return ctx.Err()
		}
		delay = nextBackoff(delay)
	}
}

func (c *Client) dial(ctx context.Context) (*websocket.Conn, error) {
	if strings.ContainsAny(c.Token, "\r\n") {
		return nil, errors.New("transport: token contains CR or LF")
	}
	header := http.Header{}
	header.Set("Authorization", "Bearer "+c.Token)
	dialer := websocket.Dialer{HandshakeTimeout: writeWait}
	conn, _, err := dialer.DialContext(ctx, c.URL, header)
	return conn, err
}

// serve runs one connection until it fails, returning any in-flight message so
// Run can retry it on the next connection. HELLO is always the first frame.
func (c *Client) serve(ctx context.Context, conn *websocket.Conn, inflight []byte) ([]byte, error) {
	conn.SetReadLimit(MaxFrame)
	_ = conn.SetReadDeadline(time.Now().Add(readWait))
	conn.SetPongHandler(func(string) error {
		return conn.SetReadDeadline(time.Now().Add(readWait))
	})

	stop := make(chan struct{})
	defer close(stop)
	go func() {
		select {
		case <-ctx.Done():
			_ = conn.Close()
		case <-stop:
		}
	}()

	readDone := make(chan struct{})
	var readErr error
	go func() {
		readErr = c.readPump(ctx, conn)
		close(readDone)
	}()
	// Joining the reader before returning means no OnMessage callback can still
	// be writing to the store when Run's caller closes it.
	defer func() {
		_ = conn.Close()
		<-readDone
	}()

	hello, err := c.helloFrame()
	if err != nil {
		return inflight, err
	}
	if err := c.writeFrame(conn, hello); err != nil {
		return inflight, err
	}

	ping := time.NewTicker(pingPeriod)
	defer ping.Stop()

	for {
		if inflight != nil {
			if err := c.writeFrame(conn, inflight); err != nil {
				return inflight, err
			}
			inflight = nil
			continue
		}

		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-readDone:
			if readErr == nil {
				readErr = errors.New("transport: connection closed")
			}
			return nil, readErr
		case <-ping.C:
			if err := conn.WriteControl(websocket.PingMessage, nil, time.Now().Add(writeWait)); err != nil {
				return nil, err
			}
			// A ping that is not answered within the pong window tears the
			// connection down so Run reconnects.
			_ = conn.SetReadDeadline(time.Now().Add(pongWait))
		case raw := <-c.queue:
			if err := c.writeFrame(conn, raw); err != nil {
				return raw, err
			}
		}
	}
}

func (c *Client) readPump(ctx context.Context, conn *websocket.Conn) error {
	for {
		_, raw, err := conn.ReadMessage()
		if err != nil {
			return err
		}
		_ = conn.SetReadDeadline(time.Now().Add(readWait))
		msg, err := Decode(raw)
		if err != nil {
			// A malformed inbound frame is not fatal for the connection.
			continue
		}
		if c.OnMessage != nil {
			c.OnMessage(ctx, msg)
		}
	}
}

func (c *Client) writeFrame(conn *websocket.Conn, raw []byte) error {
	_ = conn.SetWriteDeadline(time.Now().Add(writeWait))
	return conn.WriteMessage(websocket.TextMessage, raw)
}

func (c *Client) helloFrame() ([]byte, error) {
	id, err := newUUID()
	if err != nil {
		return nil, err
	}
	msg := map[string]any{
		"msg_id":        id,
		"workspace_id":  c.WorkspaceID,
		"device_id":     c.DeviceID,
		"revision":      uint64(0),
		"operation":     "HELLO",
		"manifest_root": emptyManifestRoot,
		"manifest":      []any{},
	}
	if c.Hello != nil {
		payload, err := c.Hello()
		if err != nil {
			return nil, err
		}
		for key, value := range payload {
			msg[key] = value
		}
	}
	// The envelope identity always belongs to this connection, never to a
	// caller-supplied map.
	msg["msg_id"] = id
	msg["workspace_id"] = c.WorkspaceID
	msg["device_id"] = c.DeviceID
	msg["timestamp"] = time.Now().UTC().Format(time.RFC3339)
	return Encode(msg)
}

// newUUID returns a random RFC 4122 version 4 UUID using crypto/rand.
func newUUID() (string, error) {
	var b [16]byte
	if _, err := cryptorand.Read(b[:]); err != nil {
		return "", err
	}
	b[6] = (b[6] & 0x0f) | 0x40
	b[8] = (b[8] & 0x3f) | 0x80
	return fmt.Sprintf("%x-%x-%x-%x-%x", b[0:4], b[4:6], b[6:8], b[8:10], b[10:16]), nil
}

func nextBackoff(current time.Duration) time.Duration {
	if current <= 0 {
		return minBackoff
	}
	next := current * 2
	if next > maxBackoff {
		return maxBackoff
	}
	return next
}

// jitter applies ±20% to d. math/rand's global source is safe for concurrent
// use and is randomly seeded in Go 1.22.
func jitter(d time.Duration) time.Duration {
	factor := 0.8 + mathrand.Float64()*0.4
	return time.Duration(float64(d) * factor)
}

// sleep waits for d or ctx cancellation; it reports whether the full delay
// elapsed.
func sleep(ctx context.Context, d time.Duration) bool {
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}
