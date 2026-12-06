import subprocess
import sys
from pathlib import Path

import pytest

from workspace.models import SandboxSpec
from workspace.snapshot import WorkspaceSnapshotter
from workspace.swarm_merge import SwarmWorkspaceCoordinator

CONTAINER_ROOT = "/data/workspaces"


def test_worktree_gitdir_points_to_engine_private_metadata(tmp_path: Path) -> None:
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
    assert snapshotter.git_dir.resolve() in gitdir.parents
    assert workspace_root.resolve() not in gitdir.parents

    spec = SandboxSpec(
        workspace_id="ws1",
        workspaces_root=str(tmp_path),
        workdir=str(worktree),
    )
    assert Path(spec.workdir) == worktree


@pytest.mark.docker
@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform == "win32",
    reason="named-volume rows are only observable inside the Linux engine container",
)
async def test_engine_sandbox_shared_volume_path(tmp_path: Path) -> None:
    import docker

    from workspace.sandbox import SandboxManager

    tag = "omniharness/workspace:test"
    subprocess.run(
        ["docker", "build", "-t", tag, "-f", "workspace/Dockerfile.workspace", "."],
        check=True,
        cwd=Path(__file__).parents[2],
    )
    client = docker.from_env()
    volume = "workspace_data_path_test"
    try:
        client.volumes.create(volume)
    except docker.errors.APIError:
        pass
    manager = SandboxManager(client, workspaces_root=Path(CONTAINER_ROOT), mounted_volumes={volume})
    client.containers.run(
        tag,
        command=[
            "sh",
            "-c",
            "mkdir -p /data/workspaces/ws-path && chown 10001:10001 /data/workspaces/ws-path",
        ],
        user="0:0",
        volumes={volume: {"bind": "/data/workspaces", "mode": "rw"}},
        remove=True,
        network_disabled=True,
    )
    spec = SandboxSpec(
        workspace_id="ws-path",
        workspaces_root=CONTAINER_ROOT,
        image=tag,
        volume_name=volume,
    )
    info = await manager.create(spec)
    info = await manager.start(info.sandbox_id)
    try:
        written = await manager.exec_command(
            info.sandbox_id,
            ["sh", "-c", "pwd; echo hi > marker.txt; cat marker.txt"],
            timeout_sec=10,
        )
        assert written.exit_code == 0
        assert written.stdout.splitlines()[0] == CONTAINER_ROOT + "/ws-path"
        assert written.stdout.splitlines()[1] == "hi"
        same_path = await manager.exec_command(
            info.sandbox_id,
            ["sh", "-c", f"test -f {CONTAINER_ROOT}/ws-path/marker.txt"],
            timeout_sec=10,
        )
        assert same_path.exit_code == 0
    finally:
        await manager.stop(info.sandbox_id, remove_volume=True)
        client.volumes.get(volume).remove()
