// Package reconciler computes the three-way sync plan between the local
// edge-daemon manifest and the authoritative cloud manifest (spec §7.1.4 and
// §7.2.6).
//
// Plan is pure: it performs no I/O and no network access, so it can be unit
// tested against plain manifests. Reconcile is the context-aware public entry
// required by spec §7.2.6. ApplyConflict materializes the local half of a
// conflict (§7.1.4): it renames the local file to <path>.local.conflict and
// leaves the cloud version for the caller to write at path. Uploading and
// downloading belong to the daemon sync loop introduced in Task 9.
package reconciler

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
)

// Sentinel errors returned by ApplyConflict.
var (
	// ErrInvalidLocalDir is returned when localDir is not an existing, real
	// (non-symlink) directory.
	ErrInvalidLocalDir = errors.New("reconciler: local dir must be an existing real directory")
	// ErrUnsafePath is returned when a conflict path is not a contained POSIX
	// relative path or when a path component is a symlink.
	ErrUnsafePath = errors.New("reconciler: unsafe path")
	// ErrLocalFileMissing is returned when the local file to rename does not
	// exist. ApplyConflict never creates a conflict file in that case.
	ErrLocalFileMissing = errors.New("reconciler: local file missing")
)

// Entry is one path's state in a manifest.
//
// SHA256 is the current content hash of the path; an empty SHA256 (or
// Deleted=true) is a delete tombstone. LastSyncedSHA256 is the base hash from
// the last successful sync and is only meaningful on the local side.
type Entry struct {
	SHA256           string `json:"sha256,omitempty"`
	LastSyncedSHA256 string `json:"last_synced_sha256,omitempty"`
	Deleted          bool   `json:"deleted,omitempty"`
}

// Manifest is the per-path state of one side, keyed by POSIX relative path.
type Manifest struct {
	Entries map[string]Entry `json:"entries"`
}

// Conflict describes a path both sides changed to different hashes, or that
// one side changed while the other deleted. The cloud side at Path wins until
// a caller resolves the conflict (spec §7.1.4).
type Conflict struct {
	Path      string
	LocalSHA  string
	RemoteSHA string
	BaseSHA   string
}

// PlanResult is the three-way reconciliation output.
//
// ToUpload lists paths the local side must send (UPSERT, or DELETE when the
// local entry is a tombstone). ToDownload lists paths the local side must
// apply from the cloud (including remote deletes). Conflicts lists paths that
// must not be auto-applied.
type PlanResult struct {
	ToUpload   []string
	ToDownload []string
	Conflicts  []Conflict
}

// Plan compares local and remote manifests against the local last-synced base
// hash and returns the spec §7.1.4 action for every path. It performs no I/O.
//
// The output is deterministic: ToUpload, ToDownload, and Conflicts are sorted
// by path, so repeated calls over equal manifests return identical results.
func Plan(local, remote Manifest) PlanResult {
	seen := make(map[string]struct{}, len(local.Entries)+len(remote.Entries))
	for path := range local.Entries {
		seen[path] = struct{}{}
	}
	for path := range remote.Entries {
		seen[path] = struct{}{}
	}
	paths := make([]string, 0, len(seen))
	for path := range seen {
		paths = append(paths, path)
	}
	sort.Strings(paths)

	var out PlanResult
	for _, path := range paths {
		l, inLocal := local.Entries[path]
		r, inRemote := remote.Entries[path]
		switch {
		case inLocal && !inRemote:
			// Local-only path: upload it unless it is already a tombstone.
			if !isDeleted(l) {
				out.ToUpload = append(out.ToUpload, path)
			}
		case !inLocal && inRemote:
			// Remote-only path: download it unless it is already a tombstone.
			if !isDeleted(r) {
				out.ToDownload = append(out.ToDownload, path)
			}
		default:
			planPath(path, l, r, &out)
		}
	}

	// Keep the guarantee explicit even though paths were visited in order.
	sort.Strings(out.ToUpload)
	sort.Strings(out.ToDownload)
	sort.Slice(out.Conflicts, func(i, j int) bool {
		return out.Conflicts[i].Path < out.Conflicts[j].Path
	})
	return out
}

// Reconcile is the public, context-aware reconciliation entry point from spec
// §7.2.6. It checks the context and then delegates to the pure Plan; applying
// the plan is deferred to the Task 9 daemon sync loop.
func Reconcile(ctx context.Context, local, remote Manifest) (PlanResult, error) {
	if err := ctx.Err(); err != nil {
		return PlanResult{}, err
	}
	return Plan(local, remote), nil
}

