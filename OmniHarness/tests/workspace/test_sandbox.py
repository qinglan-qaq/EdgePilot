import asyncio
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from tests.support.fake_docker import FakeDocker, api_error
from workspace.models import HarnessError, SandboxSpec
from workspace.sandbox import SandboxManager


def _manager(tmp_path: Path, **kwargs) -> tuple[SandboxManager, FakeDocker]:
    docker = FakeDocker()
    docker.volumes.create("workspace_data")
    manager = SandboxManager(
        docker,
        workspaces_root=tmp_path,
        mounted_volumes={"workspace_data"},
        retry_sleep=lambda _seconds: None,
        **kwargs,
    )
    return manager, docker


@pytest.mark.asyncio
async def test_create_returns_running_sandbox(tmp_path: Path) -> None:
    manager, _docker = _manager(tmp_path)

    info = await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))
    info = await manager.start(info.sandbox_id)

    assert info.status == "running"
    assert info.workdir == (tmp_path / "ws1").as_posix()
    assert (tmp_path / "ws1").is_dir()


@pytest.mark.asyncio
async def test_start_retries_transient_readiness_probe(tmp_path: Path) -> None:
    manager, docker = _manager(tmp_path)
    info = await manager.create(
        SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path))
    )
    container = docker.containers.get(info.container_id)
    attempts: list[int] = []

    def flaky_reload() -> None:
        attempts.append(1)
        if len(attempts) < 3:
            # Docker Desktop/socket-proxy can be slow to expose the running
            # state; a transient reload failure must not fail start().
            raise TimeoutError("daemon still warming up")

    container.reload = flaky_reload  # type: ignore[method-assign]

    started = await manager.start(info.sandbox_id)

    assert started.status == "running"
    assert len(attempts) == 3


@pytest.mark.asyncio
async def test_stop_makes_sandbox_unavailable(tmp_path: Path) -> None:
    manager, _docker = _manager(tmp_path)
    info = await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))
    await manager.start(info.sandbox_id)

    await manager.stop(info.sandbox_id)

    with pytest.raises(HarnessError) as exc:
        await manager.get(info.sandbox_id)
    assert exc.value.code == "sandbox_not_found"


@pytest.mark.asyncio
async def test_create_rejects_spec_root_diverging_from_manager_root(tmp_path: Path) -> None:
    manager, _docker = _manager(tmp_path)
    other_root = tmp_path / "other"

    with pytest.raises(HarnessError) as exc:
        await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(other_root)))

    assert exc.value.code == "path_escape"
    assert not (other_root / "ws1").exists()


@pytest.mark.asyncio
async def test_create_merges_custom_labels_with_managed_defaults(tmp_path: Path) -> None:
    manager, docker = _manager(tmp_path)
    spec = SandboxSpec(
        workspace_id="ws1",
        workspaces_root=str(tmp_path),
        labels={"team": "edge", "omniharness.managed": "false"},
    )

    info = await manager.create(spec)

    container = docker.containers.get(info.container_id)
    assert container.labels["team"] == "edge"
    assert container.labels["omniharness.managed"] == "true"
    assert container.labels["omniharness.owner_pid"]


@pytest.mark.asyncio
async def test_stop_maps_container_failure_to_sandbox_stop_failed(tmp_path: Path) -> None:
    manager, docker = _manager(tmp_path)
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
    clock = [datetime(2026, 12, 4, tzinfo=timezone.utc)]
    manager, _docker = _manager(tmp_path, now=lambda: clock[0])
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
    clock = [datetime(2026, 12, 4, tzinfo=timezone.utc)]
    manager, docker = _manager(tmp_path, now=lambda: clock[0])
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
    clock = [datetime(2026, 12, 4, tzinfo=timezone.utc)]
    manager, docker = _manager(tmp_path, now=lambda: clock[0])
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
    manager, _docker = _manager(tmp_path)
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
    manager, _docker = _manager(tmp_path)
    info = await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))
    await manager.start(info.sandbox_id)

    def failing_rmtree(path, *args, **kwargs) -> None:
        raise OSError("locked")

    monkeypatch.setattr("workspace.paths._remove_tree_no_follow", failing_rmtree)

    with pytest.raises(HarnessError) as exc:
        await manager.stop(info.sandbox_id, remove_volume=True)

    assert exc.value.code == "sandbox_stop_failed"
    assert exc.value.message == "workspace cleanup failed"
    assert exc.value.retryable is True
    assert exc.value.detail["workspace_id"] == "ws1"
    assert await manager.list_active() == []


