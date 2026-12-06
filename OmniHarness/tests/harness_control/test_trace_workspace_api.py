"""Control-plane trace tree, workspace and replay APIs (spec §10.2).

The trace fixture writes the same directory layout as ``TraceRecorder``
(``<root>/<trace_id>/manifest.json`` + ``spans.jsonl``).  Workspace and replay
dependencies are boundary fakes; no real engine or replayer is started.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from eval.replayer import ReplayMode, ReplayResult
from harness_control.app import create_app
from harness_control.service import HarnessControlService
from runtime.models import RunResult, RunState

AUTH = {"Authorization": "Bearer t"}
BASE_TIME = datetime(2026, 12, 6, tzinfo=timezone.utc)


class InstantRuntime:
    """Runtime fake: start completes immediately and status mirrors it."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def start(self, task, config=None, *, run_id=None, trace_id=None):
        self.calls.append(("start", run_id, trace_id))
        return RunResult(
            run_id=run_id,
            trace_id=trace_id or "trace-1",
            status=RunState.COMPLETED,
            started_at=datetime.now(timezone.utc),
        )

    async def status(self, run_id):
        return RunState.COMPLETED

    async def pause(self, run_id):
        self.calls.append(("pause", run_id))

    async def resume(self, run_id, human_input=None):
        self.calls.append(("resume", run_id, human_input))

    async def cancel(self, run_id, reason="cancelled"):
        self.calls.append(("cancel", run_id, reason))

    async def interrupt(self, run_id, request):
        self.calls.append(("interrupt", run_id))
        return {"status": "applied"}


class FixedTraceLifecycle:
    def __init__(self, trace_id: str = "trace-1") -> None:
        self.trace_id = trace_id
        self.started: list[tuple] = []
        self.closed: list[tuple] = []

    async def start(self, run_id: str, workspace_id: str) -> str:
        self.started.append((run_id, workspace_id))
        return self.trace_id

    async def close(self, trace_id: str, status: str) -> None:
        self.closed.append((trace_id, status))


class FakeWorkspaceOps:
    def __init__(self) -> None:
        self.diff_calls: list[tuple] = []
        self.checkpoint_calls: list[str] = []
        self.create_calls: list[tuple] = []
        self.rollback_calls: list[tuple] = []

    async def diff(self, workspace_id, from_hash, to_hash):
        self.diff_calls.append((workspace_id, from_hash, to_hash))
        return {"diff": "--- a\n+++ b\n", "truncated": False}

    async def checkpoints(self, workspace_id):
        self.checkpoint_calls.append(workspace_id)
        return [{"step_id": "step-1", "commit_hash": "abc"}]

    async def create_checkpoint(self, workspace_id, step_id):
        self.create_calls.append((workspace_id, step_id))
        return {"step_id": step_id, "commit_hash": "def"}

    async def rollback(self, workspace_id, step_id):
        self.rollback_calls.append((workspace_id, step_id))
        return {"rolled_back": True, "commit_hash": "abc"}


class FakeReplayer:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def replay(self, trace_id, mode, *, llm_mode="recorded"):
        self.calls.append((trace_id, mode, llm_mode))
        return ReplayResult(
            trace_id=trace_id,
            mode=mode,
            status="ok",
            final_state="COMPLETED",
            final_workspace_commit="def",
        )


class FakeTraceReader:
    def __init__(self, manifest: dict, spans: list[dict]) -> None:
        self.manifest = manifest
        self.spans = spans
        self.calls: list[str] = []

    async def read(self, trace_id):
        self.calls.append(trace_id)
        return self.manifest, self.spans


class Control:
    def __init__(self, service, runtime, trace, app) -> None:
        self.service = service
        self.runtime = runtime
        self.trace = trace
        self.app = app

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://control",
        )

    async def create(
        self, client: httpx.AsyncClient, workspace_id: str = "demo-ws"
    ) -> str:
        response = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"task": {}, "workspace_id": workspace_id},
        )
        assert response.status_code == 202, response.text
        run_id = response.json()["run_id"]
        await asyncio.wait_for(self.service.wait(run_id), 1)
        return run_id


