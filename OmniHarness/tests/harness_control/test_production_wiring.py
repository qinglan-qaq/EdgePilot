"""Production wiring contract (Task 3): no sockets, all dependencies injected."""

from __future__ import annotations

import asyncio
import importlib
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

import harness_control.production as production
from eval.replayer import ReplayMode, ReplayResult
from harness_control.models import CreateRunRequest
from runtime.engine import HarnessRuntime
from runtime.models import HarnessError, RunResult, RunState, ToolSpec


def test_import_without_env_stays_lazy(monkeypatch) -> None:
    monkeypatch.delenv("HARNESS_ENGINE_URL", raising=False)
    module = importlib.reload(production)

    assert module.app is None


class FakeRecorder:
    def __init__(self, *, fail_close: bool = False) -> None:
        self.fail_close = fail_close
        self.starts: list[tuple] = []
        self.closes: list[tuple] = []

    async def start_trace(
        self, run_id: str, workspace_id: str, initial_commit: str | None
    ) -> str:
        self.starts.append((run_id, workspace_id, initial_commit))
        return "trace-1"

    async def close(
        self, trace_id: str, status: str, final_commit: str | None
    ) -> None:
        self.closes.append((trace_id, status, final_commit))
        if self.fail_close:
            raise RuntimeError("recorder down")


class FakeOps:
    def __init__(
        self,
        *,
        heads: list[str] | None = None,
        fail_close: bool = False,
    ) -> None:
        self.heads = list(heads or ["c1", "c2"])
        self.fail_close = fail_close
        self.head_calls: list[str] = []

    async def head(self, workspace_id: str) -> str:
        self.head_calls.append(workspace_id)
        if self.fail_close and len(self.head_calls) > 1:
            raise RuntimeError("engine down")
        return self.heads.pop(0) if self.heads else "cN"


@pytest.mark.asyncio
async def test_recorder_lifecycle_passes_initial_and_final_commits() -> None:
    recorder = FakeRecorder()
    ops = FakeOps(heads=["c1", "c2"])
    lifecycle = production.RecorderTraceLifecycle(recorder, ops)

    trace_id = await lifecycle.start("run-1", "ws-1")
    await lifecycle.close(trace_id, "COMPLETED")

    assert trace_id == "trace-1"
    assert recorder.starts == [("run-1", "ws-1", "c1")]
    assert recorder.closes == [("trace-1", "COMPLETED", "c2")]
    assert ops.head_calls == ["ws-1", "ws-1"]


@pytest.mark.asyncio
async def test_recorder_lifecycle_swallows_close_errors() -> None:
    recorder = FakeRecorder(fail_close=True)
    ops = FakeOps(heads=["c1", "c2"])
    lifecycle = production.RecorderTraceLifecycle(recorder, ops)

    trace_id = await lifecycle.start("run-1", "ws-1")
    await lifecycle.close(trace_id, "FAILED")

    assert recorder.closes == [("trace-1", "FAILED", "c2")]


@pytest.mark.asyncio
async def test_recorder_lifecycle_close_falls_back_to_none_head() -> None:
    recorder = FakeRecorder()
    ops = FakeOps(heads=["c1"], fail_close=True)
    lifecycle = production.RecorderTraceLifecycle(recorder, ops)

    trace_id = await lifecycle.start("run-1", "ws-1")
    await lifecycle.close(trace_id, "COMPLETED")

    assert recorder.closes == [("trace-1", "COMPLETED", None)]


class FakeStore:
    def __init__(self, path: str) -> None:
        self.path = path


class FakeRecorderSingleton:
    def __init__(self, root: Path) -> None:
        self.root = root


class FakeWorkspace:
    def __init__(self, base_url, token, workspace_id) -> None:
        self.base_url = base_url
        self.token = token
        self.workspace_id = workspace_id


class FakeSandbox:
    def __init__(self, base_url, token, workspace_id) -> None:
        self.base_url = base_url
        self.token = token
        self.workspace_id = workspace_id

    async def close(self) -> None:
        self.closed = True


class FakeTools:
    def __init__(self, workspace, sandbox, *, workspace_id) -> None:
        self.workspace = workspace
        self.sandbox = sandbox
        self.workspace_id = workspace_id


