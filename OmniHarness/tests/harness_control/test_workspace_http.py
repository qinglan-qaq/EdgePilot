"""Workspace-engine HTTP adapter contract (Task 3).

All requests use ``httpx.MockTransport``; no real engine or Docker is touched.
"""

from __future__ import annotations

import json

import httpx
import pytest

from harness_control.workspace_http import (
    EngineSandbox,
    EngineWorkspace,
    EngineWorkspaceOps,
)
from runtime.models import HarnessError

BASE = "http://engine"


def _authorization(request: httpx.Request) -> str | None:
    return request.headers.get("authorization")


@pytest.mark.asyncio
async def test_engine_workspace_paths_bodies_and_auth() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path.endswith("/head"):
            return httpx.Response(200, json={"commit_hash": "abc"})
        if path.endswith("/checkpoints") and request.method == "POST":
            return httpx.Response(
                200, json={"step_id": "step-1", "commit_hash": "def"}
            )
        if path.endswith("/checkpoints"):
            return httpx.Response(
                200, json={"checkpoints": [{"step_id": "step-1"}]}
            )
        if path.endswith("/rollback"):
            return httpx.Response(
                200, json={"rolled_back": True, "commit_hash": "abc"}
            )
        if path.endswith("/diff"):
            return httpx.Response(
                200, json={"diff": "--- a\n+++ b\n", "truncated": False}
            )
        return httpx.Response(
            404, json={"code": "not_found", "message": "missing"}
        )

    workspace = EngineWorkspace(
        BASE + "/", "t", "ws", transport=httpx.MockTransport(handler)
    )

    assert await workspace.current_head() == "abc"
    checkpoint = await workspace.create_checkpoint("step-1")
    rollback = await workspace.rollback_to_step("step-2")
    diff = await workspace.get_diff("aaa", "bbb")
    checkpoints = await workspace.list_checkpoints()

    assert checkpoint["commit_hash"] == "def"
    assert rollback == {"rolled_back": True, "commit_hash": "abc"}
    assert diff["diff"] == "--- a\n+++ b\n"
    assert diff["truncated"] is False
    assert checkpoints == [{"step_id": "step-1"}]

    paths = {(request.method, request.url.path) for request in seen}
    assert ("GET", "/internal/v1/workspaces/ws/head") in paths
    assert ("POST", "/internal/v1/workspaces/ws/checkpoints") in paths
    assert ("POST", "/internal/v1/workspaces/ws/rollback") in paths
    assert ("GET", "/internal/v1/workspaces/ws/diff") in paths
    assert ("GET", "/internal/v1/workspaces/ws/checkpoints") in paths

    checkpoint_request = next(
        request
        for request in seen
        if request.method == "POST"
        and request.url.path.endswith("/checkpoints")
    )
    assert json.loads(checkpoint_request.content) == {
        "step_id": "step-1",
        "metadata": {},
    }
    rollback_request = next(
        request
        for request in seen
        if request.url.path.endswith("/rollback")
    )
    assert json.loads(rollback_request.content) == {"step_id": "step-2"}
    diff_request = next(
        request for request in seen if request.url.path.endswith("/diff")
    )
    assert diff_request.url.params["from_hash"] == "aaa"
    assert diff_request.url.params["to_hash"] == "bbb"
    assert all(_authorization(request) == "Bearer t" for request in seen)


@pytest.mark.asyncio
async def test_engine_workspace_maps_error_envelope_to_harness_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "code": "workspace_busy",
                "message": "workspace already has an active operation",
                "retryable": True,
                "detail": {"workspace_id": "ws"},
            },
        )

    workspace = EngineWorkspace(
        BASE, "t", "ws", transport=httpx.MockTransport(handler)
    )

    with pytest.raises(HarnessError) as exc:
        await workspace.current_head()

    assert exc.value.code == "workspace_busy"
    assert exc.value.retryable is True
    assert exc.value.detail == {"workspace_id": "ws"}


@pytest.mark.asyncio
async def test_engine_workspace_maps_plain_5xx_to_retryable_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="unavailable")

    workspace = EngineWorkspace(
        BASE, "t", "ws", transport=httpx.MockTransport(handler)
    )

    with pytest.raises(HarnessError) as exc:
        await workspace.current_head()

    assert exc.value.code == "http_503"
    assert exc.value.retryable is True


