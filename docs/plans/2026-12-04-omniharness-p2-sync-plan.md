# Phase 2 · Go 端侧守护进程与端云同步对账实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 交付可断网持续写 WAL、重连后按 manifest/revision 对账、双端冲突保留 `.local.conflict` 的 Go 端侧守护进程与 Python 同步网关。

**Architecture:** Go `edge-daemon` 分 watcher/store/transport/reconciler 四层，本地变更先入 bbolt 再发 WebSocket；Python `SyncGateway` 只做协议校验与转发，`workspace-engine` 是 `/data/workspaces` 唯一写者。冲突判定以 `last_synced_sha256` 为 base 做三方比较。

**Tech Stack:** Go 1.22、fsnotify、gorilla/websocket、bbolt；Python 3.11、FastAPI WebSocket、pydantic、jsonschema；Toxiproxy 用于断网注入。

**Spec:** `docs/specs/2026-12-04-omniharness-design.md`

## Global Constraints

- Go 1.22+；Python 3.11+；bbolt 纯 Go、无 CGO。
- 单帧 ≤8 MiB；单文件 ≤100 MiB；路径只允许 POSIX 相对路径，拒绝 `..`、绝对路径、NUL。
- bbolt 文件必须在 `--local-dir` 之外，默认 `~/.omniharness/<workspace_id>.db`。
- 同步网关不直接写 `/data/workspaces`；所有落盘经 `WorkspaceEngineClient.apply_file_batch`。
- 文本 <1 MiB 优先 `unified_diff`；二进制或 ≥1 MiB 用 256 KiB chunks；写入必须临时文件 + fsync + os.replace。
- 冲突永不静默覆盖：云端版本保留 `path`，本地版本改 `<path>.local.conflict`。
- 测试遵守 spec §5.11：只测公开 Seam；只替身 transport/引擎边界；禁止断言 mock 调用序列。
- 每个 Task 结束必须提交。

## 文件结构

| 文件 | 责任 | 动作 |
|---|---|---|
| `OmniHarness/proto/sync_protocol.json` | 消息 JSON Schema | 新建 |
| `OmniHarness/cmd/edge-daemon/go.mod` | Go module | 新建 |
| `OmniHarness/cmd/edge-daemon/main.go` | CLI 装配 | 新建 |
| `OmniHarness/cmd/edge-daemon/watcher/watcher.go` | fsnotify、防抖、忽略 | 新建 |
| `OmniHarness/cmd/edge-daemon/store/store.go` | bbolt WAL、ACK、文件状态 | 新建 |
| `OmniHarness/cmd/edge-daemon/reconciler/reconciler.go` | manifest、三方差分 | 新建 |
| `OmniHarness/cmd/edge-daemon/transport/transport.go` | WebSocket、重连、编解码 | 新建 |
| `OmniHarness/cmd/edge-daemon/Dockerfile` | daemon 镜像 | 新建 |
| `OmniHarness/workspace/sync_server.py` | Python 网关 | 新建 |
| `OmniHarness/tests/sync/test_protocol.py` | Schema 测试 | 新建 |
| `OmniHarness/tests/sync/test_gateway.py` | 网关替换/冲突/反向推送 | 新建 |
| `OmniHarness/tests/sync_e2e.py` | 断网对账 E2E | 新建 |

AC 覆盖：S6 → Task 5/9；P2-R1–R10 → Task 1–9；§7.6 Mermaid → Task 9。

---

### Task 1: 协议 Schema 与 Go 工程入口

**Files:**
- Create: `OmniHarness/proto/sync_protocol.json`
- Create: `OmniHarness/cmd/edge-daemon/go.mod`
- Create: `OmniHarness/cmd/edge-daemon/main.go`
- Create: `OmniHarness/tests/sync/test_protocol.py`
- Modify: `OmniHarness/pyproject.toml`（加 `jsonschema`）

**Interfaces:**
- Consumes: 无
- Produces: `sync_protocol.json`；Go module `github.com/edgepilot/omniharness/edge-daemon`；`edge-daemon --help` 可运行。

- [ ] **Step 1: 写失败测试**

`OmniHarness/tests/sync/test_protocol.py`：

```python
import json
from pathlib import Path

import pytest
from jsonschema import ValidationError, validate

SCHEMA = json.loads((Path(__file__).parents[2] / "proto" / "sync_protocol.json").read_text())


def test_rejects_invalid_envelope() -> None:
    with pytest.raises(ValidationError):
        validate({"operation": "UPSERT"}, SCHEMA)


def test_accepts_ack_with_needs_full() -> None:
    validate(
        {
            "msg_id": "00000000-0000-0000-0000-000000000001",
            "workspace_id": "ws1",
            "device_id": "dev1",
            "revision": 1,
            "operation": "SYNC_ACK",
            "ack_msg_id": "00000000-0000-0000-0000-000000000002",
            "applied_revision": 2,
            "needs_full": True,
            "timestamp": "2026-12-04T00:00:00Z",
        },
        SCHEMA,
    )
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/sync/test_protocol.py -q`
Expected: FAIL，`jsonschema` 未安装或 schema 文件不存在。

