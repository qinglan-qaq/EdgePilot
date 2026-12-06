// Package watcher observes a workspace directory recursively and emits
// debounced file events carrying the path's final SHA-256 hash.
//
// The watcher implements spec §7.2.3: recursive fsnotify watches with
// dynamically added directories, a per-batch debounce window, built-in and
// user-configurable ignore rules, directory-event expansion, and an overflow
// signal that asks the reconciler for a full reconcile pass.
package watcher

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/fsnotify/fsnotify"
)

const (
	defaultDebounce = 200 * time.Millisecond

	// pendingLimit mirrors the transport send queue bound from spec §7.2.5.
	// The watcher cannot block on a real queue here, so it uses the number of
	// distinct paths waiting in the debounce map as its high-water signal.
	pendingLimit     = 1024
	pendingHighWater = pendingLimit * 8 / 10
)

// Event is a single debounced filesystem change.
//
// Path is always relative to the watched root and uses forward slashes.
// Op is one or more of CREATE, WRITE, REMOVE, RENAME, CHMOD joined by "|".
// SHA256 is the lowercase hex digest of the final file contents, and is empty
// for REMOVE and RENAME events (the path no longer exists).
type Event struct {
	Path   string
	Op     string
	SHA256 string
}

// Option configures optional Watcher behavior.
type Option func(*Watcher)

// WithNeedsFullReconcile registers the callback invoked when the watcher
// detects an fsnotify overflow or reaches the pending high-water mark. The
// callback runs after the pending batch has been emitted.
func WithNeedsFullReconcile(fn func()) Option {
	return func(w *Watcher) {
		w.onNeedsFullReconcile = fn
	}
}

// Source is the fsnotify boundary used by the watcher. Tests and alternate
// transports can supply a fake; production code uses the real fsnotify
// implementation through Run.
type Source interface {
	Add(path string) error
	Events() <-chan fsnotify.Event
	Errors() <-chan error
	Close() error
}

// Watcher watches a single workspace root.
//
// A Watcher must not be Run concurrently with itself.
type Watcher struct {
	root                 string
	debounce             time.Duration
	emit                 func(Event)
	rules                []ignoreRule
	hardRules            []ignoreRule
	rulesMu              sync.RWMutex
	extraRules           []string
	onNeedsFullReconcile func()

	pending        map[string]fsnotify.Op
	lastEmitted    map[string]string
	knownFiles     map[string]struct{}
	watchedDirs    map[string]struct{}
	needsReconcile bool
}

// New builds a watcher for root. ignoreRules are extra gitignore-style
// patterns appended after the built-in rules, the root .gitignore and the root
// .harnessignore file.
func New(root string, debounce time.Duration, ignoreRules []string, emit func(Event), opts ...Option) (*Watcher, error) {
	info, err := os.Stat(root)
	if err != nil {
		return nil, fmt.Errorf("watcher root: %w", err)
	}
	if !info.IsDir() {
		return nil, fmt.Errorf("watcher root %q is not a directory", root)
	}
	abs, err := filepath.Abs(root)
	if err != nil {
		return nil, fmt.Errorf("watcher root: %w", err)
	}
	if debounce <= 0 {
		debounce = defaultDebounce
	}
	if emit == nil {
		emit = func(Event) {}
	}
	w := &Watcher{
		root:        abs,
		debounce:    debounce,
		emit:        emit,
		extraRules:  append([]string(nil), ignoreRules...),
		pending:     make(map[string]fsnotify.Op),
		lastEmitted: make(map[string]string),
		knownFiles:  make(map[string]struct{}),
		watchedDirs: make(map[string]struct{}),
	}
	w.hardRules = loadHardRules()
	w.setRules(w.loadRules(w.extraRules))
	for _, opt := range opts {
		opt(w)
	}
	return w, nil
}

// Run watches the workspace using a real fsnotify watcher until ctx is done.
func (w *Watcher) Run(ctx context.Context) {
	fsw, err := fsnotify.NewWatcher()
	if err != nil {
		return
	}
	w.RunWithSource(ctx, &fsnotifySource{w: fsw})
}