@pytest.mark.asyncio
async def test_create_uses_required_hardening_and_cpu_quota(tmp_path: Path) -> None:
    manager, docker = _manager(tmp_path)

    await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))

    kwargs = docker.containers.last_create_kwargs
    assert kwargs["cpu_quota"] == 200_000
    assert kwargs["cpu_period"] == 100_000
    assert "nano_cpus" not in kwargs
    assert kwargs["cap_drop"] == ["ALL"]
    assert kwargs["security_opt"] == ["no-new-privileges:true"]
    assert kwargs["read_only"] is True
    assert kwargs["tmpfs"] == {"/tmp": "rw,noexec,nosuid,size=64m"}
    assert kwargs["pids_limit"] == 256
    assert kwargs["mem_limit"] == "2g"
    assert kwargs["nofile" if "nofile" in kwargs else "ulimits"]
    assert "no-new-privileges" in kwargs["security_opt"][0]


@pytest.mark.asyncio
async def test_create_rejects_unmounted_custom_volume(tmp_path: Path) -> None:
    manager, _docker = _manager(tmp_path)
    spec = SandboxSpec(
        workspace_id="ws1",
        workspaces_root=str(tmp_path),
        volume_name="unmounted_volume",
    )

    with pytest.raises(HarnessError) as exc:
        await manager.create(spec)

    assert exc.value.code == "sandbox_create_failed"
    assert exc.value.detail["reason"] == "volume_not_mounted"


@pytest.mark.asyncio
async def test_allowlist_proxy_is_not_implemented(tmp_path: Path) -> None:
    manager, docker = _manager(tmp_path)
    spec = SandboxSpec(
        workspace_id="ws1",
        workspaces_root=str(tmp_path),
        network_disabled=False,
        network={"mode": "allowlist_proxy", "proxy_url": "http://egress:8888"},
    )

    with pytest.raises(HarnessError) as exc:
        await manager.create(spec)

    assert exc.value.code == "not_implemented"
    assert (
        exc.value.message
        == "allowlist_proxy is not implemented; use network=none"
    )
    # The rejection happens before any Docker interaction.
    assert docker.containers.create_calls == []


def test_allowlist_proxy_requires_proxy_url(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        SandboxSpec(
            workspace_id="ws1",
            workspaces_root=str(tmp_path),
            network_disabled=False,
            network={"mode": "allowlist_proxy"},
        )


@pytest.mark.asyncio
async def test_exec_rejects_reserved_exec_id_environment(tmp_path: Path) -> None:
    manager, _docker = _manager(tmp_path)
    info = await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))
    await manager.start(info.sandbox_id)

    with pytest.raises(HarnessError) as exc:
        await manager.exec_command(
            info.sandbox_id, ["true"], timeout_sec=1, env={"HARNESS_EXEC_ID": "attacker"}
        )

    assert exc.value.code == "invalid_argument"


@pytest.mark.asyncio
@pytest.mark.parametrize("relative_cwd", ["ws1/../ws2", "ws10"])
async def test_rejects_dotdot_and_prefix_sibling_cwd(
    tmp_path: Path, relative_cwd: str
) -> None:
    manager, _docker = _manager(tmp_path)
    info = await manager.create(
        SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path))
    )
    await manager.start(info.sandbox_id)

    with pytest.raises(HarnessError) as exc:
        await manager.exec_command(
            info.sandbox_id,
            ["true"],
            timeout_sec=1,
            cwd=(tmp_path / relative_cwd).as_posix(),
        )

    assert exc.value.code == "path_escape"


@pytest.mark.asyncio
async def test_docker_create_retries_flaky_api_errors(tmp_path: Path) -> None:
    manager, docker = _manager(tmp_path)
    docker.create_errors = [api_error(500), api_error(503)]

    info = await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))

    assert info.workspace_id == "ws1"
    assert len(docker.containers.create_calls) == 3


@pytest.mark.asyncio
async def test_externally_removed_container_maps_to_sandbox_not_found(tmp_path: Path) -> None:
    manager, docker = _manager(tmp_path)
    info = await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))
    docker.containers.items.pop(info.container_id)

    with pytest.raises(HarnessError) as exc:
        await manager.get(info.sandbox_id)
    assert exc.value.code == "sandbox_not_found"

    with pytest.raises(HarnessError) as exc:
        await manager.stop(info.sandbox_id)
    assert exc.value.code == "sandbox_not_found"
    assert await manager.list_active() == []