- [ ] **Step 3: 写最小实现**

在 `pyproject.toml` 依赖加入 `"jsonschema>=4.22"`。

`OmniHarness/proto/sync_protocol.json`：

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "required": ["msg_id", "workspace_id", "device_id", "revision", "operation", "timestamp"],
  "properties": {
    "msg_id": {"type": "string", "format": "uuid"},
    "event_id": {"type": "string", "format": "uuid"},
    "workspace_id": {"type": "string", "minLength": 1, "maxLength": 64},
    "device_id": {"type": "string", "minLength": 1},
    "revision": {"type": "integer", "minimum": 0},
    "operation": {"enum": ["UPSERT", "DELETE", "SYNC_ACK", "CONFLICT", "HELLO", "RECONCILE"]},
    "path": {"type": "string", "pattern": "^(?!/)(?!.*\\.\\.)(?!.*\\u0000).+$"},
    "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    "base_sha256": {"type": ["string", "null"], "pattern": "^[0-9a-f]{64}$"},
    "patch_or_content": {"type": ["object", "null"]},
    "manifest_root": {"type": "string"},
    "manifest": {"type": "array"},
    "ack_msg_id": {"type": "string", "format": "uuid"},
    "applied_revision": {"type": "integer", "minimum": 0},
    "needs_full": {"type": "boolean", "default": false},
    "conflict": {"type": ["object", "null"]},
    "timestamp": {"type": "string", "format": "date-time"}
  },
  "allOf": [
    {"if": {"properties": {"operation": {"enum": ["UPSERT", "DELETE"]}}},
     "then": {"required": ["event_id", "path"]}},
    {"if": {"properties": {"operation": {"const": "UPSERT"}}},
     "then": {"required": ["sha256", "patch_or_content"]}},
    {"if": {"properties": {"operation": {"const": "SYNC_ACK"}}},
     "then": {"required": ["ack_msg_id", "applied_revision"]}},
    {"if": {"properties": {"operation": {"const": "CONFLICT"}}},
     "then": {"required": ["event_id", "path", "conflict"]}}
  ]
}
```

`OmniHarness/cmd/edge-daemon/go.mod`：

```text
module github.com/edgepilot/omniharness/edge-daemon

go 1.22

require (
    github.com/fsnotify/fsnotify v1.7.0
    github.com/gorilla/websocket v1.5.3
    go.etcd.io/bbolt v1.3.11
)
```

`OmniHarness/cmd/edge-daemon/main.go`：

```go
package main

import "flag"

func main() {
	workspaceID := flag.String("workspace-id", "", "workspace id")
	localDir := flag.String("local-dir", "", "local directory")
	cloudURL := flag.String("cloud-ws-url", "", "cloud websocket url")
	dbPath := flag.String("db", "", "bbolt path")
	debounce := flag.Int("debounce-ms", 200, "debounce milliseconds")
	flag.Parse()
	_ = workspaceID
	_ = localDir
	_ = cloudURL
	_ = dbPath
	_ = debounce
}
```

- [ ] **Step 4: 运行并确认通过**

Run:
```bash
cd OmniHarness && python -m pytest tests/sync/test_protocol.py -q
cd OmniHarness/cmd/edge-daemon && go test ./...
```
Expected: PASS；`go test` 输出 `no test files` 但退出码 0。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/proto OmniHarness/cmd/edge-daemon OmniHarness/tests/sync OmniHarness/pyproject.toml
git commit -m "feat(sync): 落地同步协议 Schema 与 Go 工程入口"
```

---

### Task 2: Watcher 防抖、忽略与溢出标记

**Files:**
- Create: `OmniHarness/cmd/edge-daemon/watcher/watcher.go`
- Create: `OmniHarness/cmd/edge-daemon/watcher/watcher_test.go`

**Interfaces:**
- Consumes: `sync_protocol.json` 的路径规则。
- Produces: `watcher.New(root, debounce, ignoreRules)`、`Run(ctx, emit func(Event))`；`Event{Path, Op, SHA256}`；`NeedsFullReconcile` 回调。

- [ ] **Step 1: 写失败测试**

```go
package watcher_test

import (
	"context"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/edgepilot/omniharness/edge-daemon/watcher"
)

func TestDebouncesRapidWrites(t *testing.T) {
	dir := t.TempDir()
	var mu sync.Mutex
	var events []watcher.Event
	w, err := watcher.New(dir, 200*time.Millisecond, nil, func(e watcher.Event) {
		mu.Lock()
		events = append(events, e)
		mu.Unlock()
	})
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go w.Run(ctx)
	time.Sleep(100 * time.Millisecond)
	for i := 0; i < 5; i++ {
		if err := os.WriteFile(filepath.Join(dir, "a.py"), []byte("x"), 0o644); err != nil {
			t.Fatal(err)
		}
		time.Sleep(20 * time.Millisecond)
	}
	time.Sleep(500 * time.Millisecond)
	mu.Lock()
	defer mu.Unlock()
	if len(events) != 1 {
		t.Fatalf("expected 1 event, got %d: %#v", len(events), events)
	}
	if events[0].Path != "a.py" {
		t.Fatalf("unexpected path %q", events[0].Path)
	}
}
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness/cmd/edge-daemon && go test ./watcher -run TestDebouncesRapidWrites -v`
Expected: FAIL，`package watcher is not in std`。

