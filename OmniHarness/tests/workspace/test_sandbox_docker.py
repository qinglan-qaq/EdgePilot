from __future__ import annotations

import asyncio
import subprocess
import sys
import time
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
    manager = SandboxManager(client, workspaces_root=root)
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
            timeout_sec=1,
        )
    )
    try:
        deadline = time.monotonic() + 0.3
        observed = False
        while time.monotonic() < deadline:
            probe = await manager.exec_command(
                info.sandbox_id,
                ["sh", "-c", "ps -eo args | grep 'sleep 60' | grep -v grep || true"],
                timeout_sec=1,
            )
            if "sleep 60" in probe.stdout:
                observed = True
                break
            await asyncio.sleep(0.05)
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
