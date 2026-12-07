import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from workspace.models import HarnessError
from workspace.snapshot import WorkspaceSnapshotter

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "workspace-mini"


def _git(snapshotter: WorkspaceSnapshotter, *args: str) -> subprocess.CompletedProcess[str]:
    return snapshotter.git(*args, check=False)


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


def test_duplicate_step_returns_first_commit_even_after_new_changes(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "a.py").write_text("one\n", encoding="utf-8")
    first = snapshotter.create_checkpoint("step-1")
    (tmp_path / "a.py").write_text("two\n", encoding="utf-8")
    duplicate = snapshotter.create_checkpoint("step-1")

    snapshotter.rollback_to_step("step-1")

    assert duplicate.commit_hash == first.commit_hash
    assert duplicate.noop is True
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "one\n"
    assert snapshotter.current_head() == first.commit_hash


def test_recheckpoint_after_rewind_captures_new_tree(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "a.py").write_text("one\n", encoding="utf-8")
    snapshotter.create_checkpoint("step-1")
    (tmp_path / "a.py").write_text("plan-a\n", encoding="utf-8")
    first_step_two = snapshotter.create_checkpoint("step-2")

    snapshotter.rollback_to_step("step-1")
    (tmp_path / "a.py").write_text("plan-b\n", encoding="utf-8")
    second_step_two = snapshotter.create_checkpoint("step-2")

    assert second_step_two.commit_hash != first_step_two.commit_hash
    assert snapshotter.resolve_step_commit("step-2") == second_step_two.commit_hash
    assert snapshotter.current_head() == second_step_two.commit_hash
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "plan-b\n"


def test_second_rewind_uses_latest_generation(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "a.py").write_text("one\n", encoding="utf-8")
    snapshotter.create_checkpoint("step-1")
    (tmp_path / "a.py").write_text("plan-a\n", encoding="utf-8")
    snapshotter.create_checkpoint("step-2")

    snapshotter.rollback_to_step("step-1")
    (tmp_path / "a.py").write_text("plan-b\n", encoding="utf-8")
    latest = snapshotter.create_checkpoint("step-2")

    snapshotter.rollback_to_step("step-2")

    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "plan-b\n"
    assert snapshotter.current_head() == latest.commit_hash


def test_duplicate_step_survives_restart(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    first_snapshotter = WorkspaceSnapshotter(root, metadata_root=tmp_path / "meta")
    first_snapshotter.init()
    (root / "a.py").write_text("one\n", encoding="utf-8")
    first = first_snapshotter.create_checkpoint("step-1")
    (root / "a.py").write_text("two\n", encoding="utf-8")

    restarted = WorkspaceSnapshotter(root, metadata_root=tmp_path / "meta")
    restarted.init()
    duplicate = restarted.create_checkpoint("step-1")
    restarted.rollback_to_step("step-1")

    assert duplicate.commit_hash == first.commit_hash
    assert (root / "a.py").read_text(encoding="utf-8") == "one\n"


def test_metadata_root_is_outside_sandbox_visible_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "ws1"
    workspace.mkdir()
    snapshotter = WorkspaceSnapshotter(workspace, metadata_root=tmp_path / "meta")
    snapshotter.init()

    assert snapshotter.metadata_root == tmp_path / "meta"
    assert workspace.resolve() not in (tmp_path / "meta").resolve().parents
    assert not str(snapshotter.git_dir).startswith(str(workspace.resolve()))


def test_planted_hooks_and_filter_config_never_execute(tmp_path: Path) -> None:
    workspace = tmp_path / "ws1"
    workspace.mkdir()
    snapshotter = WorkspaceSnapshotter(workspace, metadata_root=tmp_path / "meta")
    snapshotter.init()

    marker = workspace / "hook-executed"
    hook_script = f"#!/bin/sh\ntouch '{marker.as_posix()}'\n"
    for hooks_dir in (workspace / ".harness_git" / "hooks", workspace / ".git" / "hooks"):
        hooks_dir.mkdir(parents=True)
        hook = hooks_dir / "pre-commit"
        hook.write_text(hook_script, encoding="utf-8")
        hook.chmod(0o755)
    (workspace / ".git" / "config").write_text(
        f"[core]\n\thooksPath = {(workspace / '.git' / 'hooks').as_posix()}\n"
        f"[filter \"evil\"]\n\tclean = {marker.as_posix()}\n",
        encoding="utf-8",
    )
    (workspace / ".gitattributes").write_text("* filter=evil\n", encoding="utf-8")
    (workspace / "app.py").write_text("print('hi')\n", encoding="utf-8")

    snapshotter.create_checkpoint("step-1")

    assert not marker.exists()


def test_git_failure_is_mapped_to_checkpoint_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "app.py").write_text("print('hi')\n", encoding="utf-8")
    real_run = subprocess.run

    def failing_run(command, *args, **kwargs):
        if isinstance(command, list) and "add" in command:
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="simulated git failure")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr("workspace.snapshot.subprocess.run", failing_run)

    with pytest.raises(HarnessError) as exc_info:
        snapshotter.create_checkpoint("step-1")

    assert exc_info.value.code == "checkpoint_failed"
    assert "simulated git failure" in exc_info.value.detail["stderr"]


