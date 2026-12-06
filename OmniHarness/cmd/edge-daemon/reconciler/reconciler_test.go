package reconciler_test

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"runtime"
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

func writeTestFile(t *testing.T, path, content string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

func requireContent(t *testing.T, path, want string) {
	t.Helper()
	got, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != want {
		t.Fatalf("%s = %q, want %q", path, got, want)
	}
}

func TestApplyConflictRenamesLocalVersion(t *testing.T) {
	dir := t.TempDir()
	const localContent = "local version"
	writeTestFile(t, filepath.Join(dir, "a.py"), localContent)

	conflictPath, err := reconciler.ApplyConflict(dir, reconciler.Conflict{Path: "a.py"})
	if err != nil {
		t.Fatal(err)
	}
	if conflictPath != "a.py.local.conflict" {
		t.Fatalf("unexpected path %q", conflictPath)
	}
	if _, err := os.Stat(filepath.Join(dir, "a.py")); !os.IsNotExist(err) {
		t.Fatalf("local path still exists: err = %v", err)
	}
	requireContent(t, filepath.Join(dir, "a.py.local.conflict"), localContent)
}

func TestApplyConflictDoesNotOverwriteExistingConflict(t *testing.T) {
	cases := []struct {
		name     string
		existing []string
		want     string
	}{
		{
			name:     "base conflict exists uses dot one",
			existing: []string{"a.py.local.conflict"},
			want:     "a.py.local.conflict.1",
		},
		{
			name:     "base and dot one exist use dot two",
			existing: []string{"a.py.local.conflict", "a.py.local.conflict.1"},
			want:     "a.py.local.conflict.2",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			writeTestFile(t, filepath.Join(dir, "a.py"), "new local")
			for i, name := range tc.existing {
				writeTestFile(t, filepath.Join(dir, name), "existing "+name+" "+string(rune('0'+i)))
			}

			conflictPath, err := reconciler.ApplyConflict(dir, reconciler.Conflict{Path: "a.py"})
			if err != nil {
				t.Fatal(err)
			}
			if conflictPath != tc.want {
				t.Fatalf("conflict path = %q, want %q", conflictPath, tc.want)
			}
			if _, err := os.Stat(filepath.Join(dir, "a.py")); !os.IsNotExist(err) {
				t.Fatalf("local path still exists: err = %v", err)
			}
			requireContent(t, filepath.Join(dir, tc.want), "new local")
			for i, name := range tc.existing {
				requireContent(t, filepath.Join(dir, name), "existing "+name+" "+string(rune('0'+i)))
			}
		})
	}
}

func TestApplyConflictTreatsExistingConflictDirectoryAsOccupied(t *testing.T) {
	dir := t.TempDir()
	conflictDir := filepath.Join(dir, "a.py.local.conflict")
	if err := os.Mkdir(conflictDir, 0o755); err != nil {
		t.Fatal(err)
	}
	writeTestFile(t, filepath.Join(conflictDir, "sentinel"), "untouched")
	writeTestFile(t, filepath.Join(dir, "a.py"), "local")

	conflictPath, err := reconciler.ApplyConflict(dir, reconciler.Conflict{Path: "a.py"})
	if err != nil {
		t.Fatal(err)
	}
	if conflictPath != "a.py.local.conflict.1" {
		t.Fatalf("conflict path = %q, want a.py.local.conflict.1", conflictPath)
	}
	info, err := os.Lstat(conflictDir)
	if err != nil {
		t.Fatal(err)
	}
	if !info.IsDir() {
		t.Fatalf("%s is no longer a directory", conflictDir)
	}
	requireContent(t, filepath.Join(conflictDir, "sentinel"), "untouched")
	requireContent(t, filepath.Join(dir, "a.py.local.conflict.1"), "local")
}

func TestApplyConflictPreservesMode(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Windows does not report POSIX permission bits")
	}
	dir := t.TempDir()
	src := filepath.Join(dir, "a.py")
	if err := os.WriteFile(src, []byte("mode"), 0o640); err != nil {
		t.Fatal(err)
	}
	before, err := os.Stat(src)
	if err != nil {
		t.Fatal(err)
	}

	conflictPath, err := reconciler.ApplyConflict(dir, reconciler.Conflict{Path: "a.py"})
	if err != nil {
		t.Fatal(err)
	}
	after, err := os.Stat(filepath.Join(dir, conflictPath))
	if err != nil {
		t.Fatal(err)
	}
	if got, want := after.Mode().Perm(), before.Mode().Perm(); got != want {
		t.Fatalf("conflict mode = %o, want %o", got, want)
	}
	requireContent(t, filepath.Join(dir, conflictPath), "mode")
}