def make_control(
    tmp_path: Path,
    *,
    trace_id: str = "trace-1",
    ops=None,
    replayer=None,
    trace_reader=None,
) -> Control:
    runtime = InstantRuntime()
    trace = FixedTraceLifecycle(trace_id)
    service = HarnessControlService(
        lambda workspace_id: runtime,
        trace,
        trace_root=tmp_path,
        trace_reader=trace_reader,
        workspace_ops=ops,
        replayer_factory=replayer,
    )
    app = create_app(service, token="t")
    return Control(service, runtime, trace, app)


def span(
    span_id: str,
    *,
    parent: str | None = None,
    start: float = 0.0,
    trace_id: str = "trace-1",
    commit_before: str | None = None,
    commit_after: str | None = None,
) -> dict:
    return {
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_span_id": parent,
        "type": "TOOL_EXEC",
        "name": f"name-{span_id}",
        "start_time": (BASE_TIME + timedelta(seconds=start)).isoformat(),
        "end_time": (BASE_TIME + timedelta(seconds=start + 1)).isoformat(),
        "duration_ms": 1000,
        "status": "ok",
        "workspace_commit_before": commit_before,
        "workspace_commit_after": commit_after,
    }


def write_trace(
    root: Path,
    *,
    trace_id: str = "trace-1",
    spans: list[dict] | None = None,
    raw_lines: list[str] | None = None,
    manifest: dict | None = None,
) -> None:
    directory = root / trace_id
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "trace_id": trace_id,
        "run_id": "run-1",
        "workspace_id": "demo-ws",
        "initial_commit": "c0",
        "final_commit": "c1",
        "status": "COMPLETED",
    }
    if manifest is not None:
        payload.update(manifest)
    (directory / "manifest.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )
    if raw_lines is not None:
        body = "\n".join(raw_lines)
    else:
        body = "\n".join(json.dumps(item) for item in spans or [])
    (directory / "spans.jsonl").write_text(
        body + ("\n" if body else ""), encoding="utf-8"
    )


async def get_trace_response(
    tmp_path: Path,
    *,
    spans: list[dict] | None = None,
    raw_lines: list[str] | None = None,
) -> httpx.Response:
    write_trace(tmp_path, spans=spans, raw_lines=raw_lines)
    control = make_control(tmp_path)
    async with control.client() as client:
        run_id = await control.create(client)
        return await client.get(
            f"/api/v1/runs/{run_id}/trace", headers=AUTH
        )


@pytest.mark.asyncio
async def test_two_span_cycle_is_trace_corrupt(tmp_path: Path) -> None:
    response = await get_trace_response(
        tmp_path,
        spans=[
            span("span-a", parent="span-b"),
            span("span-b", parent="span-a"),
        ],
    )

    assert response.status_code == 500
    body = response.json()
    assert body["code"] == "trace_corrupt"
    assert "tree" not in body


@pytest.mark.asyncio
async def test_self_parent_span_is_trace_corrupt(tmp_path: Path) -> None:
    response = await get_trace_response(
        tmp_path,
        spans=[span("span-self", parent="span-self")],
    )

    assert response.status_code == 500
    body = response.json()
    assert body["code"] == "trace_corrupt"
    assert "tree" not in body


@pytest.mark.asyncio
async def test_root_plus_isolated_cycle_is_trace_corrupt(
    tmp_path: Path,
) -> None:
    response = await get_trace_response(
        tmp_path,
        spans=[
            span("span-root", start=0),
            span("span-a", parent="span-b", start=1),
            span("span-b", parent="span-a", start=2),
        ],
    )

    assert response.status_code == 500
    body = response.json()
    assert body["code"] == "trace_corrupt"
    assert "tree" not in body


@pytest.mark.asyncio
async def test_trace_tree_groups_by_parent_and_orders_by_start(
    tmp_path: Path,
) -> None:
    write_trace(
        tmp_path,
        spans=[
            span("span-3", parent="span-2", start=3),
            span(
                "span-1",
                start=0,
                commit_before="c0",
                commit_after="c1",
            ),
            span("span-orphan", parent="missing-parent", start=1),
            span("span-2", parent="span-1", start=2),
        ],
    )
    control = make_control(tmp_path)

    async with control.client() as client:
        run_id = await control.create(client)
        response = await client.get(
            f"/api/v1/runs/{run_id}/trace", headers=AUTH
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["trace_id"] == "trace-1"
    assert body["manifest"]["initial_commit"] == "c0"
    assert [node["span_id"] for node in body["tree"]] == [
        "span-1",
        "span-orphan",
    ]
    root = body["tree"][0]
    assert root["workspace_commit_before"] == "c0"
    assert root["workspace_commit_after"] == "c1"
    assert [node["span_id"] for node in root["children"]] == ["span-2"]
    grandchild = root["children"][0]["children"]
    assert [node["span_id"] for node in grandchild] == ["span-3"]


@pytest.mark.asyncio
async def test_corrupt_span_line_returns_typed_error(
    tmp_path: Path,
) -> None:
    write_trace(tmp_path, raw_lines=['{"span_id": "incomplete"}'])
    control = make_control(tmp_path)

    async with control.client() as client:
        run_id = await control.create(client)
        response = await client.get(
            f"/api/v1/runs/{run_id}/trace", headers=AUTH
        )

    assert response.status_code == 500
    body = response.json()
    assert body["code"] == "trace_corrupt"
    assert set(body) == {"code", "message", "detail", "trace_id"}
    assert "tree" not in body


@pytest.mark.asyncio
async def test_trace_reader_injection_bypasses_disk(tmp_path: Path) -> None:
    reader = FakeTraceReader(
        {"trace_id": "trace-1", "status": "COMPLETED"},
        [span("span-1")],
    )
    control = make_control(tmp_path, trace_reader=reader)

    async with control.client() as client:
        run_id = await control.create(client)
        response = await client.get(
            f"/api/v1/runs/{run_id}/trace", headers=AUTH
        )

    assert response.status_code == 200
    assert response.json()["tree"][0]["span_id"] == "span-1"
    assert reader.calls == ["trace-1"]


@pytest.mark.asyncio
async def test_diff_checkpoints_and_rollback_forward(
    tmp_path: Path,
) -> None:
    ops = FakeWorkspaceOps()
    control = make_control(tmp_path, ops=ops)

    async with control.client() as client:
        run_id = await control.create(client, workspace_id="demo-ws")
        diff = await client.get(
            f"/api/v1/runs/{run_id}/workspace/diff",
            headers=AUTH,
            params={"from_hash": "abc", "to_hash": "def"},
        )
        checkpoints = await client.get(
            "/api/v1/workspaces/demo-ws/checkpoints", headers=AUTH
        )
        checkpoint = await client.post(
            "/api/v1/workspaces/demo-ws/checkpoints",
            headers=AUTH,
            json={"step_id": "step-2"},
        )
        bad_checkpoint = await client.post(
            "/api/v1/workspaces/demo-ws/checkpoints",
            headers=AUTH,
            json={"step_id": "step-2", "extra": True},
        )
        rollback = await client.post(
            "/api/v1/workspaces/demo-ws/rollback",
            headers=AUTH,
            json={"step_id": "step-2"},
        )
        bad_rollback = await client.post(
            "/api/v1/workspaces/demo-ws/rollback",
            headers=AUTH,
            json={"step_id": "step-2", "extra": True},
        )

    assert diff.status_code == 200
    assert diff.json() == {"diff": "--- a\n+++ b\n", "truncated": False}
    assert ops.diff_calls == [("demo-ws", "abc", "def")]

    assert checkpoints.status_code == 200
    assert checkpoints.json() == {
        "checkpoints": [{"step_id": "step-1", "commit_hash": "abc"}]
    }
    assert ops.checkpoint_calls == ["demo-ws"]

    assert checkpoint.status_code == 200
    assert checkpoint.json() == {"step_id": "step-2", "commit_hash": "def"}
    assert ops.create_calls == [("demo-ws", "step-2")]

    assert bad_checkpoint.status_code == 422
    assert bad_checkpoint.json()["code"] == "invalid_argument"

    assert rollback.status_code == 200
    assert rollback.json() == {"rolled_back": True, "commit_hash": "abc"}
    assert ops.rollback_calls == [("demo-ws", "step-2")]

    assert bad_rollback.status_code == 422
    assert bad_rollback.json()["code"] == "invalid_argument"


@pytest.mark.asyncio
async def test_workspace_ops_unavailable_is_503(tmp_path: Path) -> None:
    control = make_control(tmp_path)

    async with control.client() as client:
        response = await client.get(
            "/api/v1/workspaces/demo-ws/checkpoints", headers=AUTH
        )

    assert response.status_code == 503
    body = response.json()
    assert body["code"] == "workspace_ops_unavailable"
    assert set(body) == {"code", "message", "detail", "trace_id"}


@pytest.mark.asyncio
async def test_replay_forwards_mode_and_llm_mode(tmp_path: Path) -> None:
    replayer = FakeReplayer()
    control = make_control(tmp_path, replayer=replayer)

    async with control.client() as client:
        run_id = await control.create(client)
        recorded = await client.post(
            f"/api/v1/runs/{run_id}/replay",
            headers=AUTH,
            json={"mode": "DETERMINISTIC_MOCK", "llm_mode": "recorded"},
        )
        live = await client.post(
            f"/api/v1/runs/{run_id}/replay",
            headers=AUTH,
            json={"mode": "SANDBOX_LIVE", "llm_mode": "live"},
        )
        bad_mode = await client.post(
            f"/api/v1/runs/{run_id}/replay",
            headers=AUTH,
            json={"mode": "NOT_A_MODE"},
        )
        bad_body = await client.post(
            f"/api/v1/runs/{run_id}/replay",
            headers=AUTH,
            json={"mode": "DETERMINISTIC_MOCK", "extra": True},
        )

    assert recorded.status_code == 200, recorded.text
    body = recorded.json()
    assert body["trace_id"] == "trace-1"
    assert body["mode"] == "DETERMINISTIC_MOCK"
    assert body["status"] == "ok"
    assert body["final_state"] == "COMPLETED"
    assert body["final_workspace_commit"] == "def"

    assert live.status_code == 409
    live_body = live.json()
    assert live_body["code"] == "not_implemented"
    assert live_body["message"] == "SANDBOX_LIVE replay is not implemented"
    assert replayer.calls == [
        ("trace-1", ReplayMode.DETERMINISTIC_MOCK, "recorded"),
    ]

    assert bad_mode.status_code == 422
    assert bad_body.status_code == 422
    assert bad_body.json()["code"] == "invalid_argument"


@pytest.mark.asyncio
async def test_replay_unavailable_is_503(tmp_path: Path) -> None:
    control = make_control(tmp_path)

    async with control.client() as client:
        run_id = await control.create(client)
        response = await client.post(
            f"/api/v1/runs/{run_id}/replay",
            headers=AUTH,
            json={"mode": "DETERMINISTIC_MOCK"},
        )

    assert response.status_code == 503
    assert response.json()["code"] == "replay_unavailable"


@pytest.mark.asyncio
async def test_unknown_run_and_unknown_trace_are_404(
    tmp_path: Path,
) -> None:
    control = make_control(tmp_path)

    async with control.client() as client:
        missing_run = await client.get(
            "/api/v1/runs/missing/trace", headers=AUTH
        )
        run_id = await control.create(client)
        missing_trace = await client.get(
            f"/api/v1/runs/{run_id}/trace", headers=AUTH
        )

    assert missing_run.status_code == 404
    assert missing_run.json()["code"] == "run_not_found"
    assert missing_trace.status_code == 404
    assert missing_trace.json()["code"] == "trace_not_found"
