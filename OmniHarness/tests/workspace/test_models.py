from pathlib import Path

import pytest
from pydantic import ValidationError

from workspace.models import SandboxSpec


def test_rejects_workdir_outside_allowed_roots(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        SandboxSpec(
            workspace_id="ws1",
            workspaces_root=str(tmp_path),
            workdir="/tmp/evil",
        )


def test_accepts_agent_worktree_root(tmp_path: Path) -> None:
    worktree = tmp_path / ".harness_worktrees" / "ws1" / "agent-a"
    spec = SandboxSpec(
        workspace_id="ws1",
        workspaces_root=str(tmp_path),
        workdir=str(worktree),
    )
    assert spec.workdir == worktree.as_posix()


def test_rejects_workdir_with_parent_traversal(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        SandboxSpec(
            workspace_id="ws1",
            workspaces_root=str(tmp_path),
            workdir=f"{tmp_path}/ws1/../evil",
        )


def test_rejects_third_root(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        SandboxSpec(
            workspace_id="ws1",
            workspaces_root=str(tmp_path),
            workdir=str(tmp_path / "other" / "ws1"),
        )


def test_rejects_extra_field(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        SandboxSpec(
            workspace_id="ws1",
            workspaces_root=str(tmp_path),
            unexpected_field="x",
        )