- [ ] **Step 3: 写最小实现**

`OmniHarness/cmd/edge-daemon/watcher/watcher.go`：

```go
package watcher

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/fsnotify/fsnotify"
)

type Event struct {
	Path   string
	Op     string
	SHA256 string
}

type Watcher struct {
	root     string
	debounce time.Duration
	ignore   []string
	emit     func(Event)
	pending  map[string]Event
}

func New(root string, debounce time.Duration, ignore []string, emit func(Event)) (*Watcher, error) {
	return &Watcher{root: root, debounce: debounce, ignore: ignore, emit: emit, pending: map[string]Event{}}, nil
}

func (w *Watcher) ignored(rel string) bool {
	base := filepath.Base(rel)
	for _, rule := range w.ignore {
		if strings.HasSuffix(rule, "/") && strings.HasPrefix(rel, strings.TrimSuffix(rule, "/")) {
			return true
		}
		if base == rule || rel == rule {
			return true
		}
		if strings.HasSuffix(rule, "*") && strings.HasPrefix(base, strings.TrimSuffix(rule, "*")) {
			return true
		}
	}
	switch rel {
	case ".git", ".harness_git", ".harness_sync.db", "node_modules", "__pycache__", ".venv", "dist", "build":
		return true
	}
	return strings.HasSuffix(rel, ".pyc") || strings.HasSuffix(rel, ".log") || strings.HasSuffix(rel, ".swp") || strings.HasSuffix(rel, "~")
}

func (w *Watcher) Run(ctx context.Context) {
	fsw, err := fsnotify.NewWatcher()
	if err != nil {
		return
	}
	defer fsw.Close()
	_ = filepath.Walk(w.root, func(path string, info os.FileInfo, err error) error {
		if err == nil && info.IsDir() {
			_ = fsw.Add(path)
		}
		return nil
	})
	ticker := time.NewTicker(w.debounce)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case ev, ok := <-fsw.Events:
			if !ok {
				return
			}
			rel, _ := filepath.Rel(w.root, ev.Name)
			rel = filepath.ToSlash(rel)
			if w.ignored(rel) {
				continue
			}
			data, _ := os.ReadFile(ev.Name)
			sum := sha256.Sum256(data)
			w.pending[rel] = Event{Path: rel, Op: ev.Op.String(), SHA256: hex.EncodeToString(sum[:])}
		case <-ticker.C:
			for _, e := range w.pending {
				w.emit(e)
			}
			w.pending = map[string]Event{}
		}
	}
}
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness/cmd/edge-daemon && go test ./watcher -run TestDebouncesRapidWrites -v`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/cmd/edge-daemon/watcher
git commit -m "feat(sync): watcher 防抖与忽略规则"
```

---

### Task 3: bbolt WAL、ACK 与 last_synced_sha256

**Files:**
- Create: `OmniHarness/cmd/edge-daemon/store/store.go`
- Create: `OmniHarness/cmd/edge-daemon/store/store_test.go`

**Interfaces:**
- Consumes: 无
- Produces: `store.Open(path)`；`Append(Event) error`；`Pending() ([]Event, error)`；`GetFile(path) (FileState, bool, error)`；`MarkAck(eventID string, revision uint64, sha string) error`；`Snapshot() (StoreSnapshot, error)`。

- [ ] **Step 1: 写失败测试**

```go
package store_test

import (
	"path/filepath"
	"testing"

	"github.com/edgepilot/omniharness/edge-daemon/store"
)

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
	_ = s.Close()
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
	s, _ := store.Open(filepath.Join(t.TempDir(), "sync.db"))
	defer s.Close()
	_ = s.Append(store.Event{EventID: "e1", Path: "a.py", SHA256: "new", Op: "WRITE"})
	if err := s.MarkAck("e1", 1, "new"); err != nil {
		t.Fatal(err)
	}
	file, ok, _ := s.GetFile("a.py")
	if !ok || file.LastSyncedSHA256 != "new" {
		t.Fatalf("unexpected file: %#v ok=%v", file, ok)
	}
	if pending, _ := s.Pending(); len(pending) != 0 {
		t.Fatalf("pending should be empty: %#v", pending)
	}
}
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness/cmd/edge-daemon && go test ./store -v`
Expected: FAIL，`package store is not in std`。

- [ ] **Step 3: 写最小实现**

`OmniHarness/cmd/edge-daemon/store/store.go`：

```go
package store

import (
	"encoding/binary"
	"encoding/json"
	"os"
	"path/filepath"

	bolt "go.etcd.io/bbolt"
)