// RunWithSource runs the watcher against an injected event source. It is the
// public seam used to exercise overflow handling without mocking the Watcher.
func (w *Watcher) RunWithSource(ctx context.Context, src Source) {
	if src == nil {
		return
	}
	defer src.Close()

	// Reload ignore files here as well as in New so a .gitignore or
	// .harnessignore written between construction and Run is honored.
	w.setRules(w.loadRules(w.extraRules))
	w.watchTree(src, w.root, false)
	w.loop(ctx, src)
}

type fsnotifySource struct {
	w *fsnotify.Watcher
}

func (s *fsnotifySource) Add(path string) error         { return s.w.Add(path) }
func (s *fsnotifySource) Events() <-chan fsnotify.Event { return s.w.Events }
func (s *fsnotifySource) Errors() <-chan error          { return s.w.Errors }
func (s *fsnotifySource) Close() error                  { return s.w.Close() }

// watchTree adds watches for root and every non-ignored directory below it.
// When expand is true it also queues CREATE events for the files already
// present, which is how directory events expand to file events.
func (w *Watcher) watchTree(src Source, root string, expand bool) {
	_ = filepath.Walk(root, func(path string, info os.FileInfo, walkErr error) error {
		if walkErr != nil {
			if info != nil && info.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}
		rel, ok := w.relPath(path)
		if !ok {
			return nil
		}
		if info.IsDir() {
			if rel != "." && w.ignored(rel) {
				return filepath.SkipDir
			}
			w.addWatch(src, path)
			return nil
		}
		if w.ignored(rel) {
			return nil
		}
		w.knownFiles[rel] = struct{}{}
		if expand {
			w.addPending(rel, fsnotify.Create)
		}
		return nil
	})
}

func (w *Watcher) addWatch(src Source, path string) {
	clean := filepath.Clean(path)
	// Always call Add. fsnotify deduplicates by path, and re-adding recovers
	// the watch when a directory was removed and recreated before the remove
	// event was processed (the watchedDirs entry may be stale).
	if err := src.Add(clean); err != nil {
		return
	}
	w.watchedDirs[clean] = struct{}{}
}

func (w *Watcher) handleEvent(src Source, ev fsnotify.Event) {
	rel, ok := w.relPath(ev.Name)
	if !ok || rel == "." {
		return
	}
	if rel == ".gitignore" || rel == ".harnessignore" {
		// Pick up ignore-file edits so negation rules added after startup take
		// effect for subsequent writes.
		w.setRules(w.loadRules(w.extraRules))
	}
	if w.ignored(rel) {
		return
	}

	fi, statErr := os.Stat(ev.Name)
	isDir := statErr == nil && fi.IsDir()
	clean := filepath.Clean(ev.Name)
	_, wasWatchedDir := w.watchedDirs[clean]

	// A tracked directory can be replaced by a file before the removal event
	// is handled. Queue removals for the old children and stop treating the
	// path as a directory.
	if wasWatchedDir && statErr == nil && !isDir {
		w.dropDirectory(rel)
		wasWatchedDir = false
	}

	if ev.Op&(fsnotify.Remove|fsnotify.Rename) != 0 {
		if wasWatchedDir {
			w.dropDirectory(rel)
			if isDir {
				// Remove+recreate raced; the path is a directory again. Watch
				// the new inode and expand its current children.
				w.watchTree(src, ev.Name, true)
				return
			}
			if statErr != nil {
				// The directory vanished. Its tracked children were queued as
				// REMOVE events above; do not emit the directory path itself.
				return
			}
			// It reappeared as a file; fall through and emit its final state.
		} else if isDir {
			// The directory was not in our index (for example the watch was
			// already dropped): still expand its tracked descendants.
			w.dropDirectory(rel)
			w.watchTree(src, ev.Name, true)
			return
		}
	} else if isDir {
		// Directory events are never emitted directly; a newly visible
		// directory is watched and its contained files are expanded.
		if ev.Op&fsnotify.Create != 0 {
			w.watchTree(src, ev.Name, true)
		}
		return
	}

	if isDir {
		return
	}
	if statErr == nil {
		w.knownFiles[rel] = struct{}{}
	}
	w.addPending(rel, ev.Op)
}