// planPath classifies a path present in both manifests using the spec §7.1.4
// matrix.
//
// "Changed" is measured against the local last-synced base hash. A tombstone is
// always a change: a deletion is a state transition, not "unchanged". For the
// cloud side, both a changed hash and a delete tombstone count as changed.
func planPath(path string, local, remote Entry, out *PlanResult) {
	base := local.LastSyncedSHA256
	localDeleted := isDeleted(local)
	remoteDeleted := isDeleted(remote)
	localChanged := localDeleted || local.SHA256 != base
	remoteChanged := remoteDeleted || remote.SHA256 != base

	switch {
	case !localChanged && !remoteChanged:
		// Unchanged/unchanged: nothing to do.
	case localChanged && !remoteChanged:
		// Includes local delete vs remote unchanged: upload a DELETE.
		out.ToUpload = append(out.ToUpload, path)
	case !localChanged && remoteChanged:
		// Includes remote delete vs local unchanged: download the delete.
		out.ToDownload = append(out.ToDownload, path)
	case !localDeleted && !remoteDeleted && local.SHA256 == remote.SHA256:
		// Both changed to the same content: nothing to do.
	case localDeleted && remoteDeleted:
		// Both sides independently deleted: nothing to do.
	default:
		// Both changed differently, or change vs delete. The cloud version at
		// path is kept; callers resolve the conflict explicitly.
		out.Conflicts = append(out.Conflicts, Conflict{
			Path:      path,
			LocalSHA:  local.SHA256,
			RemoteSHA: remote.SHA256,
			BaseSHA:   base,
		})
	}
}

// isDeleted reports whether e is a delete tombstone. A real SHA-256 is never
// empty, so an empty hash is an unambiguous deletion marker in manifests.
func isDeleted(e Entry) bool {
	return e.Deleted || e.SHA256 == ""
}

// ManifestRoot returns the manifest root from spec §7.1.3:
//
//	sha256(concat(sorted(path + "\x00" + sha256 + "\n")))
//
// Tombstoned entries participate with an empty sha256. The result depends only
// on the set of entries, never on map iteration order. An empty manifest hashes
// the empty input, i.e. e3b0c442...b855.
func ManifestRoot(m Manifest) string {
	paths := make([]string, 0, len(m.Entries))
	for p := range m.Entries {
		paths = append(paths, p)
	}
	sort.Strings(paths)

	h := sha256.New()
	for _, p := range paths {
		entry := m.Entries[p]
		sha := entry.SHA256
		if entry.Deleted {
			// A tombstone participates with an empty hash even if a stale
			// SHA-256 is still attached to the entry.
			sha = ""
		}
		h.Write([]byte(p))
		h.Write([]byte{0})
		h.Write([]byte(sha))
		h.Write([]byte("\n"))
	}
	return hex.EncodeToString(h.Sum(nil))
}

// ApplyConflict renames the local version of c.Path to <path>.local.conflict,
// preserving its contents and mode, and returns the POSIX relative conflict
// path (spec §7.1.4). If that name already exists it tries .1, .2, ... and
// never overwrites an existing conflict file.
//
// The cloud version at path is not created or modified here; the caller writes
// it separately. localDir must be an existing real directory and c.Path a
// contained POSIX relative path. Missing local files return
// ErrLocalFileMissing so the caller can skip a conflict that cannot be
// materialized. Symlinked localDir, parent, or leaf components return
// ErrUnsafePath instead of following links outside localDir.
//
// Concurrency: ApplyConflict assumes the local directory has a single writer
// (the edge daemon). Its component checks, suffix probing, and move are
// separate syscalls, so they prevent accidental escapes and overwrites but are
// not atomic against a concurrent attacker or a second applier. Task 9 must not
// run two appliers over one localDir. On platforms with hard links the move is
// link+unlink, which fails rather than replaces an existing destination; when
// hard links are unavailable it falls back to os.Rename under the same
// single-writer assumption.
func ApplyConflict(localDir string, c Conflict) (string, error) {
	if err := checkLocalDir(localDir); err != nil {
		return "", err
	}
	rel, err := validateConflictPath(c.Path)
	if err != nil {
		return "", err
	}

	root, err := filepath.Abs(localDir)
	if err != nil {
		return "", err
	}
	src := filepath.Join(root, filepath.FromSlash(rel))
	if err := ensureWithin(root, src); err != nil {
		return "", err
	}
	if err := checkLocalFile(root, rel); err != nil {
		return "", err
	}
	return moveConflict(root, rel, src)
}

// checkLocalDir requires an existing, non-symlink directory.
func checkLocalDir(localDir string) error {
	if strings.TrimSpace(localDir) == "" {
		return ErrInvalidLocalDir
	}
	info, err := os.Lstat(localDir)
	if err != nil {
		return fmt.Errorf("%w: %v", ErrInvalidLocalDir, err)
	}
	if info.Mode()&os.ModeSymlink != 0 || !info.IsDir() {
		return ErrInvalidLocalDir
	}
	return nil
}