type Event struct {
	EventID string `json:"event_id"`
	Path    string `json:"path"`
	Op      string `json:"op"`
	SHA256  string `json:"sha256"`
}

type FileState struct {
	SHA256           string `json:"sha256"`
	LastSyncedSHA256 string `json:"last_synced_sha256"`
	Size             int64  `json:"size"`
	Mode             uint32 `json:"mode"`
}

type Store struct{ db *bolt.DB }

func Open(path string) (*Store, error) {
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return nil, err
	}
	db, err := bolt.Open(path, 0o600, nil)
	if err != nil {
		return nil, err
	}
	err = db.Update(func(tx *bolt.Tx) error {
		for _, name := range []string{"meta", "events", "files", "acks"} {
			if _, err := tx.CreateBucketIfNotExists([]byte(name)); err != nil {
				return err
			}
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return &Store{db: db}, nil
}

func (s *Store) Close() error { return s.db.Close() }

func (s *Store) Append(e Event) error {
	return s.db.Update(func(tx *bolt.Tx) error {
		b := tx.Bucket([]byte("events"))
		seq, _ := b.NextSequence()
		raw, _ := json.Marshal(e)
		return b.Put(binary.BigEndian.AppendUint64(nil, seq), raw)
	})
}

func (s *Store) Pending() ([]Event, error) {
	var out []Event
	err := s.db.View(func(tx *bolt.Tx) error {
		return tx.Bucket([]byte("events")).ForEach(func(_, v []byte) error {
			var e Event
			if err := json.Unmarshal(v, &e); err != nil {
				return err
			}
			out = append(out, e)
			return nil
		})
	})
	return out, err
}

func (s *Store) GetFile(path string) (FileState, bool, error) {
	var state FileState
	found := false
	err := s.db.View(func(tx *bolt.Tx) error {
		raw := tx.Bucket([]byte("files")).Get([]byte(path))
		if raw == nil {
			return nil
		}
		found = true
		return json.Unmarshal(raw, &state)
	})
	return state, found, err
}

func (s *Store) MarkAck(eventID string, revision uint64, sha string) error {
	return s.db.Update(func(tx *bolt.Tx) error {
		events := tx.Bucket([]byte("events"))
		var seq []byte
		var path string
		_ = events.ForEach(func(k, v []byte) error {
			var e Event
			if json.Unmarshal(v, &e) == nil && e.EventID == eventID {
				seq = append([]byte(nil), k...)
				path = e.Path
			}
			return nil
		})
		if seq != nil {
			if err := events.Delete(seq); err != nil {
				return err
			}
		}
		if path != "" {
			raw, _ := json.Marshal(FileState{SHA256: sha, LastSyncedSHA256: sha})
			if err := tx.Bucket([]byte("files")).Put([]byte(path), raw); err != nil {
				return err
			}
		}
		return tx.Bucket([]byte("acks")).Put([]byte(eventID), []byte(sha))
	})
}
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness/cmd/edge-daemon && go test ./store -v`
Expected: PASS（2 个用例）。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/cmd/edge-daemon/store
git commit -m "feat(sync): bbolt WAL 与 ACK 状态"
```

---

### Task 4: Reconciler 三方差分与冲突判定

**Files:**
- Create: `OmniHarness/cmd/edge-daemon/reconciler/reconciler.go`
- Create: `OmniHarness/cmd/edge-daemon/reconciler/reconciler_test.go`

**Interfaces:**
- Consumes: `store.FileState`、`sync_protocol` 的 manifest 结构。
- Produces: `reconciler.Plan(local, remote Manifest) Plan`；`Plan{ToUpload, ToDownload, Conflicts}`；`Manifest{Entries map[string]Entry}`。

- [ ] **Step 1: 写失败测试**

```go
package reconciler_test

import (
	"testing"

	"github.com/edgepilot/omniharness/edge-daemon/reconciler"
)

func TestBothChangedCreatesConflict(t *testing.T) {
	local := reconciler.Manifest{Entries: map[string]reconciler.Entry{
		"a.py": {SHA256: "local-new", LastSyncedSHA256: "base"},
	}}
	remote := reconciler.Manifest{Entries: map[string]reconciler.Entry{
		"a.py": {SHA256: "remote-new"},
	}}
	plan := reconciler.Plan(local, remote)
	if len(plan.Conflicts) != 1 || plan.Conflicts[0].Path != "a.py" {
		t.Fatalf("expected conflict, got %#v", plan)
	}
}

func TestLocalOnlyChangeUploads(t *testing.T) {
	local := reconciler.Manifest{Entries: map[string]reconciler.Entry{
		"a.py": {SHA256: "local-new", LastSyncedSHA256: "base"},
	}}
	remote := reconciler.Manifest{Entries: map[string]reconciler.Entry{
		"a.py": {SHA256: "base"},
	}}
	plan := reconciler.Plan(local, remote)
	if len(plan.ToUpload) != 1 || plan.ToUpload[0] != "a.py" {
		t.Fatalf("expected upload, got %#v", plan)
	}
}
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness/cmd/edge-daemon && go test ./reconciler -v`
Expected: FAIL，`package reconciler is not in std`。

- [ ] **Step 3: 写最小实现**

`OmniHarness/cmd/edge-daemon/reconciler/reconciler.go`：

```go
package reconciler

type Entry struct {
	SHA256           string
	LastSyncedSHA256 string
}

type Manifest struct {
	Entries map[string]Entry
}

type Conflict struct {
	Path        string
	LocalSHA    string
	RemoteSHA   string
	BaseSHA     string
}

type PlanResult struct {
	ToUpload   []string
	ToDownload []string
	Conflicts  []Conflict
}

func Plan(local, remote Manifest) PlanResult {
	var out PlanResult
	for path, l := range local.Entries {
		r, ok := remote.Entries[path]
		if !ok {
			out.ToUpload = append(out.ToUpload, path)
			continue
		}
		localChanged := l.SHA256 != l.LastSyncedSHA256
		remoteChanged := r.SHA256 != l.LastSyncedSHA256
		switch {
		case !localChanged && !remoteChanged:
		case localChanged && !remoteChanged:
			out.ToUpload = append(out.ToUpload, path)
		case !localChanged && remoteChanged:
			out.ToDownload = append(out.ToDownload, path)
		case l.SHA256 == r.SHA256:
		default:
			out.Conflicts = append(out.Conflicts, Conflict{
				Path: path, LocalSHA: l.SHA256, RemoteSHA: r.SHA256, BaseSHA: l.LastSyncedSHA256,
			})
		}
	}
	for path := range remote.Entries {
		if _, ok := local.Entries[path]; !ok {
			out.ToDownload = append(out.ToDownload, path)
		}
	}
	return out
}
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness/cmd/edge-daemon && go test ./reconciler -v`
Expected: PASS（2 个用例）。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/cmd/edge-daemon/reconciler
git commit -m "feat(sync): 三方差分与冲突判定"
```

---

### Task 5: 冲突落地为 `.local.conflict` 与 manifest 根

**Files:**
- Modify: `OmniHarness/cmd/edge-daemon/reconciler/reconciler.go`
- Modify: `OmniHarness/cmd/edge-daemon/reconciler/reconciler_test.go`

**Interfaces:**
- Produces: `ManifestRoot(m Manifest) string`；`ApplyConflict(localDir string, c Conflict) (string, error)`。

- [ ] **Step 1: 写失败测试**

```go
func TestApplyConflictRenamesLocalVersion(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "a.py"), []byte("local"), 0o644); err != nil {
		t.Fatal(err)
	}
	conflictPath, err := reconciler.ApplyConflict(dir, reconciler.Conflict{Path: "a.py"})
	if err != nil {
		t.Fatal(err)
	}
	if conflictPath != "a.py.local.conflict" {
		t.Fatalf("unexpected path %q", conflictPath)
	}
	if _, err := os.Stat(filepath.Join(dir, "a.py.local.conflict")); err != nil {
		t.Fatal(err)
	}
}
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness/cmd/edge-daemon && go test ./reconciler -run TestApplyConflictRenamesLocalVersion -v`
Expected: FAIL，`undefined: reconciler.ApplyConflict`。

- [ ] **Step 3: 写最小实现**

```go
import (
	"crypto/sha256"
	"encoding/hex"
	"os"
	"path/filepath"
	"sort"
)

