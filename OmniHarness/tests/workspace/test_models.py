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
    assert spec.workdir == str(worktree)
