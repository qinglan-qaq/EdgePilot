package watcher_test

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/edgepilot/omniharness/edge-daemon/watcher"
	"github.com/fsnotify/fsnotify"
)

const testTimeout = 5 * time.Second

// eventually polls cond until it becomes true or the deadline expires. It is
// deliberately bounded; tests must never infer completion from a fixed sleep.
func eventually(t *testing.T, timeout time.Duration, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("timed out after %s waiting for %s", timeout, what)
}

// consistently asserts cond stays true for the whole window.
func consistently(t *testing.T, window time.Duration, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(window)
	for time.Now().Before(deadline) {
		if !cond() {
			t.Fatalf("%s did not hold for %s", what, window)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func hashHex(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

type eventSink struct {
	mu     sync.Mutex
	events []watcher.Event
}

func (s *eventSink) emit(e watcher.Event) {
	s.mu.Lock()
	s.events = append(s.events, e)
	s.mu.Unlock()
}

func (s *eventSink) snapshot() []watcher.Event {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make([]watcher.Event, len(s.events))
	copy(out, s.events)
	return out
}

func (s *eventSink) clear() {
	s.mu.Lock()
	s.events = nil
	s.mu.Unlock()
}

func (s *eventSink) countPath(path string) int {
	s.mu.Lock()
	defer s.mu.Unlock()
	n := 0
	for _, e := range s.events {
		if e.Path == path {
			n++
		}
	}
	return n
}

func (s *eventSink) findPath(path string) (watcher.Event, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, e := range s.events {
		if e.Path == path {
			return e, true
		}
	}
	return watcher.Event{}, false
}

func (s *eventSink) findPathOp(path, op string) (watcher.Event, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, e := range s.events {
		if e.Path == path && strings.Contains(e.Op, op) {
			return e, true
		}
	}
	return watcher.Event{}, false
}

// startWatcher starts w.Run in the background and waits until the root watch is
// installed by writing a sentinel and observing its event. The sentinel event is
// cleared before returning, so callers only see events caused by their own writes.
func startWatcher(t *testing.T, root string, debounce time.Duration, ignore []string, opts ...watcher.Option) (*watcher.Watcher, *eventSink) {
	t.Helper()
	sink := &eventSink{}
	w, err := watcher.New(root, debounce, ignore, sink.emit, opts...)
	if err != nil {
		t.Fatalf("watcher.New: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		w.Run(ctx)
	}()
	t.Cleanup(func() {
		cancel()
		select {
		case <-done:
		case <-time.After(testTimeout):
			t.Errorf("watcher did not stop within %s", testTimeout)
		}
	})

	// Write once, then leave a full debounce window for the event to flush. If
	// the watch was not installed yet the write is missed and we try again;
	// writing continuously would keep resetting the debounce timer forever.
	ready := filepath.Join(root, ".ready")
	deadline := time.Now().Add(testTimeout)
	for attempt := 0; time.Now().Before(deadline); attempt++ {
		if err := os.WriteFile(ready, []byte(fmt.Sprintf("ready-%d", attempt)), 0o644); err != nil {
			t.Fatalf("write readiness sentinel: %v", err)
		}
		waitUntil := time.Now().Add(3 * debounce)
		for time.Now().Before(waitUntil) && time.Now().Before(deadline) {
			if _, ok := sink.findPath(".ready"); ok {
				sink.clear()
				return w, sink
			}
			time.Sleep(10 * time.Millisecond)
		}
	}
	t.Fatal("timed out waiting for the watcher to install the root watch")
	return nil, nil
}

// writeUntilEvent writes a file and waits for its watcher event. If the watch
// was not installed yet the write is missed; a later attempt lands after the
// watch exists. It never relies on a fixed sleep to infer completion.
func writeUntilEvent(t *testing.T, target, rel string, debounce time.Duration, sink *eventSink) watcher.Event {
	t.Helper()
	deadline := time.Now().Add(testTimeout)
	for attempt := 0; time.Now().Before(deadline); attempt++ {
		content := []byte(fmt.Sprintf("content-%d", attempt))
		if err := os.WriteFile(target, content, 0o644); err != nil {
			t.Fatalf("write %s: %v", target, err)
		}
		waitUntil := time.Now().Add(3 * debounce)
		for time.Now().Before(waitUntil) && time.Now().Before(deadline) {
			if e, ok := sink.findPath(rel); ok {
				if e.SHA256 != hashHex(content) {
					t.Fatalf("%s SHA-256 = %q, want %q", rel, e.SHA256, hashHex(content))
				}
				return e
			}
			time.Sleep(10 * time.Millisecond)
		}
	}
	t.Fatalf("event for %s was never observed", rel)
	return watcher.Event{}
}

func TestDebouncesRapidWrites(t *testing.T) {
	root := t.TempDir()
	debounce := 200 * time.Millisecond
	_, sink := startWatcher(t, root, debounce, nil)

	versions := [][]byte{
		[]byte("version-0"),
		[]byte("version-1"),
		[]byte("version-2"),
		[]byte("version-3"),
		[]byte("final-version"),
	}
	for _, content := range versions {
		if err := os.WriteFile(filepath.Join(root, "a.py"), content, 0o644); err != nil {
			t.Fatalf("write: %v", err)
		}
		time.Sleep(20 * time.Millisecond)
	}

	eventually(t, testTimeout, "debounced event for a.py", func() bool {
		return sink.countPath("a.py") >= 1
	})
	consistently(t, 3*debounce, "exactly one event for a.py", func() bool {
		return sink.countPath("a.py") == 1
	})

	e, ok := sink.findPath("a.py")
	if !ok {
		t.Fatal("missing event for a.py")
	}
	if got, want := e.SHA256, hashHex(versions[len(versions)-1]); got != want {
		t.Fatalf("SHA-256 = %q, want final content hash %q (event %#v)", got, want, e)
	}
}

func TestIgnoresInternalAndBuildFiles(t *testing.T) {
	root := t.TempDir()

	// Pre-create ignored directories and their contents so the constructor's
	// initial walk has a chance to (incorrectly) add watches for them.
	ignoredDirs := []string{
		".git", ".harness_git", "node_modules", "__pycache__", ".venv",
		"dist", "build", "logs/a/b", "secret1",
	}
	for _, dir := range ignoredDirs {
		if err := os.MkdirAll(filepath.Join(root, dir), 0o755); err != nil {
			t.Fatalf("mkdir %s: %v", dir, err)
		}
	}
	ignoredFiles := []string{
		".git/HEAD", ".git/config", ".harness_git/HEAD", "node_modules/pkg/index.js",
		"__pycache__/module.pyc", ".venv/bin/python", "dist/out.js",
		"build/out.js", "logs/a/b/debug.txt", "secret1/key.txt",
	}
	for _, name := range ignoredFiles {
		full := filepath.Join(root, filepath.FromSlash(name))
		if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
			t.Fatalf("mkdir parent of %s: %v", name, err)
		}
		if err := os.WriteFile(full, []byte("old"), 0o644); err != nil {
			t.Fatalf("seed %s: %v", name, err)
		}
	}

	if err := os.WriteFile(filepath.Join(root, ".gitignore"), []byte("*.cache\nlogs/**/debug.txt\nsecret?/\n!.git/config\n!build/out.js\n!a.py.local.conflict\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, ".harnessignore"), []byte("# local noise\n*.tmp\n!keep.tmp\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	_, sink := startWatcher(t, root, 80*time.Millisecond, nil)

	// Rewrite the ignored files. If the watcher failed to ignore the
	// directories during the initial walk, these produce observable writes.
	for _, name := range ignoredFiles {
		if err := os.WriteFile(filepath.Join(root, filepath.FromSlash(name)), []byte("new"), 0o644); err != nil {
			t.Fatalf("rewrite %s: %v", name, err)
		}
	}
	for _, name := range []string{
		".harness_sync.db", ".harness_sync.db-wal", ".harness-sync-123.tmp",
		"a.py.local.conflict", "a.py.local.conflict.1", "ignored.tmp", "x.cache",
	} {
		if err := os.WriteFile(filepath.Join(root, name), []byte("new"), 0o644); err != nil {
			t.Fatalf("write %s: %v", name, err)
		}
	}
	// keep.tmp is explicitly re-included by .harnessignore negation.
	if err := os.WriteFile(filepath.Join(root, "keep.tmp"), []byte("keep"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "allowed.txt"), []byte("allowed"), 0o644); err != nil {
		t.Fatal(err)
	}

	eventually(t, testTimeout, "allowed events", func() bool {
		_, keep := sink.findPath("keep.tmp")
		_, allowed := sink.findPath("allowed.txt")
		return keep && allowed
	})

	isIgnoredPath := func(p string) bool {
		switch p {
		case ".harness_sync.db", ".harness_sync.db-wal", ".harness-sync-123.tmp",
			"a.py.local.conflict", "a.py.local.conflict.1", "ignored.tmp", "x.cache":
			return true
		}
		for _, dir := range ignoredDirs {
			if p == dir || strings.HasPrefix(p, dir+"/") {
				return true
			}
		}
		return false
	}

	consistently(t, 4*80*time.Millisecond, "no events for ignored paths", func() bool {
		for _, e := range sink.snapshot() {
			if isIgnoredPath(e.Path) {
				t.Logf("unexpected ignored event: %#v", e)
				return false
			}
		}
		return true
	})
}

func TestSkipsUnchangedHash(t *testing.T) {
	root := t.TempDir()
	debounce := 80 * time.Millisecond
	_, sink := startWatcher(t, root, debounce, nil)

	path := filepath.Join(root, "same.txt")
	if err := os.WriteFile(path, []byte("same-content"), 0o644); err != nil {
		t.Fatal(err)
	}
	eventually(t, testTimeout, "first event for same.txt", func() bool {
		return sink.countPath("same.txt") == 1
	})

	// Rewriting identical bytes must not produce a second event.
	if err := os.WriteFile(path, []byte("same-content"), 0o644); err != nil {
		t.Fatal(err)
	}
	consistently(t, 3*debounce, "unchanged hash is suppressed", func() bool {
		return sink.countPath("same.txt") == 1
	})

	if err := os.WriteFile(path, []byte("changed-content"), 0o644); err != nil {
		t.Fatal(err)
	}
	eventually(t, testTimeout, "changed content event", func() bool {
		return sink.countPath("same.txt") == 2
	})
	events := sink.snapshot()
	last := events[len(events)-1]
	if got, want := last.SHA256, hashHex([]byte("changed-content")); got != want {
		t.Fatalf("SHA-256 = %q, want %q", got, want)
	}
}

func TestEmitsRemoveAndRename(t *testing.T) {
	root := t.TempDir()
	debounce := 80 * time.Millisecond
	_, sink := startWatcher(t, root, debounce, nil)

	oldPath := filepath.Join(root, "old.txt")
	newPath := filepath.Join(root, "new.txt")
	if err := os.WriteFile(oldPath, []byte("payload"), 0o644); err != nil {
		t.Fatal(err)
	}
	eventually(t, testTimeout, "initial create/write event", func() bool {
		_, ok := sink.findPathOp("old.txt", "CREATE")
		if ok {
			return true
		}
		_, ok = sink.findPathOp("old.txt", "WRITE")
		return ok
	})

	if err := os.Rename(oldPath, newPath); err != nil {
		t.Fatalf("rename: %v", err)
	}
	eventually(t, testTimeout, "rename event for old.txt", func() bool {
		_, ok := sink.findPathOp("old.txt", "RENAME")
		return ok
	})
	eventually(t, testTimeout, "create event for new.txt", func() bool {
		_, ok := sink.findPathOp("new.txt", "CREATE")
		return ok
	})

	if err := os.Remove(newPath); err != nil {
		t.Fatalf("remove: %v", err)
	}
	eventually(t, testTimeout, "remove event for new.txt", func() bool {
		_, ok := sink.findPathOp("new.txt", "REMOVE")
		return ok
	})
	e, _ := sink.findPathOp("new.txt", "REMOVE")
	if e.SHA256 != "" {
		t.Fatalf("remove event SHA256 = %q, want empty", e.SHA256)
	}
}

func TestDirectoryCreateExpandsContainedFiles(t *testing.T) {
	root := t.TempDir()
	debounce := 80 * time.Millisecond
	_, sink := startWatcher(t, root, debounce, nil)

	stage, err := os.MkdirTemp(filepath.Dir(root), "stage-")
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(stage)
	if err := os.MkdirAll(filepath.Join(stage, "nested"), 0o755); err != nil {
		t.Fatal(err)
	}
	content := []byte("moved-content")
	if err := os.WriteFile(filepath.Join(stage, "nested", "file.txt"), content, 0o644); err != nil {
		t.Fatal(err)
	}

	if err := os.Rename(stage, filepath.Join(root, "moved")); err != nil {
		t.Fatalf("rename populated dir into root: %v", err)
	}

	eventually(t, testTimeout, "expanded event for moved/nested/file.txt", func() bool {
		_, ok := sink.findPath("moved/nested/file.txt")
		return ok
	})
	e, _ := sink.findPath("moved/nested/file.txt")
	if e.SHA256 != hashHex(content) {
		t.Fatalf("expanded event SHA-256 = %q, want %q", e.SHA256, hashHex(content))
	}
	if !strings.Contains(e.Op, "CREATE") {
		t.Fatalf("expanded event op = %q, want CREATE", e.Op)
	}
}

func TestDynamicSubdirectoryEventsObserved(t *testing.T) {
	root := t.TempDir()
	debounce := 80 * time.Millisecond
	_, sink := startWatcher(t, root, debounce, nil)

	deep := filepath.Join(root, "sub", "deep")
	if err := os.MkdirAll(deep, 0o755); err != nil {
		t.Fatal(err)
	}
	writeUntilEvent(t, filepath.Join(deep, "new.txt"), "sub/deep/new.txt", debounce, sink)
}

func TestDirectoryRemovalExpandsChildRemovals(t *testing.T) {
	seedTree := func(t *testing.T, root string) string {
		t.Helper()
		tree := filepath.Join(root, "tree")
		if err := os.MkdirAll(filepath.Join(tree, "inner"), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(tree, "a.txt"), []byte("a"), 0o644); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(tree, "inner", "b.txt"), []byte("b"), 0o644); err != nil {
			t.Fatal(err)
		}
		return tree
	}

	assertChildRemovals := func(t *testing.T, sink *eventSink) {
		t.Helper()
		for _, rel := range []string{"tree/a.txt", "tree/inner/b.txt"} {
			eventually(t, testTimeout, "REMOVE event for "+rel, func() bool {
				_, ok := sink.findPathOp(rel, "REMOVE")
				return ok
			})
			e, _ := sink.findPathOp(rel, "REMOVE")
			if e.SHA256 != "" {
				t.Fatalf("%s REMOVE SHA-256 = %q, want empty", rel, e.SHA256)
			}
		}
	}

	t.Run("remove-all", func(t *testing.T) {
		root := t.TempDir()
		tree := seedTree(t, root)
		_, sink := startWatcher(t, root, 80*time.Millisecond, nil)

		if err := os.RemoveAll(tree); err != nil {
			t.Fatal(err)
		}
		assertChildRemovals(t, sink)
	})

	t.Run("rename-away", func(t *testing.T) {
		root := t.TempDir()
		tree := seedTree(t, root)

		// Windows prevents renaming a directory that fsnotify holds open, so
		// drive this case through the public Source boundary. No real watch
		// handles exist, but the watcher's bookkeeping is identical.
		src := newFakeSource()
		sink := &eventSink{}
		w, err := watcher.New(root, 80*time.Millisecond, nil, sink.emit)
		if err != nil {
			t.Fatalf("watcher.New: %v", err)
		}
		ctx, cancel := context.WithCancel(context.Background())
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
				t.Errorf("watcher did not stop within %s", testTimeout)
			}
		})
		eventually(t, testTimeout, "source to index the tree", func() bool {
			return src.hasAdded(tree) && src.hasAdded(filepath.Join(tree, "inner"))
		})

		outside, err := os.MkdirTemp(filepath.Dir(root), "away-")
		if err != nil {
			t.Fatal(err)
		}
		defer os.RemoveAll(outside)
		if err := os.Rename(tree, filepath.Join(outside, "tree")); err != nil {
			t.Fatalf("rename directory away: %v", err)
		}
		src.events <- fsnotify.Event{Name: tree, Op: fsnotify.Rename}

		assertChildRemovals(t, sink)
	})
}

func TestRecreatedDirectoryIsWatched(t *testing.T) {
	root := t.TempDir()
	debounce := 80 * time.Millisecond
	_, sink := startWatcher(t, root, debounce, nil)

	dir := filepath.Join(root, "recreated")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	writeUntilEvent(t, filepath.Join(dir, "first.txt"), "recreated/first.txt", debounce, sink)

	// Remove and recreate without waiting for the removal event to be handled.
	if err := os.RemoveAll(dir); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	writeUntilEvent(t, filepath.Join(dir, "second.txt"), "recreated/second.txt", debounce, sink)
}

// TestDirectoryRecreateReaddsWatch simulates a remove notification that never
// arrives: the fake source only ever reports CREATE for the same path. The
// watcher must call Add again so the recreated inode is watched; early-returning
// on a stale watchedDirs entry loses the new directory forever.
func TestDirectoryRecreateReaddsWatch(t *testing.T) {
	root := t.TempDir()
	src := newFakeSource()
	sink := &eventSink{}
	w, err := watcher.New(root, 80*time.Millisecond, nil, sink.emit)
	if err != nil {
		t.Fatalf("watcher.New: %v", err)
	}

	ctx, cancel := context.WithCancel(context.Background())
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
			t.Errorf("watcher did not stop within %s", testTimeout)
		}
	})

	eventually(t, testTimeout, "source to be initialized", func() bool {
		return src.hasAdded(root)
	})

	dir := filepath.Join(root, "recreated")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	src.events <- fsnotify.Event{Name: dir, Op: fsnotify.Create}
	eventually(t, testTimeout, "initial directory watch", func() bool {
		return src.addCount(dir) >= 1
	})

	// Replace the inode and report only CREATE, as if REMOVE were lost.
	if err := os.RemoveAll(dir); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	src.events <- fsnotify.Event{Name: dir, Op: fsnotify.Create}
	eventually(t, testTimeout, "directory watch re-added", func() bool {
		return src.addCount(dir) >= 2
	})
}