// dropDirectory removes bookkeeping for a directory and every watched
// descendant, and queues a REMOVE event for each tracked child file. This is
// what makes an atomic directory deletion or rename-away visible to the
// reconciler even when the OS does not emit per-file events.
func (w *Watcher) dropDirectory(dirRel string) {
	prefix := dirRel + "/"

	for file := range w.knownFiles {
		if strings.HasPrefix(file, prefix) {
			w.addPending(file, fsnotify.Remove)
		}
	}
	for path := range w.watchedDirs {
		rel, ok := w.relPath(path)
		if !ok || (rel != dirRel && !strings.HasPrefix(rel, prefix)) {
			continue
		}
		delete(w.watchedDirs, path)
	}
}

func (w *Watcher) addPending(rel string, op fsnotify.Op) {
	if op == 0 {
		return
	}
	if existing, ok := w.pending[rel]; ok {
		w.pending[rel] = mergeOp(existing, op)
		return
	}
	w.pending[rel] = op
	if len(w.pending) >= pendingHighWater {
		w.needsReconcile = true
	}
}

// mergeOp folds repeated events for the same path into the operation that
// describes the path's final state at flush time.
func mergeOp(existing, next fsnotify.Op) fsnotify.Op {
	if next&fsnotify.Remove != 0 {
		return fsnotify.Remove
	}
	if existing&fsnotify.Remove != 0 {
		return next
	}
	return existing | next
}

func (w *Watcher) loop(ctx context.Context, src Source) {
	var timer *time.Timer
	var timerC <-chan time.Time

	stopTimer := func() {
		if timer == nil {
			timerC = nil
			return
		}
		if !timer.Stop() {
			select {
			case <-timer.C:
			default:
			}
		}
		timerC = nil
	}
	armTimer := func() {
		if len(w.pending) == 0 {
			return
		}
		if timer == nil {
			timer = time.NewTimer(w.debounce)
		} else {
			if !timer.Stop() {
				select {
				case <-timer.C:
				default:
				}
			}
			timer.Reset(w.debounce)
		}
		timerC = timer.C
	}
	defer stopTimer()

	for {
		select {
		case <-ctx.Done():
			// Flush accepted changes so a graceful shutdown does not silently
			// drop the current debounce window.
			w.flush()
			return
		case ev, ok := <-src.Events():
			if !ok {
				return
			}
			w.handleEvent(src, ev)
			armTimer()
		case err, ok := <-src.Errors():
			if !ok {
				return
			}
			if errors.Is(err, fsnotify.ErrEventOverflow) {
				// Coalesce overflow notifications already queued by the source
				// into a single reconcile episode.
			drainErrors:
				for {
					select {
					case _, ok := <-src.Errors():
						if !ok {
							break drainErrors
						}
					default:
						break drainErrors
					}
				}
				// Consume events the source buffered before the overflow, so
				// their contents are emitted before the reconcile callback.
				w.drainBuffered(src)
				stopTimer()
				w.flush()
				w.fireFullReconcile()
			}
		case <-timerC:
			timerC = nil
			w.flush()
			if w.needsReconcile {
				w.fireFullReconcile()
			}
		}
	}
}

func (w *Watcher) fireFullReconcile() {
	w.needsReconcile = false
	if w.onNeedsFullReconcile != nil {
		w.onNeedsFullReconcile()
	}
}

// drainBuffered applies events that are already queued by the source without
// blocking. It is used after an overflow so the pending batch is complete
// before the reconcile callback fires.
func (w *Watcher) drainBuffered(src Source) {
drain:
	for {
		select {
		case ev, ok := <-src.Events():
			if !ok {
				break drain
			}
			w.handleEvent(src, ev)
		default:
			break drain
		}
	}
}