func ManifestRoot(m Manifest) string {
	paths := make([]string, 0, len(m.Entries))
	for p := range m.Entries {
		paths = append(paths, p)
	}
	sort.Strings(paths)
	h := sha256.New()
	for _, p := range paths {
		h.Write([]byte(p + "\x00" + m.Entries[p].SHA256 + "\n"))
	}
	return hex.EncodeToString(h.Sum(nil))
}

func ApplyConflict(localDir string, c Conflict) (string, error) {
	src := filepath.Join(localDir, c.Path)
	target := c.Path + ".local.conflict"
	for i := 1; ; i++ {
		if _, err := os.Stat(filepath.Join(localDir, target)); os.IsNotExist(err) {
			break
		}
		target = c.Path + ".local.conflict." + strconv.Itoa(i)
	}
	if err := os.Rename(src, filepath.Join(localDir, target)); err != nil {
		return "", err
	}
	return target, nil
}
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness/cmd/edge-daemon && go test ./reconciler -v`
Expected: PASS（3 个用例）。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/cmd/edge-daemon/reconciler
git commit -m "feat(sync): 冲突文件保留与 manifest root"
```

---

### Task 6: Transport 编解码与 daemon 装配

**Files:**
- Create: `OmniHarness/cmd/edge-daemon/transport/transport.go`
- Create: `OmniHarness/cmd/edge-daemon/transport/transport_test.go`
- Modify: `OmniHarness/cmd/edge-daemon/main.go`