// validateConflictPath accepts only clean, contained POSIX relative paths. It
// rejects empty paths, NUL, backslashes, absolute/drive paths, and "." or ".."
// segments.
func validateConflictPath(p string) (string, error) {
	if p == "" || strings.IndexByte(p, 0) >= 0 {
		return "", fmt.Errorf("%w: %q", ErrUnsafePath, p)
	}
	if strings.ContainsRune(p, '\\') {
		return "", fmt.Errorf("%w: backslash in %q", ErrUnsafePath, p)
	}
	if path.IsAbs(p) || filepath.IsAbs(p) || filepath.VolumeName(p) != "" || hasWindowsDrivePrefix(p) {
		return "", fmt.Errorf("%w: absolute or drive path %q", ErrUnsafePath, p)
	}
	if path.Clean(p) != p {
		return "", fmt.Errorf("%w: non-clean path %q", ErrUnsafePath, p)
	}
	for _, segment := range strings.Split(p, "/") {
		if segment == "" || segment == "." || segment == ".." {
			return "", fmt.Errorf("%w: invalid segment in %q", ErrUnsafePath, p)
		}
	}
	return p, nil
}

// hasWindowsDrivePrefix detects drive-letter prefixes such as C: even on
// platforms where filepath.VolumeName does not know about them.
func hasWindowsDrivePrefix(p string) bool {
	if len(p) < 2 || p[1] != ':' {
		return false
	}
	c := p[0]
	return ('a' <= c && c <= 'z') || ('A' <= c && c <= 'Z')
}

// ensureWithin verifies that candidate resolves lexically inside root.
func ensureWithin(root, candidate string) error {
	rel, err := filepath.Rel(root, candidate)
	if err != nil {
		return fmt.Errorf("%w: %v", ErrUnsafePath, err)
	}
	if rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) || filepath.IsAbs(rel) {
		return fmt.Errorf("%w: %q escapes %q", ErrUnsafePath, candidate, root)
	}
	return nil
}

// checkLocalFile walks each path component with Lstat, rejecting symlinks, and
// requires the leaf to be a regular file. A missing component is reported as
// ErrLocalFileMissing (parent first, then leaf).
func checkLocalFile(root, rel string) error {
	segments := strings.Split(rel, "/")
	current := root
	for i, segment := range segments {
		current = filepath.Join(current, segment)
		info, err := os.Lstat(current)
		if err != nil {
			if os.IsNotExist(err) {
				return fmt.Errorf("%w: %s", ErrLocalFileMissing, rel)
			}
			return fmt.Errorf("%w: %s: %v", ErrUnsafePath, rel, err)
		}
		if info.Mode()&os.ModeSymlink != 0 {
			return fmt.Errorf("%w: symlink component in %s", ErrUnsafePath, rel)
		}
		if i == len(segments)-1 {
			if !info.Mode().IsRegular() {
				return fmt.Errorf("%w: not a regular file: %s", ErrUnsafePath, rel)
			}
		} else if !info.IsDir() {
			return fmt.Errorf("%w: non-directory parent in %s", ErrUnsafePath, rel)
		}
	}
	return nil
}

// moveConflict finds the first free <path>.local.conflict[.N] name and moves
// src there. Existing entries, including directories and symlinks, are treated
// as occupied so an existing conflict is never overwritten or followed. If the
// no-overwrite move loses a race for a name, the next suffix is tried.
func moveConflict(root, rel, src string) (string, error) {
	base := rel + ".local.conflict"
	candidate := base
	for i := 1; ; i++ {
		abs := filepath.Join(root, filepath.FromSlash(candidate))
		_, err := os.Lstat(abs)
		switch {
		case err == nil:
			candidate = base + "." + strconv.Itoa(i)
			continue
		case !os.IsNotExist(err):
			return "", err
		}

		err = renameNoOverwrite(src, abs)
		if err == nil {
			return candidate, nil
		}
		if errors.Is(err, fs.ErrExist) {
			candidate = base + "." + strconv.Itoa(i)
			continue
		}
		return "", err
	}
}

// renameNoOverwrite moves src to dst without replacing dst when hard links are
// available. Hard links preserve the inode, so contents and mode are unchanged.
// On filesystems without hard-link support it falls back to os.Rename, which is
// safe under ApplyConflict's documented single-writer assumption.
func renameNoOverwrite(src, dst string) error {
	err := os.Link(src, dst)
	switch {
	case err == nil:
		if removeErr := os.Remove(src); removeErr != nil {
			if rollbackErr := os.Remove(dst); rollbackErr != nil {
				return fmt.Errorf("reconciler: remove source after link: %w (rollback failed: %v)", removeErr, rollbackErr)
			}
			return fmt.Errorf("reconciler: remove source after link: %w", removeErr)
		}
		return nil
	case errors.Is(err, fs.ErrExist):
		return err
	default:
		return os.Rename(src, dst)
	}
}