@pytest.mark.asyncio
async def test_engine_workspace_ops_create_checkpoint_posts_step_id() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200, json={"step_id": "step-2", "commit_hash": "def"}
        )

    ops = EngineWorkspaceOps(
        BASE, "t", transport=httpx.MockTransport(handler)
    )

    result = await ops.create_checkpoint("ws", "step-2")

    assert result == {"step_id": "step-2", "commit_hash": "def"}
    assert seen[0].method == "POST"
    assert (
        seen[0].url.path
        == "/internal/v1/workspaces/ws/checkpoints"
    )
    assert json.loads(seen[0].content) == {
        "step_id": "step-2",
        "metadata": {},
    }


@pytest.mark.asyncio
async def test_engine_sandbox_lazy_create_exec_kill_and_stop() -> None:
    creates: list[dict] = []
    execs: list[dict] = []
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path == "/internal/v1/sandboxes":
            creates.append(json.loads(request.content))
            return httpx.Response(200, json={"sandbox_id": "sb-1"})
        if path.endswith("/exec"):
            execs.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "exit_code": 0,
                    "stdout": "ok",
                    "stderr": "",
                    "duration_ms": 3,
                    "timed_out": False,
                },
            )
        if path.endswith("/kill_pgid"):
            return httpx.Response(200, json={"killed": True, "pgid": 42})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404, json={"code": "not_found"})

    sandbox = EngineSandbox(
        BASE, "t", "ws", transport=httpx.MockTransport(handler)
    )

    first = await sandbox.exec_command("echo hi", 5.0)
    second = await sandbox.exec_command("echo again", 2.0)
    killed = await sandbox.kill_process_group(None, 42)
    stopped = await sandbox.stop("sb-1")

    assert first.exit_code == 0
    assert first.stdout == "ok"
    assert second.exit_code == 0
    assert len(creates) == 1
    assert creates[0]["workspace_id"] == "ws"
    assert creates[0]["image"] == "omniharness/workspace:local"
    assert creates[0]["workdir"] == "/data/workspaces/ws"
    assert execs[0] == {"cmd": "echo hi", "timeout_sec": 5.0}
    assert killed == {"killed": True, "pgid": 42}
    assert stopped == {}
    paths = {(request.method, request.url.path) for request in seen}
    assert ("POST", "/internal/v1/sandboxes/sb-1/exec") in paths
    assert ("POST", "/internal/v1/sandboxes/sb-1/kill_pgid") in paths
    assert ("DELETE", "/internal/v1/sandboxes/sb-1") in paths


@pytest.mark.asyncio
async def test_engine_workspace_rollback_to_commit_uses_new_route() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/rollback_commit"):
            return httpx.Response(
                200, json={"rolled_back": True, "commit_hash": "abc"}
            )
        return httpx.Response(404, json={"code": "not_found"})

    workspace = EngineWorkspace(
        BASE, "t", "ws", transport=httpx.MockTransport(handler)
    )

    assert workspace.init() is None
    result = await workspace.rollback_to("a" * 40)

    assert result == {"rolled_back": True, "commit_hash": "abc"}
    assert seen[-1].url.path == (
        "/internal/v1/workspaces/ws/rollback_commit"
    )
    assert json.loads(seen[-1].content) == {"commit_hash": "a" * 40}


@pytest.mark.asyncio
async def test_engine_workspace_create_branch_posts_rewind_contract() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/branches"):
            return httpx.Response(
                200,
                json={
                    "branch": "rewind/run-1/1",
                    "commit_hash": "a" * 40,
                },
            )
        return httpx.Response(404, json={"code": "not_found"})

    workspace = EngineWorkspace(
        BASE, "t", "ws", transport=httpx.MockTransport(handler)
    )

    result = await workspace.create_branch("rewind/run-1/1", "a" * 40)

    assert result == {"branch": "rewind/run-1/1", "commit_hash": "a" * 40}
    request = seen[-1]
    assert request.method == "POST"
    assert request.url.path == "/internal/v1/workspaces/ws/branches"
    assert json.loads(request.content) == {
        "name": "rewind/run-1/1",
        "commit_hash": "a" * 40,
    }
    assert _authorization(request) == "Bearer t"