func TestApplyConflictRejectsPathEscape(t *testing.T) {
	cases := []struct {
		name string
		path string
	}{
		{name: "empty", path: ""},
		{name: "parent traversal", path: "../evil.py"},
		{name: "nested traversal", path: "pkg/../../evil.py"},
		{name: "dot dot", path: ".."},
		{name: "dot", path: "."},
		{name: "absolute posix", path: "/etc/passwd"},
		{name: "drive absolute", path: "C:/Windows/win.ini"},
		{name: "drive relative", path: "C:win.ini"},
		{name: "backslash", path: `pkg\evil.py`},
		{name: "NUL byte", path: "a\x00b.py"},
		{name: "double slash", path: "pkg//a.py"},
		{name: "trailing slash", path: "pkg/"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			writeTestFile(t, filepath.Join(dir, "keep.py"), "keep")

			conflictPath, err := reconciler.ApplyConflict(dir, reconciler.Conflict{Path: tc.path})
			if !errors.Is(err, reconciler.ErrUnsafePath) {
				t.Fatalf("err = %v, want ErrUnsafePath", err)
			}
			if conflictPath != "" {
				t.Fatalf("conflict path = %q, want empty", conflictPath)
			}
			entries, readErr := os.ReadDir(dir)
			if readErr != nil {
				t.Fatal(readErr)
			}
			if len(entries) != 1 || entries[0].Name() != "keep.py" {
				t.Fatalf("directory changed: %v", entries)
			}
			requireContent(t, filepath.Join(dir, "keep.py"), "keep")
		})
	}
}

func TestApplyConflictRejectsInvalidLocalDir(t *testing.T) {
	base := t.TempDir()
	writeTestFile(t, filepath.Join(base, "not-a-dir"), "x")

	if _, err := reconciler.ApplyConflict(filepath.Join(base, "missing"), reconciler.Conflict{Path: "a.py"}); !errors.Is(err, reconciler.ErrInvalidLocalDir) {
		t.Fatalf("missing dir err = %v, want ErrInvalidLocalDir", err)
	}
	if _, err := reconciler.ApplyConflict(filepath.Join(base, "not-a-dir"), reconciler.Conflict{Path: "a.py"}); !errors.Is(err, reconciler.ErrInvalidLocalDir) {
		t.Fatalf("regular file dir err = %v, want ErrInvalidLocalDir", err)
	}

	link := filepath.Join(base, "dir-link")
	if err := os.Symlink(base, link); err != nil {
		t.Skipf("symlink creation unavailable: %v", err)
	}
	if _, err := reconciler.ApplyConflict(link, reconciler.Conflict{Path: "a.py"}); !errors.Is(err, reconciler.ErrInvalidLocalDir) {
		t.Fatalf("symlinked dir err = %v, want ErrInvalidLocalDir", err)
	}
}

func TestApplyConflictMissingLocalFileReturnsError(t *testing.T) {
	cases := []struct {
		name string
		path string
	}{
		{name: "missing top level file", path: "missing.py"},
		{name: "missing nested file", path: "pkg/missing.py"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			conflictPath, err := reconciler.ApplyConflict(dir, reconciler.Conflict{Path: tc.path})
			if !errors.Is(err, reconciler.ErrLocalFileMissing) {
				t.Fatalf("err = %v, want ErrLocalFileMissing", err)
			}
			if conflictPath != "" {
				t.Fatalf("conflict path = %q, want empty", conflictPath)
			}
			entries, readErr := os.ReadDir(dir)
			if readErr != nil {
				t.Fatal(readErr)
			}
			if len(entries) != 0 {
				t.Fatalf("conflict artifacts created: %v", entries)
			}
		})
	}
}

