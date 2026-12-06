"""Boundary tests for the workspace-engine HTTP client (httpx MockTransport)."""

from __future__ import annotations

import json

import httpx
import pytest

from workspace.engine_client import EngineClient
from workspace.models import FileBatchResult, HarnessError

BASE = "http://engine.test"


def _client(handler, **kwargs) -> EngineClient:
    transport = httpx.MockTransport(handler)
    http = httpx.AsyncClient(base_url=BASE, transport=transport)
    return EngineClient(BASE, "secret-token", client=http, **kwargs)


@pytest.mark.asyncio
async def test_apply_file_batch_posts_ops_and_parses_result() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "applied": 1,
                "revision": 7,
                "failed": [],
                "conflicts": [],
            },
        )

    client = _client(handler)
    ops = [{"op": "UPSERT", "path": "a.py", "sha256": "a" * 64}]

    result = await client.apply_file_batch("ws1", "batch-1", ops)

    assert result == FileBatchResult(applied=1, revision=7)
    assert seen == {
        "method": "POST",
        "path": "/internal/v1/workspaces/ws1/files/batch",
        "auth": "Bearer secret-token",
        "body": {"batch_id": "batch-1", "ops": ops},
    }
    await client.aclose()


@pytest.mark.asyncio
async def test_apply_file_batch_surfaces_conflicts() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "applied": 0,
                "revision": 3,
                "failed": [],
                "conflicts": [{"path": "a.py", "actual_sha256": "b" * 64}],
            },
        )

    client = _client(handler)
    result = await client.apply_file_batch("ws1", "b", [])

    assert result.applied == 0
    assert result.revision == 3
    assert result.conflicts[0]["path"] == "a.py"
    await client.aclose()


@pytest.mark.asyncio
async def test_read_file_returns_bytes_and_encodes_query() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["query"] = request.url.params.get("path")
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, content=b"\x00payload\xff")

    client = _client(handler)

    data = await client.read_file("ws 1", "src/a b.py")

    assert data == b"\x00payload\xff"
    assert seen == {
        "path": "/internal/v1/workspaces/ws 1/files",
        "query": "src/a b.py",
        "auth": "Bearer secret-token",
    }
    await client.aclose()


@pytest.mark.asyncio
async def test_read_file_missing_maps_to_file_not_found() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={
                "code": "file_not_found",
                "message": "file 'a.py' not found",
                "detail": {"path": "a.py"},
                "trace_id": "t",
            },
        )

    client = _client(handler)

    with pytest.raises(HarnessError) as excinfo:
        await client.read_file("ws1", "a.py")

    assert excinfo.value.code == "file_not_found"
    assert excinfo.value.detail["path"] == "a.py"
    await client.aclose()


@pytest.mark.asyncio
async def test_engine_error_envelope_is_a_harness_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "code": "workspace_busy",
                "message": "workspace ws1 is busy",
                "retryable": True,
                "detail": {"workspace_id": "ws1"},
                "trace_id": "t",
            },
        )

    client = _client(handler)

    with pytest.raises(HarnessError) as excinfo:
        await client.apply_file_batch("ws1", "b", [])

    assert excinfo.value.code == "workspace_busy"
    assert excinfo.value.retryable is True
    assert excinfo.value.detail == {"workspace_id": "ws1"}
    await client.aclose()


@pytest.mark.asyncio
async def test_non_envelope_http_error_is_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    client = _client(handler)

    with pytest.raises(HarnessError) as excinfo:
        await client.apply_file_batch("ws1", "b", [])

    assert excinfo.value.code == "engine_unavailable"
    assert excinfo.value.retryable is True
    await client.aclose()


@pytest.mark.asyncio
async def test_transport_error_is_mapped_to_engine_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = _client(handler)

    with pytest.raises(HarnessError) as excinfo:
        await client.read_file("ws1", "a.py")

    assert excinfo.value.code == "engine_unavailable"
    assert excinfo.value.retryable is True
    assert "refused" in excinfo.value.detail["cause"]
    await client.aclose()


@pytest.mark.asyncio
async def test_create_checkpoint_returns_commit_hash() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "step_id": "sync-1",
                "commit_hash": "abc123",
                "noop": False,
                "changed_files": ["a.py"],
            },
        )

    client = _client(handler)

    commit = await client.create_checkpoint("ws1", "sync-1")

    assert commit == "abc123"
    assert seen == {
        "path": "/internal/v1/workspaces/ws1/checkpoints",
        "body": {"step_id": "sync-1", "metadata": {}},
    }
    await client.aclose()


@pytest.mark.asyncio
async def test_list_files_returns_engine_listing() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["query"] = dict(request.url.params)
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(
            200,
            json={
                "files": [
                    {
                        "path": "src/a.py",
                        "sha256": "a" * 64,
                        "size": 3,
                        "mode": 420,
                    }
                ]
            },
        )

    client = _client(handler)

    listing = await client.list_files("ws1")

    assert listing[0]["path"] == "src/a.py"
    assert seen == {
        "path": "/internal/v1/workspaces/ws1/files",
        "query": {},
        "auth": "Bearer secret-token",
    }
    await client.aclose()


@pytest.mark.asyncio
async def test_list_files_rejects_invalid_shape() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"files": ["not-an-object"]})

    client = _client(handler)

    with pytest.raises(HarnessError) as excinfo:
        await client.list_files("ws1")

    assert excinfo.value.code == "engine_sync_failed"
    assert excinfo.value.retryable is True
    await client.aclose()