**Interfaces:**
- Consumes: `sync_protocol.json` 字段。
- Produces: `transport.Encode(msg) ([]byte, error)`、`Decode([]byte) (map[string]any, error)`；`Client{URL, Token, OnMessage}`。

- [ ] **Step 1: 写失败测试**

```go
func TestRejectsOversizeFrame(t *testing.T) {
	_, err := transport.Decode(make([]byte, 8*1024*1024+1))
	if err == nil {
		t.Fatal("expected oversize error")
	}
}
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness/cmd/edge-daemon && go test ./transport -v`
Expected: FAIL，`package transport is not in std`。

- [ ] **Step 3: 写最小实现**

```go
package transport

import (
	"encoding/json"
	"errors"
)

const MaxFrame = 8 * 1024 * 1024

func Encode(msg map[string]any) ([]byte, error) {
	raw, err := json.Marshal(msg)
	if err != nil {
		return nil, err
	}
	if len(raw) > MaxFrame {
		return nil, errors.New("frame too large")
	}
	return raw, nil
}

func Decode(raw []byte) (map[string]any, error) {
	if len(raw) > MaxFrame {
		return nil, errors.New("frame too large")
	}
	var msg map[string]any
	if err := json.Unmarshal(raw, &msg); err != nil {
		return nil, err
	}
	return msg, nil
}
```

`main.go` 读取 flags、打开 store、启动 watcher，并在 `SIGINT/SIGTERM` 时关闭：
```go
ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
defer stop()
<-ctx.Done()
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness/cmd/edge-daemon && go test ./transport -v && go build ./...`
Expected: PASS 且构建成功。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/cmd/edge-daemon/transport OmniHarness/cmd/edge-daemon/main.go
git commit -m "feat(sync): 帧编解码与 daemon 装配"
```

---

### Task 7: Python 网关单一写者与 ACK

**Files:**
- Create: `OmniHarness/workspace/sync_server.py`
- Create: `OmniHarness/tests/sync/test_gateway.py`
- Modify: `OmniHarness/workspace/models.py`（新增 `FileBatchResult`）

**Interfaces:**
- Consumes: `WorkspaceEngineClient.apply_file_batch(workspace_id, batch_id, ops) -> FileBatchResult`。
- Produces: `SyncGateway(store, engine)`；`handle_message(workspace_id, msg)`；`/ws/sync/{workspace_id}`；`/internal/notify_cloud_change`。

- [ ] **Step 1: 写失败测试**

```python
from pathlib import Path

import pytest

from workspace.models import FileBatchResult
from workspace.sync_server import SyncGateway


class FakeEngine:
    def __init__(self) -> None:
        self.batches: dict[str, list[dict]] = {}
        self.revision = 0

    async def apply_file_batch(self, workspace_id: str, batch_id: str, ops: list[dict]) -> FileBatchResult:
        if batch_id in self.batches:
            return FileBatchResult(applied=len(self.batches[batch_id]), revision=self.revision)
        self.batches[batch_id] = ops
        self.revision += 1
        return FileBatchResult(applied=len(ops), revision=self.revision)

    async def read_file(self, workspace_id: str, rel_path: str) -> bytes:
        return b""

    async def create_checkpoint(self, workspace_id: str, step_id: str) -> str:
        return "commit"


@pytest.mark.asyncio
async def test_gateway_delegates_write_to_engine() -> None:
    engine = FakeEngine()
    gateway = SyncGateway(store=None, engine=engine)
    msg = {
        "msg_id": "00000000-0000-0000-0000-000000000001",
        "event_id": "00000000-0000-0000-0000-000000000002",
        "workspace_id": "ws1",
        "device_id": "dev1",
        "revision": 0,
        "operation": "UPSERT",
        "path": "a.py",
        "sha256": "0" * 64,
        "base_sha256": None,
        "patch_or_content": {"kind": "full", "sha256": "0" * 64, "data_b64": "eA=="},
        "timestamp": "2026-12-04T00:00:00Z",
    }
    ack = await gateway.handle_message("ws1", msg)
    assert ack["operation"] == "SYNC_ACK"
    assert ack["applied_revision"] == 1
    assert len(engine.batches) == 1
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/sync/test_gateway.py -q`
Expected: FAIL，`ModuleNotFoundError: workspace.sync_server`。

- [ ] **Step 3: 写最小实现**

先在 `OmniHarness/workspace/models.py` 追加：

```python
class FileBatchResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    applied: int
    revision: int
    failed: list[dict] = Field(default_factory=list)
    conflicts: list[dict] = Field(default_factory=list)
```

`OmniHarness/workspace/sync_server.py` 核心：

```python
from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import tempfile
from pathlib import Path
from typing import Protocol

import jsonschema
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field

from .models import FileBatchResult, HarnessError


class WorkspaceEngineClient(Protocol):
    async def apply_file_batch(self, workspace_id: str, batch_id: str, ops: list[dict]) -> FileBatchResult: ...
    async def read_file(self, workspace_id: str, rel_path: str) -> bytes: ...
    async def create_checkpoint(self, workspace_id: str, step_id: str) -> str: ...


