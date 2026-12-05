package reconciler_test

import (
	"context"
	"errors"
	"slices"
	"testing"
	"time"

	"github.com/edgepilot/omniharness/edge-daemon/reconciler"
)

func manifest(entries map[string]reconciler.Entry) reconciler.Manifest {
	return reconciler.Manifest{Entries: entries}
}

// file returns a live file whose current hash is sha and whose last synced
// (base) hash is base.
func file(sha, base string) reconciler.Entry {
	return reconciler.Entry{SHA256: sha, LastSyncedSHA256: base}
}

// deleted returns a delete tombstone for a path whose last synced hash was base.
func deleted(base string) reconciler.Entry {
	return reconciler.Entry{Deleted: true, LastSyncedSHA256: base}
}

// testPastTime is a deadline that has already expired without sleeping.
func testPastTime() time.Time {
	return time.Now().Add(-time.Minute)
}

func checkPlan(t *testing.T, got, want reconciler.PlanResult) {
	t.Helper()
	if !slices.Equal(got.ToUpload, want.ToUpload) {
		t.Errorf("ToUpload = %#v, want %#v", got.ToUpload, want.ToUpload)
	}
	if !slices.Equal(got.ToDownload, want.ToDownload) {
		t.Errorf("ToDownload = %#v, want %#v", got.ToDownload, want.ToDownload)
	}
	if len(got.Conflicts) != len(want.Conflicts) {
		t.Fatalf("Conflicts = %#v, want %#v", got.Conflicts, want.Conflicts)
	}
	for i := range want.Conflicts {
		if got.Conflicts[i] != want.Conflicts[i] {
			t.Errorf("Conflicts[%d] = %#v, want %#v", i, got.Conflicts[i], want.Conflicts[i])
		}
	}
}

type planCase struct {
	name   string
	local  reconciler.Manifest
	remote reconciler.Manifest
	want   reconciler.PlanResult
}

func runPlanCases(t *testing.T, cases []planCase) {
	t.Helper()
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			checkPlan(t, reconciler.Plan(tc.local, tc.remote), tc.want)
		})
	}
}

// Row 1 of spec §7.1.4: neither side changed.
func TestUnchangedBothSidesSkips(t *testing.T) {
	runPlanCases(t, []planCase{
		{
			name:   "unchanged on both sides",
			local:  manifest(map[string]reconciler.Entry{"a.py": file("base", "base")}),
			remote: manifest(map[string]reconciler.Entry{"a.py": file("base", "")}),
			want:   reconciler.PlanResult{},
		},
		{
			name:   "identical never-synced files",
			local:  manifest(map[string]reconciler.Entry{"a.py": file("same", "")}),
			remote: manifest(map[string]reconciler.Entry{"a.py": file("same", "")}),
			want:   reconciler.PlanResult{},
		},
	})
}

// Row 2: local changed, cloud unchanged.
func TestLocalOnlyChangeUploads(t *testing.T) {
	runPlanCases(t, []planCase{
		{
			name:   "modified local file",
			local:  manifest(map[string]reconciler.Entry{"a.py": file("local-new", "base")}),
			remote: manifest(map[string]reconciler.Entry{"a.py": file("base", "")}),
			want:   reconciler.PlanResult{ToUpload: []string{"a.py"}},
		},
		{
			name: "multiple modified files are sorted",
			local: manifest(map[string]reconciler.Entry{
				"b.py": file("b-new", "b-base"),
				"a.py": file("a-new", "a-base"),
			}),
			remote: manifest(map[string]reconciler.Entry{
				"b.py": file("b-base", ""),
				"a.py": file("a-base", ""),
			}),
			want: reconciler.PlanResult{ToUpload: []string{"a.py", "b.py"}},
		},
	})
}

// Row 3: local unchanged, cloud changed.
func TestRemoteOnlyChangeDownloads(t *testing.T) {
	runPlanCases(t, []planCase{
		{
			name:   "modified remote file",
			local:  manifest(map[string]reconciler.Entry{"a.py": file("base", "base")}),
			remote: manifest(map[string]reconciler.Entry{"a.py": file("remote-new", "")}),
			want:   reconciler.PlanResult{ToDownload: []string{"a.py"}},
		},
		{
			name:   "nested remote path",
			local:  manifest(map[string]reconciler.Entry{"pkg/a.py": file("base", "base")}),
			remote: manifest(map[string]reconciler.Entry{"pkg/a.py": file("remote-new", "")}),
			want:   reconciler.PlanResult{ToDownload: []string{"pkg/a.py"}},
		},
	})
}