func (w *Watcher) flush() {
	if len(w.pending) == 0 {
		return
	}
	rels := make([]string, 0, len(w.pending))
	for rel := range w.pending {
		rels = append(rels, rel)
	}
	sort.Strings(rels)

	for _, rel := range rels {
		op := w.pending[rel]
		delete(w.pending, rel)

		ev, effective, ok := w.makeEvent(rel, op)
		if !ok {
			continue
		}
		w.emit(ev)
		if effective&(fsnotify.Remove|fsnotify.Rename) != 0 {
			delete(w.lastEmitted, rel)
			delete(w.knownFiles, rel)
		} else {
			w.lastEmitted[rel] = ev.SHA256
			w.knownFiles[rel] = struct{}{}
		}
	}
}

func (w *Watcher) makeEvent(rel string, op fsnotify.Op) (Event, fsnotify.Op, bool) {
	path := w.abs(rel)
	e := Event{Path: rel, Op: opString(op)}

	if op&(fsnotify.Remove|fsnotify.Rename) != 0 {
		if _, err := os.Stat(path); err != nil {
			// The path is gone: emit the terminal operation with no hash.
			return e, op, true
		}
		// It reappeared before the debounce window closed (for example a
		// rename followed by an immediate create); treat the final state as
		// content.
		op &^= fsnotify.Remove | fsnotify.Rename
		if op == 0 {
			op = fsnotify.Write
		}
	}

	data, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return Event{Path: rel, Op: opString(fsnotify.Remove)}, fsnotify.Remove, true
		}
		return Event{}, 0, false
	}
	sum := sha256.Sum256(data)
	e.SHA256 = hex.EncodeToString(sum[:])
	e.Op = opString(op)

	// Suppress repeated content writes that produce the identical hash.
	if contentOnly(op) && e.SHA256 == w.lastEmitted[rel] {
		return Event{}, 0, false
	}
	return e, op, true
}

// contentOnly reports whether op describes a pure content change whose
// identical hash should be suppressed.
func contentOnly(op fsnotify.Op) bool {
	hasContent := op&(fsnotify.Create|fsnotify.Write) != 0
	hasOther := op&(fsnotify.Remove|fsnotify.Rename|fsnotify.Chmod) != 0
	return hasContent && !hasOther
}

func opString(op fsnotify.Op) string {
	var parts []string
	if op&fsnotify.Create != 0 {
		parts = append(parts, "CREATE")
	}
	if op&fsnotify.Write != 0 {
		parts = append(parts, "WRITE")
	}
	if op&fsnotify.Remove != 0 {
		parts = append(parts, "REMOVE")
	}
	if op&fsnotify.Rename != 0 {
		parts = append(parts, "RENAME")
	}
	if op&fsnotify.Chmod != 0 {
		parts = append(parts, "CHMOD")
	}
	return strings.Join(parts, "|")
}

func (w *Watcher) abs(rel string) string {
	return filepath.Join(w.root, filepath.FromSlash(rel))
}

func (w *Watcher) relPath(name string) (string, bool) {
	rel, err := filepath.Rel(w.root, name)
	if err != nil {
		return "", false
	}
	rel = filepath.ToSlash(rel)
	if rel == ".." || strings.HasPrefix(rel, "../") {
		return "", false
	}
	return rel, true
}

// --- ignore rules -----------------------------------------------------------

var builtinIgnoreRules = []string{
	".git/",
	".harness_git/",
	".harness_sync.db*",
	".harness-sync-*",
	"*.local.conflict",
	"*.local.conflict.*",
	"node_modules/",
	"__pycache__/",
	".venv/",
	"dist/",
	"build/",
	"*.pyc",
	"*.log",
	"*.swp",
	"*~",
}

type ignoreRule struct {
	negate bool
	re     *regexp.Regexp
}

