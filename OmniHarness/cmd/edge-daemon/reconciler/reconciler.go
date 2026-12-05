// Package reconciler computes the three-way sync plan between the local
// edge-daemon manifest and the authoritative cloud manifest (spec §7.1.4 and
// §7.2.6).
//
// Plan is pure: it performs no I/O and no network access, so it can be unit
// tested against plain manifests. Reconcile is the context-aware public entry
// required by spec §7.2.6. Apply, which uploads, downloads, and materializes
// conflicts, is intentionally not part of this package yet; the daemon sync
// loop introduced in Task 9 owns that side effect.
package reconciler

import (
	"context"
	"sort"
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