// Row 4: both sides changed to the same hash.
func TestBothChangedSameHashSkips(t *testing.T) {
	runPlanCases(t, []planCase{
		{
			name:   "identical concurrent edit",
			local:  manifest(map[string]reconciler.Entry{"a.py": file("same-new", "base")}),
			remote: manifest(map[string]reconciler.Entry{"a.py": file("same-new", "")}),
			want:   reconciler.PlanResult{},
		},
	})
}

// Row 5: both sides changed to different hashes.
func TestBothChangedDifferentHashCreatesConflict(t *testing.T) {
	local := manifest(map[string]reconciler.Entry{"a.py": file("local-new", "base")})
	remote := manifest(map[string]reconciler.Entry{"a.py": file("remote-new", "")})
	got := reconciler.Plan(local, remote)
	want := reconciler.PlanResult{Conflicts: []reconciler.Conflict{{
		Path:      "a.py",
		LocalSHA:  "local-new",
		RemoteSHA: "remote-new",
		BaseSHA:   "base",
	}}}
	checkPlan(t, got, want)
}

// Rows 6-9: the four deletion rows, plus the both-deleted and empty-hash
// tombstone variants.
func TestDeletedRows(t *testing.T) {
	runPlanCases(t, []planCase{
		{
			name:   "row 6 local deleted remote unchanged uploads delete",
			local:  manifest(map[string]reconciler.Entry{"a.py": deleted("base")}),
			remote: manifest(map[string]reconciler.Entry{"a.py": file("base", "")}),
			want:   reconciler.PlanResult{ToUpload: []string{"a.py"}},
		},
		{
			name:   "row 7 local unchanged remote deleted downloads delete",
			local:  manifest(map[string]reconciler.Entry{"a.py": file("base", "base")}),
			remote: manifest(map[string]reconciler.Entry{"a.py": deleted("")}),
			want:   reconciler.PlanResult{ToDownload: []string{"a.py"}},
		},
		{
			name:   "row 8 local deleted remote changed conflicts keeping remote",
			local:  manifest(map[string]reconciler.Entry{"a.py": deleted("base")}),
			remote: manifest(map[string]reconciler.Entry{"a.py": file("remote-new", "")}),
			want: reconciler.PlanResult{Conflicts: []reconciler.Conflict{{
				Path:      "a.py",
				LocalSHA:  "",
				RemoteSHA: "remote-new",
				BaseSHA:   "base",
			}}},
		},
		{
			name:   "row 9 local changed remote deleted conflicts without applying delete",
			local:  manifest(map[string]reconciler.Entry{"a.py": file("local-new", "base")}),
			remote: manifest(map[string]reconciler.Entry{"a.py": deleted("")}),
			want: reconciler.PlanResult{Conflicts: []reconciler.Conflict{{
				Path:      "a.py",
				LocalSHA:  "local-new",
				RemoteSHA: "",
				BaseSHA:   "base",
			}}},
		},
		{
			name:   "both sides deleted skips",
			local:  manifest(map[string]reconciler.Entry{"a.py": deleted("base")}),
			remote: manifest(map[string]reconciler.Entry{"a.py": deleted("")}),
			want:   reconciler.PlanResult{},
		},
		{
			name:   "empty local hash counts as a delete",
			local:  manifest(map[string]reconciler.Entry{"a.py": {SHA256: "", LastSyncedSHA256: "base"}}),
			remote: manifest(map[string]reconciler.Entry{"a.py": file("base", "")}),
			want:   reconciler.PlanResult{ToUpload: []string{"a.py"}},
		},
	})
}

