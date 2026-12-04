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
    (tmp_path.parent / ".harness_worktrees" / tmp_path.name / "agent-a" / "app.py").write_text("value = 2\n")
    (tmp_path.parent / ".harness_worktrees" / tmp_path.name / "agent-b" / "app.py").write_text("value = 3\n")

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

    coordinator.cleanup_agent_workspace("alpha")
    coordinator.cleanup_agent_workspace("alpha")

    assert not Path(created.worktree_path).exists()
    assert coordinator.list_agent_workspaces() == []


def test_invalid_agent_id_is_rejected(tmp_path: Path) -> None:
    snapshotter = WorkspaceSnapshotter(tmp_path)
    snapshotter.init()
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        tmp_path,
        workspaces_root=tmp_path.parent,
    )

    with pytest.raises(HarnessError) as exc_info:
        coordinator.create_agent_workspace("../escape")

    assert exc_info.value.code == "invalid_agent_id"
    assert not (tmp_path.parent / "agent-..").exists()
    assert not (tmp_path.parent / "escape").exists()
