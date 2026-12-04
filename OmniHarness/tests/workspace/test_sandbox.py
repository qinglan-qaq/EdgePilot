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


@pytest.mark.asyncio
async def test_create_rejects_spec_root_diverging_from_manager_root(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.volumes.create("workspace_data")
    manager = SandboxManager(docker, workspaces_root=tmp_path)
    other_root = tmp_path / "other"

    with pytest.raises(HarnessError) as exc:
        await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(other_root)))

    assert exc.value.code == "path_escape"
    assert not (other_root / "ws1").exists()


@pytest.mark.asyncio
async def test_create_merges_custom_labels_with_managed_defaults(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.volumes.create("workspace_data")
    manager = SandboxManager(docker, workspaces_root=tmp_path)
    spec = SandboxSpec(
        workspace_id="ws1",
        workspaces_root=str(tmp_path),
        labels={"team": "edge", "omniharness.managed": "false"},
    )

    info = await manager.create(spec)

    container = docker.containers.get(info.container_id)
    assert container.labels["team"] == "edge"
    assert container.labels["omniharness.managed"] == "true"


@pytest.mark.asyncio
async def test_stop_maps_container_failure_to_sandbox_stop_failed(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.volumes.create("workspace_data")
    manager = SandboxManager(docker, workspaces_root=tmp_path)
    info = await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))
    container = docker.containers.get(info.container_id)

    def failing_stop(timeout: int = 10) -> None:
        raise RuntimeError("boom")

    container.stop = failing_stop  # type: ignore[method-assign]

    with pytest.raises(HarnessError) as exc:
        await manager.stop(info.sandbox_id)

    assert exc.value.code == "sandbox_stop_failed"
    assert exc.value.retryable is True
    assert "boom" in exc.value.detail["cause"]