@pytest.mark.asyncio
async def test_labeled_orphan_is_reclaimed_by_a_new_manager(tmp_path: Path) -> None:
    clock = [datetime(2026, 12, 4, tzinfo=timezone.utc)]
    first, docker = _manager(tmp_path, now=lambda: clock[0])
    info = await first.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))
    await first.start(info.sandbox_id)

    second = SandboxManager(
        docker,
        workspaces_root=tmp_path,
        mounted_volumes={"workspace_data"},
        retry_sleep=lambda _seconds: None,
        now=lambda: clock[0] + timedelta(hours=2),
    )
    report = await second.reclaim_expired(ttl_sec=60)

    assert info.sandbox_id in report.removed
    assert docker.containers.get(info.container_id).status == "removed"


@pytest.mark.asyncio
async def test_get_refreshes_last_used_label(tmp_path: Path) -> None:
    clock = [datetime(2026, 12, 4, tzinfo=timezone.utc)]
    manager, docker = _manager(tmp_path, now=lambda: clock[0])
    info = await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))
    await manager.start(info.sandbox_id)
    container = docker.containers.get(info.container_id)
    before = container.labels["omniharness.last_used_at"]
    clock[0] += timedelta(minutes=5)

    await manager.get(info.sandbox_id)

    assert container.labels["omniharness.last_used_at"] != before


@pytest.mark.asyncio
async def test_registry_survives_concurrent_create_list_stop(tmp_path: Path) -> None:
    manager, _docker = _manager(tmp_path)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        async def run() -> None:
            info = await manager.create(
                SandboxSpec(workspace_id=f"ws{index}", workspaces_root=str(tmp_path))
            )
            await manager.start(info.sandbox_id)
            await manager.list_active()
            await manager.stop(info.sandbox_id)

        try:
            asyncio.run(run())
        except BaseException as exc:  # pragma: no cover - failure detail
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert await manager.list_active() == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits are not enforced on Windows")
@pytest.mark.asyncio
async def test_workspace_directory_is_private(tmp_path: Path) -> None:
    manager, _docker = _manager(tmp_path)

    await manager.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))

    assert ((tmp_path / "ws1").stat().st_mode & 0o777) == 0o700


@pytest.mark.asyncio
async def test_worktree_workdir_symlink_is_rejected(tmp_path: Path) -> None:
    import os
    import subprocess

    manager, _docker = _manager(tmp_path)
    worktrees = tmp_path / ".harness_worktrees" / "ws1"
    worktrees.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = worktrees / "agent-a"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        if os.name != "nt":
            pytest.skip(reason="host cannot create a directory symlink")
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True
        )
        if completed.returncode != 0:
            pytest.skip(reason="host cannot create a directory junction")
    spec = SandboxSpec(
        workspace_id="ws1",
        workspaces_root=str(tmp_path),
        workdir=link.as_posix(),
    )

    with pytest.raises(HarnessError) as exc:
        await manager.create(spec)

    assert exc.value.code == "path_escape"


@pytest.mark.asyncio
async def test_last_used_survives_restart_via_state_ledger(tmp_path: Path) -> None:
    clock = [datetime(2026, 12, 4, tzinfo=timezone.utc)]
    docker = FakeDocker()
    docker.volumes.create("workspace_data")
    first = SandboxManager(
        docker,
        workspaces_root=tmp_path,
        mounted_volumes={"workspace_data"},
        retry_sleep=lambda _seconds: None,
        now=lambda: clock[0],
        state_root=tmp_path / "state",
    )
    info = await first.create(SandboxSpec(workspace_id="ws1", workspaces_root=str(tmp_path)))
    await first.start(info.sandbox_id)
    clock[0] += timedelta(minutes=5)
    await first.get(info.sandbox_id)

    clock[0] += timedelta(minutes=7)
    restarted = SandboxManager(
        docker,
        workspaces_root=tmp_path,
        mounted_volumes={"workspace_data"},
        retry_sleep=lambda _seconds: None,
        now=lambda: clock[0],
        state_root=tmp_path / "state",
    )
    report = await restarted.reclaim_expired(ttl_sec=10 * 60)

    assert report.removed == []
