from pathlib import Path

from workspace.models import SandboxSpec
from workspace.snapshot import WorkspaceSnapshotter
from workspace.swarm_merge import SwarmWorkspaceCoordinator


def test_worktree_path_consistency(tmp_path: Path) -> None:
    workspace_root = tmp_path / "ws1"
    snapshotter = WorkspaceSnapshotter(workspace_root)
    snapshotter.init()
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter, workspace_root, workspaces_root=tmp_path
    )

    agent = coordinator.create_agent_workspace("a")
    worktree = Path(agent.worktree_path)

    assert worktree == tmp_path / ".harness_worktrees" / "ws1" / "agent-a"
    git_file = worktree / ".git"
    assert git_file.is_file()
    gitdir_line = next(
        line
        for line in git_file.read_text(encoding="utf-8").splitlines()
        if line.startswith("gitdir:")
    )
    gitdir = Path(gitdir_line.split(":", 1)[1].strip())
    if not gitdir.is_absolute():
        gitdir = (worktree / gitdir).resolve()
    shadow_worktrees = (workspace_root / ".harness_git" / "worktrees").resolve()
    assert shadow_worktrees in gitdir.parents

    spec = SandboxSpec(
        workspace_id="ws1",
        workspaces_root=str(tmp_path),
        workdir=str(worktree),
    )
    assert Path(spec.workdir) == worktree
