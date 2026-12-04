import subprocess
from pathlib import Path

import pytest

from workspace.models import HarnessError
from workspace.snapshot import WorkspaceSnapshotter
from workspace.swarm_merge import SwarmWorkspaceCoordinator


def test_two_agents_same_file_conflict(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    (tmp_path / "app.py").write_text("value = 1\n")
    base = snapshotter.create_checkpoint("base")
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )
    a = coordinator.create_agent_workspace("a")
    b = coordinator.create_agent_workspace("b")
    (Path(a.worktree_path) / "app.py").write_text("value = 2\n")
    (Path(b.worktree_path) / "app.py").write_text("value = 3\n")

    first = coordinator.merge_agent_branch("a")
    second = coordinator.merge_agent_branch("b")

    assert first.status == "merged"
    assert first.merge_commit is not None
    assert second.status == "conflict"
    assert second.rolled_back is True
    assert "app.py" in second.conflict_files
    assert "<<<<<<<" in second.conflict_blocks["app.py"]
    assert snapshotter.current_head() == first.merge_commit
    assert (tmp_path / "app.py").read_text() == "value = 2\n"
    assert a.base_hash == base.commit_hash
    assert b.base_hash == base.commit_hash


def test_merge_without_agent_changes_is_noop(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    base = snapshotter.init()
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )
    coordinator.create_agent_workspace("idle")

    result = coordinator.merge_agent_branch("idle")

    assert result.status == "noop"
    assert result.pre_merge_hash == base
    assert snapshotter.current_head() == base


def test_create_list_and_cleanup_agent_workspaces(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )

    created = coordinator.create_agent_workspace("alpha")
    listed = coordinator.list_agent_workspaces()

    assert created.branch == "agent/alpha"
    assert Path(created.worktree_path).is_dir()
    assert [workspace.agent_id for workspace in listed] == ["alpha"]
    assert listed[0].branch == "agent/alpha"

    head_before = snapshotter.current_head()
    status_before = snapshotter.git("status", "--porcelain").stdout

    coordinator.cleanup_agent_workspace("alpha")
    coordinator.cleanup_agent_workspace("alpha")

    assert not Path(created.worktree_path).exists()
    assert coordinator.list_agent_workspaces() == []
    assert snapshotter.current_head() == head_before
    assert snapshotter.git("status", "--porcelain").stdout == status_before


def test_verify_cmd_is_not_executed_in_task_7(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )
    created = coordinator.create_agent_workspace("a")
    (Path(created.worktree_path) / "app.py").write_text("v2\n")
    marker = tmp_path / "verify-marker"

    result = coordinator.merge_agent_branch("a", verify_cmd=f'touch "{marker}"')

    assert result.status == "merged"
    assert not marker.exists()


def test_worktree_with_foreign_gitdir_is_rejected(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    host = tmp_path.parent / f"{tmp_path.name}-host.git"
    subprocess.run(["git", "init", "--bare", str(host)], check=True, capture_output=True)
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )
    created = coordinator.create_agent_workspace("evil")
    gitfile = Path(created.worktree_path, ".git")
    gitfile.unlink()
    gitfile.write_text(f"gitdir: {host.as_posix()}\n")

    with pytest.raises(HarnessError) as exc_info:
        coordinator.merge_agent_branch("evil")

    assert exc_info.value.code == "path_escape"


def test_workspace_dir_outside_workspaces_root_is_rejected(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()

    with pytest.raises(HarnessError) as exc_info:
        SwarmWorkspaceCoordinator(
            snapshotter,
            tmp_path,
            workspaces_root=tmp_path.parent / "elsewhere",
        )

    assert exc_info.value.code == "path_escape"


def test_conflict_blocks_total_is_capped(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    for name in ("big1.txt", "big2.txt"):
        (tmp_path / name).write_text("base\n" * 2000)
    snapshotter.create_checkpoint("base")
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )
    a = coordinator.create_agent_workspace("a")
    b = coordinator.create_agent_workspace("b")
    for created, line in ((a, "a\n"), (b, "b\n")):
        for name in ("big1.txt", "big2.txt"):
            (Path(created.worktree_path) / name).write_text(line * 2000)

    assert coordinator.merge_agent_branch("a").status == "merged"
    second = coordinator.merge_agent_branch("b")

    assert second.status == "conflict"
    assert set(second.conflict_blocks) == {"big1.txt", "big2.txt"}
    assert sum(len(block) for block in second.conflict_blocks.values()) <= 16 * 1024


def test_invalid_agent_id_is_rejected(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )

    with pytest.raises(HarnessError) as exc_info:
        coordinator.create_agent_workspace("../../escape")

    assert exc_info.value.code == "invalid_agent_id"
    assert not coordinator.worktrees_root.exists()