// fakeSource is a transport/filesystem boundary fake: it lets tests inject
// events and fsnotify errors without mocking the watcher itself.
type fakeSource struct {
	mu     sync.Mutex
	added  []string
	events chan fsnotify.Event
	errs   chan error
}

func newFakeSource() *fakeSource {
	return &fakeSource{
		events: make(chan fsnotify.Event, 16),
		errs:   make(chan error, 4),
	}
}

func (f *fakeSource) Add(path string) error {
	f.mu.Lock()
	f.added = append(f.added, path)
	f.mu.Unlock()
	return nil
}

func (f *fakeSource) Events() <-chan fsnotify.Event { return f.events }
func (f *fakeSource) Errors() <-chan error          { return f.errs }
func (f *fakeSource) Close() error                  { return nil }

func (f *fakeSource) hasAdded(path string) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, p := range f.added {
		if filepath.Clean(p) == filepath.Clean(path) {
			return true
		}
	}
	return false
}

func (f *fakeSource) addCount(path string) int {
	f.mu.Lock()
	defer f.mu.Unlock()
	n := 0
	for _, p := range f.added {
		if filepath.Clean(p) == filepath.Clean(path) {
			n++
		}
	}
	return n
}

func TestOverflowRequestsFullReconcile(t *testing.T) {
	root := t.TempDir()
	file := filepath.Join(root, "a.txt")
	if err := os.WriteFile(file, []byte("hello"), 0o644); err != nil {
		t.Fatal(err)
	}

	src := newFakeSource()
	sink := &eventSink{}
	var reconcileCount atomic.Int32
	reconcileSeen := make(chan struct{}, 4)
	var seqMu sync.Mutex
	var seq []string

	emit := func(e watcher.Event) {
		sink.emit(e)
		seqMu.Lock()
		seq = append(seq, "event:"+e.Path)
		seqMu.Unlock()
	}
	reconcile := func() {
		reconcileCount.Add(1)
		seqMu.Lock()
		seq = append(seq, "reconcile")
		seqMu.Unlock()
		reconcileSeen <- struct{}{}
	}

	w, err := watcher.New(root, 80*time.Millisecond, nil, emit,
		watcher.WithNeedsFullReconcile(reconcile))
	if err != nil {
		t.Fatalf("watcher.New: %v", err)
	}

	ctx, cancel := context.WithCancel(context.Background())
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
			t.Errorf("watcher did not stop within %s", testTimeout)
		}
	})

	eventually(t, testTimeout, "source to be initialized", func() bool {
		return src.hasAdded(root)
	})

	src.events <- fsnotify.Event{Name: file, Op: fsnotify.Write}
	src.errs <- fsnotify.ErrEventOverflow

	select {
	case <-reconcileSeen:
	case <-time.After(testTimeout):
		t.Fatal("full-reconcile callback was not invoked")
	}
	consistently(t, 300*time.Millisecond, "full-reconcile callback fires exactly once", func() bool {
		return reconcileCount.Load() == 1
	})

	// Buffered source events are drained before the callback, so the pending
	// write is emitted first even when the overflow notification wins the
	// select race.
	eventually(t, testTimeout, "pending write drained", func() bool {
		return sink.countPath("a.txt") == 1
	})

	seqMu.Lock()
	got := append([]string(nil), seq...)
	seqMu.Unlock()
	want := []string{"event:a.txt", "reconcile"}
	if strings.Join(got, ",") != strings.Join(want, ",") {
		t.Fatalf("callback ordering = %v, want %v", got, want)
	}
}

func TestOverflowBurstFiresOnce(t *testing.T) {
	root := t.TempDir()
	src := newFakeSource()
	sink := &eventSink{}
	var reconcileCount atomic.Int32
	reconcileSeen := make(chan struct{}, 4)

	w, err := watcher.New(root, 80*time.Millisecond, nil, sink.emit,
		watcher.WithNeedsFullReconcile(func() {
			reconcileCount.Add(1)
			reconcileSeen <- struct{}{}
		}))
	if err != nil {
		t.Fatalf("watcher.New: %v", err)
	}

	// Buffer a burst before the watcher starts, so both notifications are
	// present when the loop drains the error channel.
	src.errs <- fsnotify.ErrEventOverflow
	src.errs <- fsnotify.ErrEventOverflow

	ctx, cancel := context.WithCancel(context.Background())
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
			t.Errorf("watcher did not stop within %s", testTimeout)
		}
	})

	select {
	case <-reconcileSeen:
	case <-time.After(testTimeout):
		t.Fatal("full-reconcile callback was not invoked")
	}
	consistently(t, 300*time.Millisecond, "overflow burst fires one reconcile", func() bool {
		return reconcileCount.Load() == 1
	})
}
