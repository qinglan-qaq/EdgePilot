from datetime import datetime, timedelta, timezone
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


@pytest.mark.asyncio
async def test_reclaim_expired_removes_only_idle(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.volumes.create("workspace_data")
    clock = [datetime(2026, 12, 4, tzinfo=timezone.utc)]
    manager = SandboxManager(docker, workspaces_root=tmp_path, now=lambda: clock[0])
    idle = await manager.create(SandboxSpec(workspace_id="idle", workspaces_root=str(tmp_path)))
    await manager.start(idle.sandbox_id)
    clock[0] += timedelta(hours=2)
    busy = await manager.create(SandboxSpec(workspace_id="busy", workspaces_root=str(tmp_path)))
    await manager.start(busy.sandbox_id)

    report = await manager.reclaim_expired(ttl_sec=60)

    assert idle.sandbox_id in report.removed
    assert (await manager.get(busy.sandbox_id)).status == "running"


def test_usage_bytes_sums_workspace_and_worktrees(tmp_path: Path) -> None:
    docker = FakeDocker()
    manager = SandboxManager(docker, workspaces_root=tmp_path)
    workspace = tmp_path / "ws1"
    worktrees = tmp_path / ".harness_worktrees" / "ws1"
    workspace.mkdir(parents=True)
    worktrees.mkdir(parents=True)
    (workspace / "a.txt").write_bytes(b"12345")
    (worktrees / "b.txt").write_bytes(b"123")

    assert manager._usage_bytes("ws1") == 8
