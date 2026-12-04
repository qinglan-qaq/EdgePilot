import subprocess
from pathlib import Path

import pytest

from workspace.models import HarnessError
from workspace.snapshot import WorkspaceSnapshotter


def _git(snapshotter: WorkspaceSnapshotter, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "git",
            f"--git-dir={snapshotter.git_dir}",
            f"--work-tree={snapshotter.workspace_dir}",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def test_checkpoint_without_changes_is_noop(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    first = snapshotter.create_checkpoint("step-1")

    second = snapshotter.create_checkpoint("step-1")

    assert second.noop is True
    assert second.commit_hash == first.commit_hash


def test_checkpoint_with_changes_creates_commit(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    baseline = snapshotter.init()
    (tmp_path / "file.txt").write_text("hello\n", encoding="utf-8")

    checkpoint = snapshotter.create_checkpoint("step-1")

    assert checkpoint.noop is False
    assert checkpoint.parent_hash == baseline
    assert checkpoint.commit_hash != baseline
    assert snapshotter.current_head() == checkpoint.commit_hash


def test_init_excludes_harness_dirs_and_preserves_user_git(tmp_path: Path) -> None:
    marker = tmp_path / ".git" / "HEAD"
    marker.parent.mkdir()
    marker.write_text("ref: refs/heads/user\n", encoding="utf-8")
    logs = tmp_path / ".harness_logs"
    logs.mkdir()
    (logs / "run.log").write_text("log\n", encoding="utf-8")

    snapshotter = WorkspaceSnapshotter(tmp_path)
    baseline = snapshotter.init()
    (tmp_path / "app.py").write_text("print('hi')\n", encoding="utf-8")
    checkpoint = snapshotter.create_checkpoint("step-1")

    for commit in (baseline, checkpoint.commit_hash):
        tree = _git(snapshotter, "ls-tree", "-r", "--name-only", commit).stdout.splitlines()
        assert not any(path == ".harness_git" or path.startswith(".harness_git/") for path in tree)
        assert not any(path == ".harness_logs" or path.startswith(".harness_logs/") for path in tree)

    assert "app.py" in _git(snapshotter, "ls-tree", "-r", "--name-only", checkpoint.commit_hash).stdout
    assert marker.read_text(encoding="utf-8") == "ref: refs/heads/user\n"


def test_create_checkpoint_hash_matches_checkpoint(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "file.txt").write_text("hello\n", encoding="utf-8")

    checkpoint = snapshotter.create_checkpoint("step-1")

    assert snapshotter.create_checkpoint_hash("step-1") == checkpoint.commit_hash


def test_checkpoint_rollback_multi_step(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "custom").write_text("keep")
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "a.py").write_text("one\n")
    step1 = snapshotter.create_checkpoint("step-1")
    (tmp_path / "a.py").write_text("two\n")
    snapshotter.create_checkpoint("step-2")

    snapshotter.rollback_to_step("step-1")

    assert (tmp_path / "a.py").read_text() == "one\n"
    assert snapshotter.current_head() == step1.commit_hash
    assert (tmp_path / ".git" / "custom").read_text() == "keep"
    diff = snapshotter.get_diff(step1.commit_hash, snapshotter.current_head())
    assert diff == ""


def test_rollback_to_unknown_step_raises_checkpoint_not_found(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()

    with pytest.raises(HarnessError) as exc_info:
        snapshotter.rollback_to_step("missing-step")

    assert exc_info.value.code == "checkpoint_not_found"


def test_rollback_rejects_unknown_hash_and_tree_hash(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "a.py").write_text("one\n", encoding="utf-8")
    snapshotter.create_checkpoint("step-1")
    tree_hash = _git(snapshotter, "rev-parse", "HEAD^{tree}").stdout.strip()

    for bad_hash in ("deadbeef" * 5, tree_hash):
        with pytest.raises(HarnessError) as exc_info:
            snapshotter.rollback_to(bad_hash)
        assert exc_info.value.code == "checkpoint_not_found"


def test_get_diff_rejects_unknown_hash(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()

    with pytest.raises(HarnessError) as exc_info:
        snapshotter.get_diff("", "deadbeef" * 5)

    assert exc_info.value.code == "checkpoint_not_found"


def test_get_diff_with_empty_from_hash_shows_new_file(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "a.py").write_text("one\n", encoding="utf-8")
    checkpoint = snapshotter.create_checkpoint("step-1")

    diff = snapshotter.get_diff("", checkpoint.commit_hash)

    assert diff.startswith("diff --git")
    assert "+one" in diff


def test_rollback_to_duplicate_step_uses_newest_checkpoint(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "a.py").write_text("one\n", encoding="utf-8")
    snapshotter.create_checkpoint("step-1")
    (tmp_path / "a.py").write_text("two\n", encoding="utf-8")
    newest = snapshotter.create_checkpoint("step-1")

    snapshotter.rollback_to_step("step-1")

    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "two\n"
    assert snapshotter.current_head() == newest.commit_hash