class FakeLLM:
    def __init__(self, base_url, token) -> None:
        self.base_url = base_url
        self.token = token


class FakeRuntime:
    def __init__(self, store, llm, tools, workspace, sandbox, *, tracer):
        self.store = store
        self.llm = llm
        self.tools = tools
        self.workspace = workspace
        self.sandbox = sandbox
        self.tracer = tracer


@pytest.mark.asyncio
async def test_build_runtime_injects_expected_ports(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("HARNESS_ENGINE_URL", "http://engine")
    monkeypatch.setenv("HARNESS_ENGINE_TOKEN", "engine-token")
    monkeypatch.setenv("HARNESS_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("HARNESS_TRACE_ROOT", str(tmp_path / "traces"))
    monkeypatch.setenv("HARNESS_LLM_URL", "http://llm")
    monkeypatch.setenv("HARNESS_LLM_TOKEN", "llm-token")
    monkeypatch.setattr(production, "_STORE", None)
    monkeypatch.setattr(production, "_RECORDER", None)
    monkeypatch.setattr(production, "SQLiteStateStore", FakeStore)
    monkeypatch.setattr(
        production, "TraceRecorder", FakeRecorderSingleton
    )
    monkeypatch.setattr(production, "EngineWorkspace", FakeWorkspace)
    monkeypatch.setattr(production, "EngineSandbox", FakeSandbox)
    monkeypatch.setattr(production, "SandboxToolRegistry", FakeTools)
    monkeypatch.setattr(production, "HttpLLM", FakeLLM)
    monkeypatch.setattr(production, "HarnessRuntime", FakeRuntime)

    first = production.build_runtime("ws-a")
    second = production.build_runtime("ws-b")

    assert isinstance(first, FakeRuntime)
    assert isinstance(first.store, FakeStore)
    assert isinstance(first.tracer, FakeRecorderSingleton)
    assert isinstance(first.llm, FakeLLM)
    assert first.llm.base_url == "http://llm"
    assert first.llm.token == "llm-token"
    assert isinstance(first.tools, FakeTools)
    assert first.tools.workspace is first.workspace
    assert first.tools.sandbox is first.sandbox
    assert first.tools.workspace_id == "ws-a"
    assert first.workspace.workspace_id == "ws-a"
    assert first.sandbox.workspace_id == "ws-a"
    assert first.workspace.base_url == "http://engine"
    assert first.workspace.token == "engine-token"
    assert first.aclose.__self__ is first.sandbox

    # StateStore/TraceRecorder are shared; workspace/sandbox are per run.
    assert second.store is first.store
    assert second.tracer is first.tracer
    assert second.workspace.workspace_id == "ws-b"

    assert second.tracer.root == tmp_path / "traces"


@pytest.mark.asyncio
async def test_create_production_app_uses_build_runtime_and_ops(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("HARNESS_ENGINE_URL", "http://engine")
    monkeypatch.setenv("HARNESS_ENGINE_TOKEN", "engine-token")
    monkeypatch.setenv("HARNESS_TRACE_ROOT", str(tmp_path / "traces"))
    monkeypatch.setenv("HARNESS_CONTROL_TOKEN", "control-token")
    monkeypatch.setenv("HARNESS_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setattr(production, "_STORE", None)
    monkeypatch.setattr(production, "SQLiteStateStore", FakeStore)

    def fake_build_runtime(workspace_id: str):
        return ("runtime", workspace_id)

    class FakeWorkspaceOps:
        def __init__(self, base_url, token) -> None:
            self.base_url = base_url
            self.token = token

    monkeypatch.setattr(production, "build_runtime", fake_build_runtime)
    monkeypatch.setattr(
        production, "EngineWorkspaceOps", FakeWorkspaceOps
    )
    monkeypatch.setattr(
        production, "RecorderTraceLifecycle", lambda recorder, ops: "lifecycle"
    )
    monkeypatch.setattr(production, "_trace_recorder", lambda: "recorder")

    app = production.create_production_app()
    service = app.state.service

    assert service.runtime_factory is fake_build_runtime
    assert service.trace_lifecycle == "lifecycle"
    assert isinstance(service.workspace_ops, FakeWorkspaceOps)
    assert service.workspace_ops.base_url == "http://engine"
    assert service.trace_root == tmp_path / "traces"
    assert isinstance(service.state_store, FakeStore)
    assert app.state.token == "control-token"
    # The co-hosted sync gateway shares the control plane's trace recorder.
    assert callable(app.state.sync_on_applied)
    assert app.state.sync_gateway.on_applied is app.state.sync_on_applied


@pytest.mark.asyncio
async def test_http_llm_maps_openai_response() -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        captured["authorization"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={
                "model": "mock-model",
                "choices": [
                    {
                        "message": {
                            "content": "hello",
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {
                                        "name": "harness.exec",
                                        "arguments": "{}",
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usage": {"total_tokens": 7},
            },
        )

    llm = production.HttpLLM(
        "http://llm/", "llm-token", transport=httpx.MockTransport(handler)
    )
    response = await llm.complete(
        [{"role": "user", "content": "hi"}],
        [ToolSpec(name="harness.exec", description="run")],
        run_id="run-1",
        step_id="step-1",
    )

    assert response.content == "hello"
    assert response.tool_calls == [
        {"id": "call-1", "name": "harness.exec", "arguments": "{}"}
    ]
    assert response.usage == {"total_tokens": 7}
    assert response.model == "mock-model"
    assert captured["url"] == "http://llm/v1/chat/completions"
    assert captured["authorization"] == "Bearer llm-token"
    assert captured["body"]["messages"] == [
        {"role": "user", "content": "hi"}
    ]
    tool = captured["body"]["tools"][0]
    assert tool["type"] == "function"
    assert tool["function"]["name"] == "harness.exec"


@pytest.mark.asyncio
async def test_http_llm_error_is_typed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503, json={"code": "llm_overloaded", "message": "busy"}
        )

    llm = production.HttpLLM(
        "http://llm", "", transport=httpx.MockTransport(handler)
    )

    with pytest.raises(HarnessError) as exc:
        await llm.complete([{"role": "user", "content": "hi"}])

    assert exc.value.code == "llm_overloaded"
    assert exc.value.retryable is True


@pytest.mark.asyncio
async def test_http_llm_keeps_legacy_and_malformed_tool_calls() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {
                                    "id": "legacy",
                                    "name": "harness.exec",
                                    "arguments": "{}",
                                },
                                "not-an-object",
                                {"id": "broken", "function": {"arguments": "{}"}},
                            ]
                        }
                    }
                ]
            },
        )

    llm = production.HttpLLM(
        "http://llm", "", transport=httpx.MockTransport(handler)
    )
    response = await llm.complete([{"role": "user", "content": "hi"}])

    # Legacy top-level calls pass through unchanged and malformed entries are
    # kept as nameless objects so the runtime can reject them.
    assert response.tool_calls == [
        {"id": "legacy", "name": "harness.exec", "arguments": "{}"},
        {"name": None, "arguments": None},
        {"id": "broken", "name": None, "arguments": "{}"},
    ]


class _FakeTraceRecorder:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.spans: list[dict] = []

    @asynccontextmanager
    async def span(self, trace_id, type, name, *, input=None):
        if self.fail:
            raise RuntimeError("recorder down")
        self.spans.append(
            {"trace_id": trace_id, "type": type, "name": name, "input": input}
        )

        class _Handle:
            output = None

        yield _Handle()


class _FakeService:
    def __init__(self, trace_id: str | None) -> None:
        self.trace_id = trace_id

    def active_trace_for_workspace(self, workspace_id: str) -> str | None:
        return self.trace_id


@pytest.mark.asyncio
async def test_sync_trace_sink_records_bounded_metadata_span() -> None:
    recorder = _FakeTraceRecorder()
    sink = production._build_sync_trace_sink(
        _FakeService("trace-1"), recorder
    )

    await sink(
        "ws-1",
        {
            "op": "UPSERT",
            "path": "a" * 1000,
            "revision": "7",
            "batch_id": "b" * 300,
            "data_b64": "must-not-leak",
        },
    )

    assert len(recorder.spans) == 1
    span = recorder.spans[0]
    assert span["trace_id"] == "trace-1"
    assert span["type"] == "SYNC_EVENT"
    assert span["name"] == "sync.apply"
    assert span["input"] == {
        "op": "UPSERT",
        "path": "a" * 512,
        "revision": 7,
        "batch_id": "b" * 128,
    }
    assert "must-not-leak" not in json.dumps(span["input"])


@pytest.mark.asyncio
async def test_sync_trace_sink_is_noop_without_active_trace() -> None:
    recorder = _FakeTraceRecorder()
    sink = production._build_sync_trace_sink(_FakeService(None), recorder)

    await sink("ws-1", {"op": "DELETE", "path": "a.py", "revision": 1})

    assert recorder.spans == []


@pytest.mark.asyncio
async def test_sync_trace_sink_swallows_recorder_failure() -> None:
    sink = production._build_sync_trace_sink(
        _FakeService("trace-1"), _FakeTraceRecorder(fail=True)
    )

    await sink("ws-1", {"op": "UPSERT", "path": "a.py", "revision": 1})


class ReplayRuntime:
    async def start(self, task, config=None, *, run_id=None, trace_id=None):
        return RunResult(
            run_id=run_id,
            trace_id=trace_id or "trace-1",
            status=RunState.COMPLETED,
            started_at=datetime.now(timezone.utc),
        )

    async def status(self, run_id):
        return RunState.COMPLETED

    async def aclose(self):
        return None


class FakeTrajectoryReplayer:
    instances: list["FakeTrajectoryReplayer"] = []

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.calls: list[tuple] = []
        FakeTrajectoryReplayer.instances.append(self)

    async def replay(self, trace_id, mode, *, llm_mode="recorded"):
        self.calls.append((trace_id, mode, llm_mode))
        return ReplayResult(
            trace_id=trace_id,
            mode=mode,
            status="ok",
            final_state="COMPLETED",
        )


@pytest.mark.asyncio
async def test_create_production_app_wires_mock_replayer(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("HARNESS_ENGINE_URL", "http://engine")
    monkeypatch.setenv("HARNESS_ENGINE_TOKEN", "engine-token")
    monkeypatch.setenv("HARNESS_TRACE_ROOT", str(tmp_path / "traces"))
    monkeypatch.setenv("HARNESS_CONTROL_TOKEN", "control-token")
    monkeypatch.setenv("HARNESS_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("HARNESS_LLM_URL", "http://llm")
    monkeypatch.setattr(production, "_STORE", None)
    monkeypatch.setattr(production, "_RECORDER", None)
    monkeypatch.setattr(production, "SQLiteStateStore", FakeStore)
    FakeTrajectoryReplayer.instances = []
    monkeypatch.setattr(
        production, "TrajectoryReplayer", FakeTrajectoryReplayer
    )

    class FakeLifecycle:
        async def start(self, run_id, workspace_id):
            return "trace-1"

        async def close(self, trace_id, status):
            return None

    monkeypatch.setattr(
        production,
        "RecorderTraceLifecycle",
        lambda recorder, ops: FakeLifecycle(),
    )
    monkeypatch.setattr(production, "_trace_recorder", lambda: "recorder")
    runtime = ReplayRuntime()
    monkeypatch.setattr(
        production, "build_runtime", lambda workspace_id: runtime
    )

    app = production.create_production_app()
    service = app.state.service
    assert callable(service.replayer_factory)

    created = await service.create(
        CreateRunRequest(task={}, workspace_id="demo-ws")
    )
    await asyncio.wait_for(service.wait(created.run_id), 1)

    result = await service.replay(
        created.run_id, "DETERMINISTIC_MOCK", "recorded"
    )

    assert result["trace_id"] == "trace-1"
    assert result["mode"] == "DETERMINISTIC_MOCK"
    assert result["status"] == "ok"
    assert result["final_state"] == "COMPLETED"

    replayer = FakeTrajectoryReplayer.instances[0]
    assert replayer.calls == [
        ("trace-1", ReplayMode.DETERMINISTIC_MOCK, "recorded")
    ]
    assert replayer.kwargs["trace_root"] == tmp_path / "traces"
    assert callable(replayer.kwargs["snapshotter_factory"])
    assert callable(replayer.kwargs["llm_factory"])

    replay_runtime = replayer.kwargs["runtime_factory"](
        tools="tools", llm="llm", workspace="workspace"
    )
    assert isinstance(replay_runtime, HarnessRuntime)
    assert replay_runtime.sandbox is None
    assert replay_runtime.tracer is None