func TestNewAndMissingPaths(t *testing.T) {
	runPlanCases(t, []planCase{
		{
			name:   "local missing downloads remote file",
			local:  manifest(map[string]reconciler.Entry{}),
			remote: manifest(map[string]reconciler.Entry{"new.py": file("remote-new", "")}),
			want:   reconciler.PlanResult{ToDownload: []string{"new.py"}},
		},
		{
			name:   "remote missing uploads local file",
			local:  manifest(map[string]reconciler.Entry{"new.py": file("local-new", "")}),
			remote: manifest(map[string]reconciler.Entry{}),
			want:   reconciler.PlanResult{ToUpload: []string{"new.py"}},
		},
		{
			name:   "local delete tombstone with remote missing skips",
			local:  manifest(map[string]reconciler.Entry{"gone.py": deleted("base")}),
			remote: manifest(map[string]reconciler.Entry{}),
			want:   reconciler.PlanResult{},
		},
		{
			name:   "remote delete tombstone with local missing skips",
			local:  manifest(map[string]reconciler.Entry{}),
			remote: manifest(map[string]reconciler.Entry{"gone.py": deleted("")}),
			want:   reconciler.PlanResult{},
		},
	})
}

func TestPlanIsDeterministic(t *testing.T) {
	localData := map[string]reconciler.Entry{
		"z/last.py":       file("z-new", "z-base"),
		"a/first.py":      file("a-base", "a-base"),
		"m/conflict.py":   file("m-local", "m-base"),
		"b/keep.py":       file("same", "base"),
		"d/local-only.py": file("l", ""),
	}
	remoteData := map[string]reconciler.Entry{
		"z/last.py":        file("z-base", ""),
		"a/first.py":       file("a-remote", ""),
		"m/conflict.py":    file("m-remote", ""),
		"b/keep.py":        file("same", ""),
		"c/remote-only.py": file("r", ""),
	}
	// Build the same logical manifests by inserting keys in different orders.
	build := func(order []string, data map[string]reconciler.Entry) reconciler.Manifest {
		entries := make(map[string]reconciler.Entry, len(order))
		for _, path := range order {
			entries[path] = data[path]
		}
		return manifest(entries)
	}
	forward := []string{"z/last.py", "a/first.py", "m/conflict.py", "b/keep.py", "d/local-only.py"}
	reverse := []string{"d/local-only.py", "b/keep.py", "m/conflict.py", "a/first.py", "z/last.py"}
	remoteOrder := []string{"z/last.py", "a/first.py", "m/conflict.py", "b/keep.py", "c/remote-only.py"}
	reverseRemoteOrder := []string{"c/remote-only.py", "b/keep.py", "m/conflict.py", "a/first.py", "z/last.py"}

	want := reconciler.PlanResult{
		ToUpload:   []string{"d/local-only.py", "z/last.py"},
		ToDownload: []string{"a/first.py", "c/remote-only.py"},
		Conflicts: []reconciler.Conflict{{
			Path:      "m/conflict.py",
			LocalSHA:  "m-local",
			RemoteSHA: "m-remote",
			BaseSHA:   "m-base",
		}},
	}

	for _, manifests := range [][2]reconciler.Manifest{
		{build(forward, localData), build(remoteOrder, remoteData)},
		{build(reverse, localData), build(reverseRemoteOrder, remoteData)},
	} {
		for i := 0; i < 25; i++ {
			checkPlan(t, reconciler.Plan(manifests[0], manifests[1]), want)
		}
	}
}

func TestReconcileHonorsContext(t *testing.T) {
	local := manifest(map[string]reconciler.Entry{"a.py": file("local-new", "base")})
	remote := manifest(map[string]reconciler.Entry{"a.py": file("base", "")})

	t.Run("cancelled context returns ctx err and no plan", func(t *testing.T) {
		ctx, cancel := context.WithCancel(context.Background())
		cancel()
		plan, err := reconciler.Reconcile(ctx, local, remote)
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("err = %v, want context.Canceled", err)
		}
		checkPlan(t, plan, reconciler.PlanResult{})
	})

	t.Run("expired deadline returns ctx err and no plan", func(t *testing.T) {
		ctx, cancel := context.WithDeadline(context.Background(), testPastTime())
		defer cancel()
		plan, err := reconciler.Reconcile(ctx, local, remote)
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("err = %v, want context.DeadlineExceeded", err)
		}
		checkPlan(t, plan, reconciler.PlanResult{})
	})

	t.Run("active context returns the same plan as Plan", func(t *testing.T) {
		plan, err := reconciler.Reconcile(context.Background(), local, remote)
		if err != nil {
			t.Fatalf("err = %v", err)
		}
		checkPlan(t, plan, reconciler.PlanResult{ToUpload: []string{"a.py"}})
	})
}