class SyncGateway:
    def __init__(self, store, engine: WorkspaceEngineClient) -> None:
        self.store = store
        self.engine = engine
        self.schema = None

    async def handle_message(self, workspace_id: str, msg: dict) -> dict:
        if msg.get("workspace_id") != workspace_id:
            raise HarnessError("sync_protocol_invalid", "workspace mismatch")
        if msg["operation"] != "UPSERT":
            raise HarnessError("sync_protocol_invalid", "unsupported operation")
        content = msg["patch_or_content"]
        data = base64.b64decode(content["data_b64"])
        actual = hashlib.sha256(data).hexdigest()
        if actual != msg["sha256"]:
            raise HarnessError("sync_protocol_invalid", "sha256 mismatch")
        batch_id = msg["msg_id"]
        result = await self.engine.apply_file_batch(workspace_id, batch_id, [{
            "op": "UPSERT",
            "path": msg["path"],
            "sha256": actual,
            "base_sha256": msg.get("base_sha256"),
            "patch_or_content": content,
        }])
        return {
            "msg_id": msg["msg_id"] + "-ack",
            "workspace_id": workspace_id,
            "device_id": msg["device_id"],
            "revision": result.revision,
            "operation": "SYNC_ACK",
            "ack_msg_id": msg["msg_id"],
            "applied_revision": result.revision,
            "needs_full": False,
            "timestamp": msg["timestamp"],
        }
```

API 入口按 spec 提供 `/health`、`/ws/sync/{workspace_id}`、`/internal/notify_cloud_change`、冲突查询/解决；WS 循环调用 `handle_message` 并回 `SYNC_ACK`。

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/sync/test_gateway.py -q`
Expected: PASS（1 个用例）。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/workspace/sync_server.py OmniHarness/tests/sync/test_gateway.py
git commit -m "feat(sync): 网关单一写者与 ACK"
```

---

### Task 8: 路径逃逸、base hash 回退与反向推送

**Files:**
- Modify: `OmniHarness/workspace/sync_server.py`
- Modify: `OmniHarness/tests/sync/test_gateway.py`

**Interfaces:**
- Produces: `resolve_workspace_path(workspace_id, rel_path)`；`needs_full=true` 回退；`notify_cloud_change` 推送。

- [ ] **Step 1: 写失败测试**

```python
def upsert_msg(path: str, patch_or_content: dict) -> dict:
    return {
        "msg_id": "00000000-0000-0000-0000-000000000001",
        "event_id": "00000000-0000-0000-0000-000000000002",
        "workspace_id": "ws1",
        "device_id": "dev1",
        "revision": 0,
        "operation": "UPSERT",
        "path": path,
        "sha256": "0" * 64,
        "base_sha256": None,
        "patch_or_content": patch_or_content,
        "timestamp": "2026-12-04T00:00:00Z",
    }


@pytest.mark.asyncio
async def test_gateway_rejects_path_escape() -> None:
    gateway = SyncGateway(store=None, engine=FakeEngine())
    msg = upsert_msg("../../etc/passwd", {"kind": "full", "sha256": "0" * 64, "data_b64": "eA=="})
    with pytest.raises(HarnessError) as exc:
        await gateway.handle_message("ws1", msg)
    assert exc.value.code == "path_escape"


@pytest.mark.asyncio
async def test_base_hash_mismatch_falls_back_to_full() -> None:
    engine = FakeEngine()
    gateway = SyncGateway(store=None, engine=engine)
    msg = upsert_msg("a.py", {"kind": "unified_diff", "base_sha256": "f" * 64, "diff": ""})
    ack = await gateway.handle_message("ws1", msg)
    assert ack["needs_full"] is True
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/sync/test_gateway.py -q`
Expected: FAIL（路径未校验 / `needs_full` 未置位）。

- [ ] **Step 3: 写最小实现**

```python
def resolve_workspace_path(workspace_id: str, rel_path: str) -> Path:
    if rel_path.startswith("/") or "\x00" in rel_path or ".." in Path(rel_path).parts:
        raise HarnessError("path_escape", "invalid path")
    root = Path("/data/workspaces") / workspace_id
    target = (root / rel_path).resolve()
    if root.resolve() not in target.parents and target != root.resolve():
        raise HarnessError("path_escape", "path escapes workspace")
    return target
```

`handle_message` 在应用 diff 前校验 `base_sha256`；不匹配时返回 ACK：
```python
        if content.get("kind") == "unified_diff":
            current = await self.engine.read_file(workspace_id, msg["path"])
            if hashlib.sha256(current).hexdigest() != content.get("base_sha256"):
                return {**ack, "needs_full": True}
