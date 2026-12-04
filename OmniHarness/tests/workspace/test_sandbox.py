from pathlib import Path

import pytest

from tests.support.fake_docker import FakeDocker
from workspace.models import HarnessError, SandboxSpec
from workspace.sandbox import SandboxManager


@pytest.mark.asyncio
async def test_create_returns_running_sandbox(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.volumes.create("workspace_data")
    manager = SandboxManager(docker, workspaces_root=tmp_path)

    info = await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))
    info = await manager.start(info.sandbox_id)

    assert info.status == "running"
    assert info.workdir == (tmp_path / "ws1").as_posix()
    assert (tmp_path / "ws1").is_dir()


@pytest.mark.asyncio
async def test_stop_makes_sandbox_unavailable(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.volumes.create("workspace_data")
    manager = SandboxManager(docker, workspaces_root=tmp_path)
    info = await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))
    await manager.start(info.sandbox_id)

    await manager.stop(info.sandbox_id)

    with pytest.raises(HarnessError) as exc:
        await manager.get(info.sandbox_id)
    assert exc.value.code == "sandbox_not_found"