func TestApplyConflictDoesNotFollowSymlink(t *testing.T) {
	t.Run("symlinked leaf", func(t *testing.T) {
		dir := t.TempDir()
		outside := t.TempDir()
		target := filepath.Join(outside, "target.py")
		writeTestFile(t, target, "outside")
		if err := os.Symlink(target, filepath.Join(dir, "link.py")); err != nil {
			t.Skipf("symlink creation unavailable: %v", err)
		}

		conflictPath, err := reconciler.ApplyConflict(dir, reconciler.Conflict{Path: "link.py"})
		if !errors.Is(err, reconciler.ErrUnsafePath) {
			t.Fatalf("err = %v, want ErrUnsafePath", err)
		}
		if conflictPath != "" {
			t.Fatalf("conflict path = %q, want empty", conflictPath)
		}
		requireContent(t, target, "outside")
		entries, readErr := os.ReadDir(dir)
		if readErr != nil {
			t.Fatal(readErr)
		}
		if len(entries) != 1 || entries[0].Name() != "link.py" {
			t.Fatalf("directory changed: %v", entries)
		}
	})

	t.Run("symlinked parent", func(t *testing.T) {
		dir := t.TempDir()
		outside := t.TempDir()
		writeTestFile(t, filepath.Join(outside, "a.py"), "outside")
		if err := os.Symlink(outside, filepath.Join(dir, "linked-dir")); err != nil {
			t.Skipf("symlink creation unavailable: %v", err)
		}

		conflictPath, err := reconciler.ApplyConflict(dir, reconciler.Conflict{Path: "linked-dir/a.py"})
		if !errors.Is(err, reconciler.ErrUnsafePath) {
			t.Fatalf("err = %v, want ErrUnsafePath", err)
		}
		if conflictPath != "" {
			t.Fatalf("conflict path = %q, want empty", conflictPath)
		}
		requireContent(t, filepath.Join(outside, "a.py"), "outside")
		if _, statErr := os.Stat(filepath.Join(outside, "a.py.local.conflict")); !os.IsNotExist(statErr) {
			t.Fatalf("conflict file created outside local dir: err = %v", statErr)
		}
	})
}

func TestManifestRootIsOrderIndependent(t *testing.T) {
	entries := map[string]reconciler.Entry{
		"a.py": {SHA256: "aa"},
		"b.py": {SHA256: "bb"},
	}
	forward := make(map[string]reconciler.Entry, len(entries))
	reverse := make(map[string]reconciler.Entry, len(entries))
	for _, path := range []string{"a.py", "b.py"} {
		forward[path] = entries[path]
	}
	for _, path := range []string{"b.py", "a.py"} {
		reverse[path] = entries[path]
	}

	const want = "c6657f9da902aae6a97aa8bbea4c244a545928a8824b33fa0306aa3e8c1b9dfc"
	if got := reconciler.ManifestRoot(manifest(forward)); got != want {
		t.Fatalf("forward root = %q, want %q", got, want)
	}
	if got := reconciler.ManifestRoot(manifest(reverse)); got != want {
		t.Fatalf("reverse root = %q, want %q", got, want)
	}
}

func TestManifestRootEmptyManifest(t *testing.T) {
	const want = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
	if got := reconciler.ManifestRoot(reconciler.Manifest{}); got != want {
		t.Fatalf("empty root = %q, want %q", got, want)
	}
	if got := reconciler.ManifestRoot(reconciler.Manifest{Entries: map[string]reconciler.Entry{}}); got != want {
		t.Fatalf("empty map root = %q, want %q", got, want)
	}
}

func TestManifestRootIncludesTombstones(t *testing.T) {
	const tombstoneRoot = "8ed07a0650952ee11132636907000367d946276a9898d08ad0abb7ef131ace99"
	const liveRoot = "403c4db6c8a7dc8fb19f628f5a17fd1275529d6f7b11aa3d91a1f28e183ba23d"

	tombstone := manifest(map[string]reconciler.Entry{"a.py": deleted("base")})
	if got := reconciler.ManifestRoot(tombstone); got != tombstoneRoot {
		t.Fatalf("tombstone root = %q, want %q", got, tombstoneRoot)
	}
	staleTombstone := manifest(map[string]reconciler.Entry{"a.py": {Deleted: true, SHA256: "stale"}})
	if got := reconciler.ManifestRoot(staleTombstone); got != tombstoneRoot {
		t.Fatalf("stale tombstone root = %q, want %q", got, tombstoneRoot)
	}
	live := manifest(map[string]reconciler.Entry{"a.py": {SHA256: "local-new"}})
	if got := reconciler.ManifestRoot(live); got != liveRoot {
		t.Fatalf("live root = %q, want %q", got, liveRoot)
	}
}