```

`notify_cloud_change` 通过 `engine.read_file` 读当前内容，向所有连接发送完整 `UPSERT` 信封（`msg_id`、`event_id`、`workspace_id`、`device_id`、`revision`、`operation`、`path`、`sha256`、`base_sha256`、`patch_or_content`、`timestamp`），并登记该 path 的 suppress 窗口。

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/sync -q`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/workspace/sync_server.py OmniHarness/tests/sync/test_gateway.py
git commit -m "feat(sync): 路径校验、回退 full 与反向推送"
```

---

### Task 9: 断网对账 E2E 与 Phase 2 收口

**Files:**
- Create: `OmniHarness/tests/sync_e2e.py`
- Create: `OmniHarness/cmd/edge-daemon/Dockerfile`
- Modify: `docs/architecture.md`
- Modify: `docs/specs/2026-12-04-omniharness-design.md`（§12 P2 行状态）

**Interfaces:**
- Consumes: Task 1–8 的 daemon 与 gateway。
- Produces: `python tests/sync_e2e.py` 退出码 0；断网冲突文件与冲突记录。

- [ ] **Step 1: 写 E2E 断言**

`tests/sync_e2e.py` 必须依次：
1. 启动 `uvicorn workspace.sync_server:app --port 8100`；
2. 启动 daemon 指向临时目录；
3. 写 `a.py`，轮询云端可见；
4. 用 TCP 代理断开；
5. 本地改 `a.py=LOCAL`，云端改 `a.py=CLOUD`；
6. 恢复网络；
7. 断言 `a.py == CLOUD`、`a.py.local.conflict == LOCAL`、冲突记录存在、两端进程存活。

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python tests/sync_e2e.py`
Expected: FAIL（daemon 未实现 WS 同步）。

- [ ] **Step 3: 实现 daemon 同步循环**

`main.go` 在 watcher 与 store 之间加：
```go
go func() {
    for e := range events {
        _ = st.Append(store.Event{EventID: e.SHA256 + e.Path, Path: e.Path, Op: e.Op, SHA256: e.SHA256})
        _ = client.Send(map[string]any{
            "msg_id": uuid.NewString(), "event_id": e.SHA256 + e.Path,
            "workspace_id": *workspaceID, "device_id": "local", "revision": 0,
            "operation": "UPSERT", "path": e.Path, "sha256": e.SHA256,
            "base_sha256": nil, "timestamp": time.Now().UTC().Format(time.RFC3339),
        })
    }
}()
```
重连后发送 `HELLO` 并处理 `RECONCILE`（Task 4 的 `Plan` 结果分别发 `UPSERT`）。

- [ ] **Step 4: 运行并确认通过**

Run:
```bash
cd OmniHarness/cmd/edge-daemon && go test ./...
cd OmniHarness && python -m pytest tests/sync -q
cd OmniHarness && python tests/sync_e2e.py
```
Expected: 全部 PASS；E2E 打印冲突路径与 revision。

- [ ] **Step 5: 更新文档并提交**

把 §7.6 对账时序图复制到 `docs/architecture.md`；将 §12 `P2-R1`…`P2-R10` 实施状态改为 `DONE`。

```bash
git add OmniHarness docs/architecture.md docs/specs/2026-12-04-omniharness-design.md
git commit -m "feat(sync): 断网对账 E2E 与 Phase 2 收口"
```

---

## 实际执行记录（2026-12-07 修复批次）

- 分支 `fix/p1-p5-critical`，基线 HEAD `3eb5b56`。本批修复提交：`9691375`（Transport Send/OnMessage 改为 context-aware）、`671c62f`（持久化 tombstone blocks、发送前合并同路径 pending）、`19d3269`（读失败/入站写失败不误删、恢复 backup）。
- Go 不在本机 PATH，使用 Docker：`MSYS_NO_PATHCONV=1 docker run --rm -v "$(pwd)/cmd/edge-daemon:/app" -w /app golang:1.22-alpine sh -c 'apk add --no-cache gcc musl-dev >/dev/null 2>&1 && CGO_ENABLED=1 go test -race ./...'` → 退出码 0；`edge-daemon`、`reconciler`、`store`、`syncloop`、`transport`、`watcher` 全部 `ok`（`syncloop` 14.564s）。
- P2-R3 保持 `PARTIAL`：Python 网关已实现并测试 `unified_diff` 应用与回退 `full`；Go daemon 仍不生成、也不应用 unified diff（只发/收 `full` 或 `chunks`），缺口为端侧 diff。
- 原始 Task 1–9 复选框是初始计划模板，未逐项回填；本批以真实门禁输出与提交哈希为准。

## 自检

- Spec 覆盖：P2-R1–R10 对应 Task 1–9；S6 对应 Task 5/9。
- 无占位：每个 Task 都有失败测试、运行命令、最小实现、通过命令、提交命令。
- 类型一致：`Event`、`FileState`、`Manifest`、`PlanResult`、`FileBatchResult` 与 spec §7 一致。
- 已知边界：Task 6 的传输层只覆盖编解码与装配，WebSocket 重连/心跳在 Task 9 的 E2E 中验证；Task 7 的 `SyncStore` 可用 SQLite 实现，测试先用 `None` 注入以聚焦网关行为。