@pytest.mark.asyncio
async def test_engine_sandbox_close_kills_and_stops_once() -> None:
    creates: list[httpx.Request] = []
    kills: list[dict] = []
    deletes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/internal/v1/sandboxes":
            creates.append(request)
            return httpx.Response(200, json={"sandbox_id": "sb-1"})
        if path.endswith("/exec"):
            return httpx.Response(
                200,
                json={
                    "exit_code": 0,
                    "stdout": "ok",
                    "stderr": "",
                    "duration_ms": 1,
                    "timed_out": False,
                },
            )
        if path.endswith("/kill_pgid"):
            kills.append(json.loads(request.content))
            return httpx.Response(200, json={"killed": True, "pgid": None})
        if request.method == "DELETE":
            deletes.append(path)
            return httpx.Response(204)
        return httpx.Response(404, json={"code": "not_found"})

    sandbox = EngineSandbox(
        BASE, "t", "ws", transport=httpx.MockTransport(handler)
    )
    await sandbox.exec_command("echo hi", 5.0)

    await sandbox.close()
    await sandbox.close()

    assert len(creates) == 1
    assert kills == [{"pgid": None}]
    assert deletes == ["/internal/v1/sandboxes/sb-1"]


@pytest.mark.asyncio
async def test_engine_sandbox_close_without_sandbox_is_noop() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(500)

    sandbox = EngineSandbox(
        BASE, "t", "ws", transport=httpx.MockTransport(handler)
    )

    assert await sandbox.kill_process_group("some-id", None) == {
        "killed": False,
        "pgid": None,
    }
    await sandbox.close()

    assert seen == []


@pytest.mark.asyncio
async def test_engine_sandbox_kill_ignores_provided_id() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/internal/v1/sandboxes":
            return httpx.Response(200, json={"sandbox_id": "sb-1"})
        if request.url.path.endswith("/exec"):
            return httpx.Response(
                200,
                json={
                    "exit_code": 0,
                    "stdout": "",
                    "stderr": "",
                    "duration_ms": 1,
                    "timed_out": False,
                },
            )
        if request.url.path.endswith("/kill_pgid"):
            return httpx.Response(200, json={"killed": True, "pgid": None})
        return httpx.Response(404, json={"code": "not_found"})

    sandbox = EngineSandbox(
        BASE, "t", "ws", transport=httpx.MockTransport(handler)
    )
    await sandbox.exec_command("true", 1.0)

    result = await sandbox.kill_process_group("other-sandbox", None)

    assert result == {"killed": True, "pgid": None}
    assert seen[-1].url.path == (
        "/internal/v1/sandboxes/sb-1/kill_pgid"
    )


@pytest.mark.asyncio
async def test_engine_workspace_ops_uses_workspace_id_in_path() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path.endswith("/head"):
            return httpx.Response(200, json={"commit_hash": "abc"})
        if path.endswith("/checkpoints") and request.method == "POST":
            return httpx.Response(200, json={"commit_hash": "def"})
        if path.endswith("/checkpoints"):
            return httpx.Response(200, json={"checkpoints": []})
        if path.endswith("/rollback"):
            return httpx.Response(
                200, json={"rolled_back": True, "commit_hash": "abc"}
            )
        if path.endswith("/diff"):
            return httpx.Response(200, json={"diff": "x", "truncated": False})
        return httpx.Response(404, json={"code": "not_found"})

    ops = EngineWorkspaceOps(
        BASE, "t", transport=httpx.MockTransport(handler)
    )

    assert await ops.head("ws-1") == "abc"
    assert await ops.diff("ws-1", "a", "b") == {
        "diff": "x",
        "truncated": False,
    }
    assert await ops.checkpoints("ws-1") == []
    assert await ops.rollback("ws-1", "step-2") == {
        "rolled_back": True,
        "commit_hash": "abc",
    }

    assert {request.url.path for request in seen} == {
        "/internal/v1/workspaces/ws-1/head",
        "/internal/v1/workspaces/ws-1/diff",
        "/internal/v1/workspaces/ws-1/checkpoints",
        "/internal/v1/workspaces/ws-1/rollback",
    }
