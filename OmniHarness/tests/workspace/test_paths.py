from pathlib import Path

from workspace.models import SandboxSpec


def test_worktree_path_consistency(tmp_path: Path) -> None:
    worktree = tmp_path / ".harness_worktrees" / "ws1" / "agent-a"
    spec = SandboxSpec(
        workspace_id="ws1",
        workspaces_root=str(tmp_path),
        workdir=str(worktree),
    )
    assert Path(spec.workdir) == worktree
