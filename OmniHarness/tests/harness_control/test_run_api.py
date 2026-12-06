"""Control-plane run API contract (spec §10.2).

Boundary fakes only: ``FakeRuntime`` implements the runtime seam and
``FakeTraceLifecycle`` the trace seam.  Synchronization uses events and bounded
``wait_for``; no fixed sleeps and no private-field assertions.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import httpx
import pytest
from pydantic import ValidationError

from harness_control.app import create_app
from harness_control.models import CreateRunRequest
from harness_control.service import HarnessControlService
from runtime.models import HarnessError, RunResult, RunState, RuntimeConfig

AUTH = {"Authorization": "Bearer t"}
BAD_AUTH = {"Authorization": "Bearer wrong"}


class FakeRuntime:
    """Runtime boundary fake for one workspace."""

    def __init__(self, *, aclose_fail: bool = False) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls: list[tuple] = []
        self.configs: list[object] = []
        self.status_value: RunState | None = None
        self.status_queries: list[str] = []
        self.status_gates: dict[str, asyncio.Event] = {}
        self.status_entered = asyncio.Event()
        self.aclose_calls = 0
        self.aclose_fail = aclose_fail
        # Default projection for runtimes that expose ``view``.
        self.view_projection: dict = {
            "current_step_id": None,
            "budget": {},
            "workspace_commit": None,
        }

    async def view(self, run_id):
        self.calls.append(("view", run_id))
        return dict(self.view_projection)

    async def aclose(self):
        self.aclose_calls += 1
        if self.aclose_fail:
            raise RuntimeError("sandbox close failed")

    async def start(self, task, config=None, *, run_id=None, trace_id=None):
        self.calls.append(("start", run_id, trace_id))
        self.configs.append(config)
        self.started.set()
        await self.release.wait()
        return RunResult(
            run_id=run_id,
            trace_id=trace_id or "trace-1",
            status=RunState.COMPLETED,
            started_at=datetime.now(timezone.utc),
        )

    async def status(self, run_id):
        self.status_queries.append(run_id)
        gate = self.status_gates.get(run_id)
        if gate is not None:
            self.status_entered.set()
            await gate.wait()
        if self.status_value is not None:
            return self.status_value
        return RunState.COMPLETED if self.release.is_set() else RunState.INIT

    async def pause(self, run_id):
        self.calls.append(("pause", run_id))

    async def resume(self, run_id, human_input=None):
        self.calls.append(("resume", run_id, human_input))

    async def cancel(self, run_id, reason="cancelled"):
        self.calls.append(("cancel", run_id, reason))

    async def interrupt(self, run_id, request):
        mode = request.mode.value if request.mode is not None else None
        self.calls.append(("interrupt", run_id, mode))
        return {
            "status": "applied",
            "mode": mode,
            "action": "append_constraint",
            "appended": True,
        }


class FakeTraceLifecycle:
    def __init__(self, *, fail_close: bool = False) -> None:
        self.started: list[tuple] = []
        self.closed: list[tuple] = []
        self.fail_close = fail_close

    async def start(self, run_id: str, workspace_id: str) -> str:
        self.started.append((run_id, workspace_id))
        return "trace-1"

    async def close(self, trace_id: str, status: str) -> None:
        self.closed.append((trace_id, status))
        if self.fail_close:
            raise RuntimeError("trace store unavailable")


class FailingRuntime(FakeRuntime):
    """Background start fails before the runtime records any status."""

    async def start(self, task, config=None, *, run_id=None, trace_id=None):
        self.calls.append(("start", run_id, trace_id))
        self.configs.append(config)
        self.started.set()
        raise RuntimeError("runtime start failed")


class CancellingRuntime(FakeRuntime):
    """Background start raises CancelledError (task cancelled mid-run)."""

    async def start(self, task, config=None, *, run_id=None, trace_id=None):
        self.calls.append(("start", run_id, trace_id))
        self.configs.append(config)
        self.started.set()
        raise asyncio.CancelledError


class PausedRuntime(FakeRuntime):
    """Start returns a non-terminal (pause/approval) result."""

    def __init__(self, paused_state: RunState) -> None:
        super().__init__()
        self.paused_state = paused_state

    async def start(self, task, config=None, *, run_id=None, trace_id=None):
        self.calls.append(("start", run_id, trace_id))
        self.configs.append(config)
        self.started.set()
        await self.release.wait()
        return RunResult(
            run_id=run_id,
            trace_id=trace_id or "trace-1",
            status=self.paused_state,
            started_at=datetime.now(timezone.utc),
        )

    async def status(self, run_id):
        self.status_queries.append(run_id)
        if self.release.is_set():
            return self.paused_state
        return RunState.INIT


class TerminalPauseRuntime(FakeRuntime):
    """Pause raises a HarnessError without a detail run_id."""

    async def pause(self, run_id):
        raise HarnessError("run_terminal", "cannot pause a terminal run")


class SuspendedRuntime(FakeRuntime):
    """Start suspends, then resume completes / cancel fails."""

    def __init__(self) -> None:
        super().__init__()
        self.current = RunState.INIT

    async def start(self, task, config=None, *, run_id=None, trace_id=None):
        self.calls.append(("start", run_id, trace_id))
        self.configs.append(config)
        self.started.set()
        await self.release.wait()
        self.current = RunState.WAITING_APPROVAL
        return RunResult(
            run_id=run_id,
            trace_id=trace_id or "trace-1",
            status=self.current,
            started_at=datetime.now(timezone.utc),
        )

    async def status(self, run_id):
        self.status_queries.append(run_id)
        return self.current

    async def resume(self, run_id, human_input=None):
        self.calls.append(("resume", run_id, human_input))
        self.current = RunState.COMPLETED
        return RunResult(
            run_id=run_id,
            trace_id="trace-1",
            status=self.current,
            started_at=datetime.now(timezone.utc),
        )

    async def cancel(self, run_id, reason="cancelled"):
        self.calls.append(("cancel", run_id, reason))
        self.current = RunState.FAILED


class Control:
    def __init__(
        self,
        runtime: FakeRuntime,
        service: HarnessControlService,
        app,
        trace: FakeTraceLifecycle,
        factory_calls: list[str],
    ) -> None:
        self.runtime = runtime
        self.service = service
        self.app = app
        self.trace = trace
        self.factory_calls = factory_calls

    def client(self) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=self.app)
        return httpx.AsyncClient(
            transport=transport, base_url="http://control"
        )

    async def create_run(
        self,
        client: httpx.AsyncClient,
        *,
        workspace_id: str = "demo-ws",
        task: dict | None = None,
        config: dict | None = None,
    ) -> dict:
        body: dict = {
            "task": task or {"goal": "demo"},
            "workspace_id": workspace_id,
        }
        if config is not None:
            body["config"] = config
        response = await client.post(
            "/api/v1/runs", headers=AUTH, json=body
        )
        assert response.status_code == 202, response.text
        return response.json()

    async def finish(self, run_id: str) -> None:
        self.runtime.release.set()
        await asyncio.wait_for(self.runtime.started.wait(), 1)
        await asyncio.wait_for(self.service.wait(run_id), 1)


@pytest.fixture
def control() -> Control:
    runtime = FakeRuntime()
    trace = FakeTraceLifecycle()
    factory_calls: list[str] = []

    def factory(workspace_id: str) -> FakeRuntime:
        factory_calls.append(workspace_id)
        return runtime

    service = HarnessControlService(factory, trace)
    app = create_app(service, token="t")
    return Control(runtime, service, app, trace, factory_calls)


@pytest.mark.asyncio
async def test_health_is_anonymous(control: Control) -> None:
    async with control.client() as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_auth_is_required_for_run_routes(control: Control) -> None:
    async with control.client() as client:
        missing = await client.post(
            "/api/v1/runs",
            json={"task": {}, "workspace_id": "demo-ws"},
        )
        wrong = await client.get("/api/v1/runs", headers=BAD_AUTH)
        unknown = await client.get("/api/v1/runs/nope")
    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert unknown.status_code == 401
    assert missing.json()["code"] == "unauthorized"
    assert set(missing.json()) == {"code", "message", "detail", "trace_id"}
    assert control.runtime.calls == []


@pytest.mark.asyncio
async def test_create_returns_init_then_completes(control: Control) -> None:
    async with control.client() as client:
        created = await control.create_run(client)
        assert created["status"] == RunState.INIT.value
        assert created["trace_id"] == "trace-1"
        run_id = created["run_id"]

        current = await client.get(f"/api/v1/runs/{run_id}", headers=AUTH)
        assert current.json()["status"] == RunState.INIT.value

        await control.finish(run_id)

        done = await client.get(f"/api/v1/runs/{run_id}", headers=AUTH)
        assert done.json()["status"] == RunState.COMPLETED.value

    assert ("start", run_id, "trace-1") in control.runtime.calls
    assert control.trace.closed == [("trace-1", RunState.COMPLETED.value)]


@pytest.mark.asyncio
async def test_status_refreshes_from_runtime_each_request(
    control: Control,
) -> None:
    async with control.client() as client:
        created = await control.create_run(client)
        run_id = created["run_id"]
        assert created["status"] == RunState.INIT.value

        control.runtime.status_value = RunState.EXECUTING_TOOL
        refreshed = await client.get(f"/api/v1/runs/{run_id}", headers=AUTH)
        assert refreshed.json()["status"] == RunState.EXECUTING_TOOL.value

        control.runtime.status_value = RunState.OBSERVING
        refreshed = await client.get(f"/api/v1/runs/{run_id}", headers=AUTH)
        assert refreshed.json()["status"] == RunState.OBSERVING.value

        await control.finish(run_id)


@pytest.mark.asyncio
async def test_runtime_factory_is_called_per_run_workspace() -> None:
    runtimes: dict[str, FakeRuntime] = {}
    seen: list[str] = []

    def factory(workspace_id: str) -> FakeRuntime:
        seen.append(workspace_id)
        runtimes[workspace_id] = FakeRuntime()
        return runtimes[workspace_id]

    trace = FakeTraceLifecycle()
    service = HarnessControlService(factory, trace)
    app = create_app(service, token="t")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://control"
    ) as client:
        first = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"task": {}, "workspace_id": "ws-a"},
        )
        second = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"task": {}, "workspace_id": "ws-b"},
        )
        assert first.status_code == 202
        assert second.status_code == 202
        assert first.json()["run_id"] != second.json()["run_id"]
        assert seen == ["ws-a", "ws-b"]

        for workspace_id, run_id in (
            ("ws-a", first.json()["run_id"]),
            ("ws-b", second.json()["run_id"]),
        ):
            runtime = runtimes[workspace_id]
            runtime.release.set()
            await asyncio.wait_for(runtime.started.wait(), 1)
            await asyncio.wait_for(service.wait(run_id), 1)

    assert runtimes["ws-a"] is not runtimes["ws-b"]
    assert len(trace.closed) == 2


@pytest.mark.asyncio
async def test_pause_resume_cancel_forward_to_runtime(
    control: Control,
) -> None:
    async with control.client() as client:
        run_id = (await control.create_run(client))["run_id"]

        paused = await client.post(
            f"/api/v1/runs/{run_id}/pause", headers=AUTH
        )
        resumed = await client.post(
            f"/api/v1/runs/{run_id}/resume", headers=AUTH
        )
        cancelled = await client.post(
            f"/api/v1/runs/{run_id}/cancel", headers=AUTH
        )

        assert paused.status_code == 200
        assert resumed.status_code == 200
        assert cancelled.status_code == 200

        await control.finish(run_id)

    assert ("pause", run_id) in control.runtime.calls
    assert ("resume", run_id, None) in control.runtime.calls
    assert ("cancel", run_id, "cancelled") in control.runtime.calls


@pytest.mark.asyncio
async def test_interrupt_forwards_strict_body(control: Control) -> None:
    async with control.client() as client:
        run_id = (await control.create_run(client))["run_id"]

        applied = await client.post(
            f"/api/v1/runs/{run_id}/interrupt",
            headers=AUTH,
            json={
                "instruction": "rewind",
                "mode": "APPEND_CONSTRAINT",
            },
        )
        assert applied.status_code == 200
        assert applied.json()["status"] == "applied"

        extra = await client.post(
            f"/api/v1/runs/{run_id}/interrupt",
            headers=AUTH,
            json={"instruction": "rewind", "unexpected": True},
        )
        assert extra.status_code == 422
        assert extra.json()["code"] == "invalid_argument"

        await control.finish(run_id)

    assert ("interrupt", run_id, "APPEND_CONSTRAINT") in control.runtime.calls


@pytest.mark.asyncio
async def test_unknown_run_returns_404(control: Control) -> None:
    async with control.client() as client:
        got = await client.get("/api/v1/runs/missing", headers=AUTH)
        paused = await client.post(
            "/api/v1/runs/missing/pause", headers=AUTH
        )
        interrupted = await client.post(
            "/api/v1/runs/missing/interrupt",
            headers=AUTH,
            json={"instruction": "x"},
        )
    for response in (got, paused, interrupted):
        assert response.status_code == 404
        assert response.json()["code"] == "run_not_found"
        assert set(response.json()) == {
            "code",
            "message",
            "detail",
            "trace_id",
        }


@pytest.mark.asyncio
async def test_create_validates_body_strictly(control: Control) -> None:
    async with control.client() as client:
        extra = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"task": {}, "workspace_id": "demo-ws", "extra": 1},
        )
        bad_workspace = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"task": {}, "workspace_id": "bad ws!"},
        )
        missing_task = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"workspace_id": "demo-ws"},
        )
    for response in (extra, bad_workspace, missing_task):
        assert response.status_code == 422
        assert response.json()["code"] == "invalid_argument"
    assert control.runtime.calls == []


@pytest.mark.asyncio
async def test_trace_close_failure_does_not_fail_the_run() -> None:
    runtime = FakeRuntime()
    trace = FakeTraceLifecycle(fail_close=True)
    service = HarnessControlService(lambda workspace_id: runtime, trace)
    app = create_app(service, token="t")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://control"
    ) as client:
        created = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"task": {}, "workspace_id": "demo-ws"},
        )
        assert created.status_code == 202
        run_id = created.json()["run_id"]

        runtime.release.set()
        await asyncio.wait_for(runtime.started.wait(), 1)
        result = await asyncio.wait_for(service.wait(run_id), 1)
        assert result.status == RunState.COMPLETED

        done = await client.get(f"/api/v1/runs/{run_id}", headers=AUTH)
        assert done.status_code == 200
        assert done.json()["status"] == RunState.COMPLETED.value

    assert trace.closed == [("trace-1", RunState.COMPLETED.value)]


@pytest.mark.asyncio
async def test_create_request_model_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        CreateRunRequest(
            task={}, workspace_id="demo-ws", unexpected="nope"
        )


def build(
    runtime: FakeRuntime,
    trace: FakeTraceLifecycle | None = None,
    *,
    raise_app_exceptions: bool = True,
) -> tuple[HarnessControlService, FakeTraceLifecycle, httpx.AsyncClient]:
    trace = trace if trace is not None else FakeTraceLifecycle()
    service = HarnessControlService(lambda workspace_id: runtime, trace)
    app = create_app(service, token="t")
    transport = httpx.ASGITransport(
        app=app, raise_app_exceptions=raise_app_exceptions
    )
    client = httpx.AsyncClient(
        transport=transport, base_url="http://control"
    )
    return service, trace, client


@pytest.mark.asyncio
async def test_create_forwards_validated_runtime_config(
    control: Control,
) -> None:
    async with control.client() as client:
        created = await control.create_run(
            client, config={"max_steps": 5}
        )
        run_id = created["run_id"]
        await control.finish(run_id)

    received = control.runtime.configs[0]
    assert isinstance(received, RuntimeConfig)
    assert received.max_steps == 5
    assert ("start", run_id, "trace-1") in control.runtime.calls


@pytest.mark.asyncio
async def test_invalid_config_is_422_before_any_side_effect(
    control: Control,
) -> None:
    async with control.client() as client:
        response = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={
                "task": {},
                "workspace_id": "demo-ws",
                "config": {"unknown_setting": True},
            },
        )

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "invalid_config"
    assert set(body) == {"code", "message", "detail", "trace_id"}
    assert body["detail"]["errors"][0]["type"] == "extra_forbidden"
    assert control.factory_calls == []
    assert control.trace.started == []
    assert control.runtime.calls == []


@pytest.mark.asyncio
async def test_background_start_failure_reports_failed() -> None:
    runtime = FailingRuntime()
    service, trace, client = build(runtime)
    async with client:
        created = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"task": {}, "workspace_id": "demo-ws"},
        )
        assert created.status_code == 202
        run_id = created.json()["run_id"]

        await asyncio.wait_for(runtime.started.wait(), 1)
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(service.wait(run_id), 1)

        done = await client.get(f"/api/v1/runs/{run_id}", headers=AUTH)
        assert done.status_code == 200
        assert done.json()["status"] == RunState.FAILED.value

    assert trace.closed == [("trace-1", RunState.FAILED.value)]


@pytest.mark.asyncio
async def test_background_cancellation_reports_failed_and_closes_trace() -> None:
    runtime = CancellingRuntime()
    service, trace, client = build(runtime)
    async with client:
        created = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"task": {}, "workspace_id": "demo-ws"},
        )
        assert created.status_code == 202
        run_id = created.json()["run_id"]

        await asyncio.wait_for(runtime.started.wait(), 1)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(service.wait(run_id), 1)

        done = await client.get(f"/api/v1/runs/{run_id}", headers=AUTH)
        assert done.status_code == 200
        assert done.json()["status"] == RunState.FAILED.value

    assert trace.closed == [("trace-1", "CANCELLED")]


@pytest.mark.parametrize(
    "paused_state",
    [RunState.INTERRUPTED, RunState.WAITING_APPROVAL],
)
@pytest.mark.asyncio
async def test_non_terminal_result_keeps_trace_open(
    paused_state: RunState,
) -> None:
    runtime = PausedRuntime(paused_state)
    service, trace, client = build(runtime)
    async with client:
        created = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"task": {}, "workspace_id": "demo-ws"},
        )
        assert created.status_code == 202
        run_id = created.json()["run_id"]

        runtime.release.set()
        await asyncio.wait_for(runtime.started.wait(), 1)
        result = await asyncio.wait_for(service.wait(run_id), 1)
        assert result.status == paused_state

        view = await client.get(f"/api/v1/runs/{run_id}", headers=AUTH)
        assert view.json()["status"] == paused_state.value

    assert trace.closed == []


@pytest.mark.asyncio
async def test_resume_after_suspension_closes_trace_once() -> None:
    runtime = SuspendedRuntime()
    service, trace, client = build(runtime)
    async with client:
        created = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"task": {}, "workspace_id": "demo-ws"},
        )
        assert created.status_code == 202
        run_id = created.json()["run_id"]

        runtime.release.set()
        await asyncio.wait_for(runtime.started.wait(), 1)
        result = await asyncio.wait_for(service.wait(run_id), 1)
        assert result.status == RunState.WAITING_APPROVAL
        assert trace.closed == []

        suspended = await client.get(
            f"/api/v1/runs/{run_id}", headers=AUTH
        )
        assert suspended.json()["status"] == RunState.WAITING_APPROVAL.value

        resumed = await client.post(
            f"/api/v1/runs/{run_id}/resume", headers=AUTH
        )
        assert resumed.status_code == 200
        assert resumed.json()["status"] == RunState.COMPLETED.value
        assert trace.closed == [("trace-1", RunState.COMPLETED.value)]

        second_resume = await client.post(
            f"/api/v1/runs/{run_id}/resume", headers=AUTH
        )
        cancelled = await client.post(
            f"/api/v1/runs/{run_id}/cancel", headers=AUTH
        )
        assert second_resume.status_code == 200
        assert cancelled.status_code == 200

    assert trace.closed == [("trace-1", RunState.COMPLETED.value)]


@pytest.mark.asyncio
async def test_cancel_suspended_run_closes_trace_failed() -> None:
    runtime = SuspendedRuntime()
    service, trace, client = build(runtime)
    async with client:
        created = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"task": {}, "workspace_id": "demo-ws"},
        )
        assert created.status_code == 202
        run_id = created.json()["run_id"]

        runtime.release.set()
        await asyncio.wait_for(runtime.started.wait(), 1)
        result = await asyncio.wait_for(service.wait(run_id), 1)
        assert result.status == RunState.WAITING_APPROVAL
        assert trace.closed == []

        cancelled = await client.post(
            f"/api/v1/runs/{run_id}/cancel", headers=AUTH
        )
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == RunState.FAILED.value

    assert trace.closed == [("trace-1", RunState.FAILED.value)]


@pytest.mark.asyncio
async def test_list_snapshots_handles_before_awaiting_status() -> None:
    runtime = FakeRuntime()
    service = HarnessControlService(lambda workspace_id: runtime, None)
    first = await service.create(
        CreateRunRequest(task={}, workspace_id="demo-ws")
    )

    gate = asyncio.Event()
    runtime.status_gates[first.run_id] = gate
    listing = asyncio.create_task(service.list())
    await asyncio.wait_for(runtime.status_entered.wait(), 1)

    second = await service.create(
        CreateRunRequest(task={}, workspace_id="demo-ws")
    )
    gate.set()
    views = await asyncio.wait_for(listing, 1)
    assert [view.run_id for view in views] == [first.run_id]

    runtime.release.set()
    await asyncio.wait_for(runtime.started.wait(), 1)
    await asyncio.wait_for(service.wait(first.run_id), 1)
    await asyncio.wait_for(service.wait(second.run_id), 1)


@pytest.mark.asyncio
async def test_resume_forwards_human_input_strictly(control: Control) -> None:
    async with control.client() as client:
        run_id = (await control.create_run(client))["run_id"]

        resumed = await client.post(
            f"/api/v1/runs/{run_id}/resume",
            headers=AUTH,
            json={"human_input": "please continue"},
        )
        extra = await client.post(
            f"/api/v1/runs/{run_id}/resume",
            headers=AUTH,
            json={"human_input": "x", "extra": 1},
        )
        assert resumed.status_code == 200
        assert extra.status_code == 422
        assert extra.json()["code"] == "invalid_argument"

        await control.finish(run_id)

    assert ("resume", run_id, "please continue") in control.runtime.calls


@pytest.mark.asyncio
async def test_non_ascii_bearer_token_is_rejected(control: Control) -> None:
    async with control.client() as client:
        response = await client.get(
            "/api/v1/runs",
            headers=[(b"authorization", b"Bearer caf\xe9")],
        )
    assert response.status_code == 401
    assert response.json()["code"] == "unauthorized"


@pytest.mark.asyncio
async def test_error_envelope_carries_trace_id_for_known_run() -> None:
    runtime = TerminalPauseRuntime()
    service, _trace, client = build(runtime)
    async with client:
        created = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"task": {}, "workspace_id": "demo-ws"},
        )
        run_id = created.json()["run_id"]

        paused = await client.post(
            f"/api/v1/runs/{run_id}/pause", headers=AUTH
        )
        assert paused.status_code == 409
        body = paused.json()
        assert body["code"] == "run_terminal"
        assert body["trace_id"] == "trace-1"

        runtime.release.set()
        await asyncio.wait_for(runtime.started.wait(), 1)
        await asyncio.wait_for(service.wait(run_id), 1)


@pytest.mark.asyncio
async def test_unhandled_create_error_returns_internal_error_envelope() -> None:
    def broken_factory(workspace_id: str):
        raise RuntimeError("factory unavailable")

    service = HarnessControlService(broken_factory, FakeTraceLifecycle())
    app = create_app(service, token="t")
    transport = httpx.ASGITransport(
        app=app, raise_app_exceptions=False
    )
    async with httpx.AsyncClient(
        transport=transport, base_url="http://control"
    ) as client:
        response = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"task": {}, "workspace_id": "demo-ws"},
        )

    assert response.status_code == 500
    body = response.json()
    assert body["code"] == "internal_error"
    assert set(body) == {"code", "message", "detail", "trace_id"}


@pytest.mark.asyncio
async def test_sandbox_closes_once_on_completion(control: Control) -> None:
    async with control.client() as client:
        run_id = (await control.create_run(client))["run_id"]
        await control.finish(run_id)
        assert control.runtime.aclose_calls == 1

        await client.post(f"/api/v1/runs/{run_id}/cancel", headers=AUTH)

    assert control.runtime.aclose_calls == 1


@pytest.mark.asyncio
async def test_sandbox_closes_once_on_background_failure() -> None:
    runtime = FailingRuntime()
    service, _trace, client = build(runtime)
    async with client:
        created = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"task": {}, "workspace_id": "demo-ws"},
        )
        run_id = created.json()["run_id"]
        await asyncio.wait_for(runtime.started.wait(), 1)
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(service.wait(run_id), 1)

    assert runtime.aclose_calls == 1


@pytest.mark.asyncio
async def test_sandbox_close_failure_keeps_completed_status() -> None:
    runtime = FakeRuntime(aclose_fail=True)
    service, _trace, client = build(runtime)
    async with client:
        created = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"task": {}, "workspace_id": "demo-ws"},
        )
        run_id = created.json()["run_id"]
        runtime.release.set()
        await asyncio.wait_for(runtime.started.wait(), 1)
        await asyncio.wait_for(service.wait(run_id), 1)

        done = await client.get(f"/api/v1/runs/{run_id}", headers=AUTH)

    assert done.json()["status"] == RunState.COMPLETED.value
    assert runtime.aclose_calls == 1


@pytest.mark.asyncio
async def test_sandbox_closes_once_after_resume() -> None:
    runtime = SuspendedRuntime()
    service, _trace, client = build(runtime)
    async with client:
        created = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"task": {}, "workspace_id": "demo-ws"},
        )
        run_id = created.json()["run_id"]
        runtime.release.set()
        await asyncio.wait_for(runtime.started.wait(), 1)
        await asyncio.wait_for(service.wait(run_id), 1)
        assert runtime.aclose_calls == 0

        await client.post(f"/api/v1/runs/{run_id}/resume", headers=AUTH)
        assert runtime.aclose_calls == 1

        await client.post(f"/api/v1/runs/{run_id}/cancel", headers=AUTH)

    assert runtime.aclose_calls == 1


@pytest.mark.asyncio
async def test_sandbox_closes_once_after_cancel() -> None:
    runtime = SuspendedRuntime()
    service, _trace, client = build(runtime)
    async with client:
        created = await client.post(
            "/api/v1/runs",
            headers=AUTH,
            json={"task": {}, "workspace_id": "demo-ws"},
        )
        run_id = created.json()["run_id"]
        runtime.release.set()
        await asyncio.wait_for(runtime.started.wait(), 1)
        await asyncio.wait_for(service.wait(run_id), 1)

        await client.post(f"/api/v1/runs/{run_id}/cancel", headers=AUTH)

    assert runtime.aclose_calls == 1


class _CountingTrace(FakeTraceLifecycle):
    def __init__(self) -> None:
        super().__init__()
        self._count = 0

    async def start(self, run_id: str, workspace_id: str) -> str:
        self._count += 1
        trace_id = f"trace-{self._count}"
        self.started.append((run_id, workspace_id))
        return trace_id


@pytest.mark.asyncio
async def test_active_trace_for_workspace_selects_newest_open_run() -> None:
    first_runtime = PausedRuntime(RunState.WAITING_APPROVAL)
    second_runtime = FakeRuntime()
    runtimes = [first_runtime, second_runtime]

    def factory(workspace_id: str) -> FakeRuntime:
        return runtimes.pop(0)

    trace = _CountingTrace()
    service = HarnessControlService(factory, trace)

    first = await service.create(
        CreateRunRequest(task={}, workspace_id="ws-a")
    )
    first_runtime.release.set()
    await asyncio.wait_for(first_runtime.started.wait(), 1)
    await asyncio.wait_for(service.wait(first.run_id), 1)

    # A waiting-approval run is non-terminal: its trace stays active.
    assert service.active_trace_for_workspace("ws-a") == "trace-1"
    assert service.active_trace_for_workspace("ws-b") is None

    second = await service.create(
        CreateRunRequest(task={}, workspace_id="ws-a")
    )
    assert service.active_trace_for_workspace("ws-a") == "trace-2"

    # The newest run completes and closes its trace, so the older open run is
    # selected again.
    second_runtime.release.set()
    await asyncio.wait_for(second_runtime.started.wait(), 1)
    await asyncio.wait_for(service.wait(second.run_id), 1)
    assert service.active_trace_for_workspace("ws-a") == "trace-1"



@pytest.mark.asyncio
async def test_run_view_projects_step_budget_and_commit(control: Control) -> None:
    async with control.client() as client:
        run_id = (await control.create_run(client))["run_id"]

    control.runtime.view_projection = {
        "current_step_id": "step-7",
        "budget": {"used_tokens": 42, "remaining_tokens": 958},
        "workspace_commit": "c0ffee",
    }

    view = await control.service.get(run_id)

    assert view.current_step_id == "step-7"
    assert view.budget == {"used_tokens": 42, "remaining_tokens": 958}
    assert view.workspace_commit == "c0ffee"
    assert ("view", run_id) in control.runtime.calls

    control.runtime.release.set()
    await asyncio.wait_for(control.runtime.started.wait(), 1)
    await asyncio.wait_for(control.service.wait(run_id), 1)