func loadHardRules() []ignoreRule {
	rules := make([]ignoreRule, 0, len(builtinIgnoreRules))
	for _, line := range builtinIgnoreRules {
		if rule, ok := parseIgnoreRule(line); ok {
			// Hard denies are evaluated after user rules and cannot be negated.
			rule.negate = false
			rules = append(rules, rule)
		}
	}
	return rules
}

func (w *Watcher) loadRules(extra []string) []ignoreRule {
	var lines []string
	for _, name := range []string{".gitignore", ".harnessignore"} {
		data, err := os.ReadFile(filepath.Join(w.root, name))
		if err != nil {
			continue
		}
		text := strings.TrimPrefix(string(data), "\ufeff")
		lines = append(lines, strings.Split(text, "\n")...)
	}
	lines = append(lines, extra...)

	rules := make([]ignoreRule, 0, len(lines))
	for _, line := range lines {
		if rule, ok := parseIgnoreRule(line); ok {
			rules = append(rules, rule)
		}
	}
	return rules
}

// Ignored reports whether rel matches the watcher's current ignore rules. It
// is safe to call while the watcher runs and is used by the manifest builder.
func (w *Watcher) Ignored(rel string) bool {
	return w.ignored(rel)
}

func (w *Watcher) setRules(rules []ignoreRule) {
	w.rulesMu.Lock()
	w.rules = rules
	w.rulesMu.Unlock()
}

func (w *Watcher) ignored(rel string) bool {
	if rel == "" || rel == "." {
		return false
	}
	w.rulesMu.RLock()
	rules := w.rules
	w.rulesMu.RUnlock()
	for _, rule := range w.hardRules {
		if rule.re.MatchString(rel) {
			return true
		}
	}
	ignored := false
	for _, rule := range rules {
		if rule.re.MatchString(rel) {
			ignored = !rule.negate
		}
	}
	return ignored
}

func parseIgnoreRule(raw string) (ignoreRule, bool) {
	line := strings.TrimSpace(strings.TrimSuffix(raw, "\r"))
	if line == "" || strings.HasPrefix(line, "#") {
		return ignoreRule{}, false
	}
	negate := false
	if strings.HasPrefix(line, "!") {
		negate = true
		line = line[1:]
	}
	if line == "" {
		return ignoreRule{}, false
	}

	dirOnly := strings.HasSuffix(line, "/")
	if dirOnly {
		line = strings.TrimSuffix(line, "/")
	}
	anchored := strings.Contains(line, "/")
	if strings.HasPrefix(line, "/") {
		line = strings.TrimPrefix(line, "/")
		anchored = true
	}
	if line == "" {
		return ignoreRule{}, false
	}

	re, err := regexp.Compile(translatePattern(line, anchored, dirOnly))
	if err != nil {
		return ignoreRule{}, false
	}
	return ignoreRule{negate: negate, re: re}, true
}

// translatePattern converts the gitignore subset from spec §7.2.3 into a
// regular expression: *, **, ?, a trailing slash (directory-only), and
// anchoring when the pattern contains a slash.
func translatePattern(pattern string, anchored, dirOnly bool) string {
	var b strings.Builder
	if anchored {
		b.WriteString("^")
	} else {
		b.WriteString(`(^|/)`)
	}

	for i := 0; i < len(pattern); i++ {
		switch c := pattern[i]; c {
		case '*':
			if i+1 < len(pattern) && pattern[i+1] == '*' {
				for i+1 < len(pattern) && pattern[i+1] == '*' {
					i++
				}
				if i+1 < len(pattern) && pattern[i+1] == '/' {
					b.WriteString(`(?:.*/)?`)
					i++
				} else {
					b.WriteString(`.*`)
				}
			} else {
				b.WriteString(`[^/]*`)
			}
		case '?':
			b.WriteString(`[^/]`)
		case '.', '+', '(', ')', '|', '^', '$', '[', ']', '{', '}', '\\':
			b.WriteByte('\\')
			b.WriteByte(c)
		default:
			b.WriteByte(c)
		}
	}

	if dirOnly {
		b.WriteString(`(?:/.*)?`)
	}
	b.WriteString("$")
	return b.String()
}