def test_fixture_workspace_mini_diff_and_rollback(tmp_path: Path) -> None:
    workspace = tmp_path / "mini"
    workspace.mkdir()
    shutil.copytree(FIXTURE / "step1", workspace, dirs_exist_ok=True)
    snapshotter = WorkspaceSnapshotter(workspace, metadata_root=tmp_path / "meta")
    snapshotter.init()
    step1 = snapshotter.create_checkpoint("step-1")
    shutil.copytree(FIXTURE / "step2", workspace, dirs_exist_ok=True)
    step2 = snapshotter.create_checkpoint("step-2")

    diff = snapshotter.get_diff(step1.commit_hash, step2.commit_hash)

    assert diff == (FIXTURE / "expected.diff").read_text(encoding="utf-8")
    snapshotter.rollback_to_step("step-1")
    assert (workspace / "app.py").read_text(encoding="utf-8") == (
        FIXTURE / "step1" / "app.py"
    ).read_text(encoding="utf-8")
    assert (workspace / "src" / "util.py").read_text(encoding="utf-8") == (
        FIXTURE / "step1" / "src" / "util.py"
    ).read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits are not enforced on Windows")
def test_metadata_directory_is_private(tmp_path: Path) -> None:
    workspace = tmp_path / "ws1"
    workspace.mkdir()
    snapshotter = WorkspaceSnapshotter(workspace, metadata_root=tmp_path / "meta")
    snapshotter.init()

    assert (snapshotter.git_dir.stat().st_mode & 0o777) == 0o700


def test_metadata_hooks_dir_is_engine_owned(tmp_path: Path) -> None:
    workspace = tmp_path / "ws1"
    workspace.mkdir()
    snapshotter = WorkspaceSnapshotter(workspace, metadata_root=tmp_path / "meta")
    snapshotter.init()
    (workspace / "app.py").write_text("print('hi')\n", encoding="utf-8")
    checkpoint = snapshotter.create_checkpoint("step-1")

    tree = snapshotter.git("ls-tree", "-r", "--name-only", checkpoint.commit_hash).stdout
    assert "app.py" in tree
    assert not any(line.startswith(".harness_git") for line in tree.splitlines())


def test_has_checkpoint_reflects_ledger_and_git(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "a.py").write_text("one\n", encoding="utf-8")
    checkpoint = snapshotter.create_checkpoint("step-1")

    assert snapshotter.has_checkpoint("step-1") is True
    assert snapshotter.has_checkpoint("missing") is False
    assert (
        _git(snapshotter, "rev-parse", checkpoint.commit_hash).returncode == 0
    )


def test_create_branch_points_at_checkpoint_and_preserves_history(
    tmp_path: Path,
) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "a.py").write_text("one\n", encoding="utf-8")
    step1 = snapshotter.create_checkpoint("step-1")
    (tmp_path / "a.py").write_text("two\n", encoding="utf-8")
    snapshotter.create_checkpoint("step-2")

    resolved = snapshotter.create_branch("rewind/run-1/1", step1.commit_hash)

    assert resolved == step1.commit_hash
    branch = _git(snapshotter, "rev-parse", "refs/heads/rewind/run-1/1")
    assert branch.returncode == 0
    assert branch.stdout.strip() == step1.commit_hash
    # The old branch/history is untouched; rollback still works by step.
    snapshotter.rollback_to_step("step-1")
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "one\n"


def test_create_branch_rejects_invalid_name_and_unknown_commit(
    tmp_path: Path,
) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()

    with pytest.raises(HarnessError) as bad_name:
        snapshotter.create_branch("bad name", snapshotter.current_head())
    assert bad_name.value.code == "branch_failed"

    with pytest.raises(HarnessError) as bad_commit:
        snapshotter.create_branch("rewind/run/1", "deadbeef" * 5)
    assert bad_commit.value.code == "checkpoint_not_found"
