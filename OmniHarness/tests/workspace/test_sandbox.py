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

    assert report.scanned == 2
    assert idle.sandbox_id in report.removed
    assert (await manager.get(busy.sandbox_id)).status == "running"


@pytest.mark.asyncio
async def test_reclaim_expired_records_stop_errors_and_continues(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.volumes.create("workspace_data")
    clock = [datetime(2026, 12, 4, tzinfo=timezone.utc)]
    manager = SandboxManager(docker, workspaces_root=tmp_path, now=lambda: clock[0])
    healthy = await manager.create(SandboxSpec(workspace_id="healthy", workspaces_root=str(tmp_path)))
    await manager.start(healthy.sandbox_id)
    broken = await manager.create(SandboxSpec(workspace_id="broken", workspaces_root=str(tmp_path)))
    await manager.start(broken.sandbox_id)
    broken_container = docker.containers.get(broken.container_id)

    def failing_stop(timeout: int = 10) -> None:
        raise RuntimeError("stop boom")

    broken_container.stop = failing_stop  # type: ignore[method-assign]
    clock[0] += timedelta(hours=2)

    report = await manager.reclaim_expired(ttl_sec=60)

    assert report.scanned == 2
    assert healthy.sandbox_id in report.removed
    assert len(report.errors) == 1
    assert report.errors[0]["sandbox_id"] == broken.sandbox_id


@pytest.mark.asyncio
async def test_reclaim_expired_keeps_shared_volume(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.volumes.create("workspace_data")
    clock = [datetime(2026, 12, 4, tzinfo=timezone.utc)]
    manager = SandboxManager(docker, workspaces_root=tmp_path, now=lambda: clock[0])
    info = await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))
    await manager.start(info.sandbox_id)
    clock[0] += timedelta(seconds=1)

    report = await manager.reclaim_expired(ttl_sec=0, remove_volumes=True)

    assert report.removed == [info.sandbox_id]
    assert "workspace_data" in docker.volumes.items
    assert not (tmp_path / "ws1").exists()
    with pytest.raises(HarnessError) as exc:
        await manager.get(info.sandbox_id)
    assert exc.value.code == "sandbox_not_found"


@pytest.mark.asyncio
async def test_quota_exceeded_blocks_exec(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.volumes.create("workspace_data")
    manager = SandboxManager(docker, workspaces_root=tmp_path)
    spec = SandboxSpec(
        workspace_id="ws1",
        workspaces_root=str(tmp_path),
        limits={"disk_quota_mb": 1},
    )
    info = await manager.create(spec)
    (tmp_path / "ws1" / "big.bin").write_bytes(b"x" * (2 * 1024 * 1024))

    with pytest.raises(HarnessError) as exc:
        await manager.exec_command(info.sandbox_id, ["true"], timeout_sec=1)
    assert exc.value.code == "quota_exceeded"


@pytest.mark.asyncio
async def test_stop_cleanup_failure_drops_entry_before_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = FakeDocker()
    docker.volumes.create("workspace_data")
    manager = SandboxManager(docker, workspaces_root=tmp_path)
    info = await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))
    await manager.start(info.sandbox_id)

    def failing_rmdir(self: Path) -> None:
        raise OSError("locked")

    monkeypatch.setattr(Path, "rmdir", failing_rmdir)

    with pytest.raises(HarnessError) as exc:
        await manager.stop(info.sandbox_id, remove_volume=True)

    assert exc.value.code == "sandbox_stop_failed"
    assert exc.value.message == "workspace cleanup failed"
    assert exc.value.retryable is True
    assert exc.value.detail["workspace_id"] == "ws1"
    assert await manager.list_active() == []
