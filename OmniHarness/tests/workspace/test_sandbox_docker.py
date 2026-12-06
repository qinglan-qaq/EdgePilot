from __future__ import annotations

import asyncio
import subprocess
import sys
import uuid
from pathlib import Path

import docker
import pytest

from workspace.models import SandboxSpec
from workspace.sandbox import SandboxManager

pytestmark = pytest.mark.docker

# SandboxManager always mounts the named volume at /data/workspaces. Windows
# Docker Desktop cannot map a host tmp_path into that Linux path, so the test
# uses the container path as its manager root there.
CONTAINER_ROOT = "/data/workspaces"


@pytest.fixture(scope="module")
def image() -> str:
    tag = "omniharness/workspace:test"
    subprocess.run(
        ["docker", "build", "-t", tag, "-f", "workspace/Dockerfile.workspace", "."],
        check=True,
        cwd=Path(__file__).parents[2],
    )
    return tag


def _manager(client, volume: str, root: Path) -> SandboxManager:
    return SandboxManager(client, workspaces_root=root, mounted_volumes={volume})


def _chown_workspace(client, image: str, volume: str, workspace_id: str) -> None:
    """Emulate the deployment init job that hands the volume to UID 10001."""
    client.containers.run(
        image,
        command=[
            "sh",
            "-c",
            f"mkdir -p /data/workspaces/{workspace_id} && chown 10001:10001 /data/workspaces/{workspace_id}",
        ],
        user="0:0",
        volumes={volume: {"bind": "/data/workspaces", "mode": "rw"}},
        remove=True,
        network_disabled=True,
    )


@pytest.mark.asyncio
async def test_exec_timeout_kills_process_group(image: str, tmp_path: Path) -> None:
    client = docker.from_env()
    volume = "workspace_data_test"
    try:
        client.volumes.create(volume)
    except docker.errors.APIError:
        pass
    root = tmp_path if sys.platform != "win32" else Path(CONTAINER_ROOT)
    workspace_id = f"ws{uuid.uuid4().hex[:8]}"
    manager = _manager(client, volume, root)
    spec = SandboxSpec(
        workspace_id=workspace_id,
        workspaces_root=str(root),
        image=image,
        volume_name=volume,
    )
    info = await manager.create(spec)
    await manager.start(info.sandbox_id)
    timeout_task = asyncio.create_task(
        manager.exec_command(
            info.sandbox_id,
            "sh -c 'sleep 60 & wait'",
            timeout_sec=5,
        )
    )
    try:
        observed = False
        for _ in range(20):
            probe = await manager.exec_command(
                info.sandbox_id,
                ["sh", "-c", "ps -eo args | grep 'sleep 60' | grep -v grep || true"],
                timeout_sec=1,
            )
            if "sleep 60" in probe.stdout:
                observed = True
                break
            await asyncio.sleep(0.1)
        assert observed is True

        result = await timeout_task
        assert result.timed_out is True
        assert result.exit_code == 124
        assert not result.detail.get("pgid_leaked")
        check = await manager.exec_command(
            info.sandbox_id,
            ["sh", "-c", "ps -eo args | grep 'sleep 60' | grep -v grep || true"],
            timeout_sec=5,
        )
        assert check.stdout.strip() == ""
        assert manager.active_execs == {}
        container = client.containers.get(info.container_id)
        leftovers = await asyncio.to_thread(
            container.exec_run, ["sh", "-c", "ls /tmp/harness 2>/dev/null || true"]
        )
        assert leftovers.output.decode().strip() == ""
    finally:
        if not timeout_task.done():
            timeout_task.cancel()
        try:
            await timeout_task
        except asyncio.CancelledError:
            pass
        await manager.stop(info.sandbox_id, remove_volume=True)
        client.volumes.get(volume).remove()


@pytest.mark.asyncio
async def test_container_hardening_allows_only_workspace_and_tmp_writes(image: str, tmp_path: Path) -> None:
    client = docker.from_env()
    volume = f"workspace_data_hardening_{uuid.uuid4().hex[:6]}"
    try:
        client.volumes.create(volume)
    except docker.errors.APIError:
        pass
    root = tmp_path if sys.platform != "win32" else Path(CONTAINER_ROOT)
    workspace_id = f"wsh{uuid.uuid4().hex[:8]}"
    manager = _manager(client, volume, root)
    _chown_workspace(client, image, volume, workspace_id)
    spec = SandboxSpec(
        workspace_id=workspace_id,
        workspaces_root=str(root),
        image=image,
        volume_name=volume,
    )
    info = await manager.create(spec)
    await manager.start(info.sandbox_id)
    try:
        allowed = await manager.exec_command(
            info.sandbox_id,
            ["sh", "-c", "echo ok > marker.txt && echo tmp > /tmp/harness-probe && cat marker.txt /tmp/harness-probe"],
            timeout_sec=10,
        )
        assert allowed.exit_code == 0
        assert allowed.stdout.split() == ["ok", "tmp"]
        denied = await manager.exec_command(
            info.sandbox_id,
            ["sh", "-c", "touch /etc/omniharness-forbidden"],
            timeout_sec=10,
        )
        assert denied.exit_code != 0
    finally:
        await manager.stop(info.sandbox_id, remove_volume=True)
        client.volumes.get(volume).remove()


@pytest.mark.asyncio
async def test_container_destroy_and_reclaim(image: str, tmp_path: Path) -> None:
    client = docker.from_env()
    volume = f"workspace_data_destroy_{uuid.uuid4().hex[:6]}"
    try:
        client.volumes.create(volume)
    except docker.errors.APIError:
        pass
    root = tmp_path if sys.platform != "win32" else Path(CONTAINER_ROOT)
    workspace_id = f"wsd{uuid.uuid4().hex[:8]}"
    manager = _manager(client, volume, root)
    spec = SandboxSpec(
        workspace_id=workspace_id,
        workspaces_root=str(root),
        image=image,
        volume_name=volume,
    )
    info = await manager.create(spec)
    await manager.start(info.sandbox_id)
    workspace_dir = root / workspace_id
    try:
        await manager.stop(info.sandbox_id, remove_volume=True)
        with pytest.raises(docker.errors.NotFound):
            client.containers.get(info.container_id)
        assert not workspace_dir.exists()

        reclaimed_spec = SandboxSpec(
            workspace_id=f"{workspace_id}r",
            workspaces_root=str(root),
            image=image,
            volume_name=volume,
        )
        reclaimed = await manager.create(reclaimed_spec)
        await manager.start(reclaimed.sandbox_id)
        await asyncio.sleep(0.05)
        report = await manager.reclaim_expired(ttl_sec=0, remove_volumes=True)
        assert reclaimed.sandbox_id in report.removed
        with pytest.raises(docker.errors.NotFound):
            client.containers.get(reclaimed.container_id)
        assert volume in {item.name for item in client.volumes.list()}
    finally:
        try:
            client.volumes.get(volume).remove()
        except docker.errors.NotFound:
            pass
