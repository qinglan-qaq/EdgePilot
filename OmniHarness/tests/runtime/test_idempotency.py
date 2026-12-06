"""Idempotent tool-call wrapper (spec §8.3, §8.7, §8.8).

The tests drive the public ``IdempotentToolWrapper``/``HarnessRuntime`` seams
with boundary fakes and a real SQLite state store.  Waiting is bounded by
injected timeouts and events; no test sleeps to infer that work happened.
"""

from __future__ import annotations

import asyncio
import hashlib
import json

import pytest

from runtime.engine import HarnessRuntime
from runtime.idempotency import IdempotentToolWrapper
from runtime.models import LLMResponse, RunState, ToolResult, ToolSpec
from runtime.state_store import SQLiteStateStore
from tests.runtime.support import FakeTools, FakeWorkspace, ScriptedLLM


def idempotency_key(
    run_id: str, step_id: str, tool_name: str, args: dict
) -> str:
    """Independent copy of the §8.3 key recipe, used to inspect the store."""
    raw = run_id + step_id + tool_name + json.dumps(
        args,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode()).hexdigest()


class GatedTools(FakeTools):
    """Boundary fake whose execution stays in flight until released."""

    def __init__(self, *, specs: list[ToolSpec] | None = None) -> None:
        super().__init__(specs=specs)
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.active = 0
        self.max_active = 0

    async def execute(self, name: str, args: dict, ctx):
        self.started.set()
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await self.release.wait()
        finally:
            self.active -= 1
        self.executions.append(name)
        return ToolResult(
            ok=True,
            data={
                "name": name,
                "args": args,
                "run_id": ctx.run_id,
                "step_id": ctx.step_id,
            },
        )


class SequenceTools(FakeTools):
    """Boundary fake returning one queued ``ToolResult`` per execution."""

    def __init__(self, results: list[ToolResult]) -> None:
        super().__init__()
        self.results = list(results)

    async def execute(self, name: str, args: dict, ctx):
        self.executions.append(name)
        return self.results.pop(0)


class RaisingTools(FakeTools):
    """Boundary fake raising at the tool boundary."""

    async def execute(self, name: str, args: dict, ctx):
        self.executions.append(name)
        raise RuntimeError("boom")


class RunningObservingStore(SQLiteStateStore):
    """Real SQLite store that signals when a reader sees ``running``."""

    def __init__(self, path) -> None:
        super().__init__(path)
        self.running_seen = asyncio.Event()

    def get_idempotent(self, key: str) -> dict | None:
        value = super().get_idempotent(key)
        if value is not None and value.get("status") == "running":
            self.running_seen.set()
        return value


@pytest.fixture
def store(tmp_path):
    value = SQLiteStateStore(tmp_path / "idempotency.db")
    yield value
    value.close()


@pytest.mark.asyncio
async def test_non_idempotent_tool_runs_once(store: SQLiteStateStore) -> None:
    tools = FakeTools()
    wrapper = IdempotentToolWrapper(tools, store)

    first = await wrapper.execute(
        run_id="r", step_id="s", tool_name="notify", args={"x": 1},
        idempotent=False,
    )
    second = await wrapper.execute(
        run_id="r", step_id="s", tool_name="notify", args={"x": 1},
        idempotent=False,
    )

    assert first.ok is True
    assert first.idempotent_reused is False
    assert first.forced is False
    assert tools.executions == ["notify"]
    assert second.ok is True
    assert second.idempotent_reused is True
    assert second.forced is False
    assert second.data == first.data

    cached = store.get_idempotent(
        idempotency_key("r", "s", "notify", {"x": 1})
    )
    assert cached is not None
    assert cached["status"] == "succeeded"


@pytest.mark.asyncio
async def test_idempotent_tool_executes_every_call(
    store: SQLiteStateStore,
) -> None:
    tools = FakeTools()
    wrapper = IdempotentToolWrapper(tools, store)

    for _ in range(2):
        result = await wrapper.execute(
            run_id="r", step_id="s", tool_name="read", args={"x": 1},
            idempotent=True,
        )
        assert result.idempotent_reused is False

    assert tools.executions == ["read", "read"]
    assert store.get_idempotent(
        idempotency_key("r", "s", "read", {"x": 1})
    ) is None


@pytest.mark.asyncio
async def test_key_is_argument_order_insensitive(
    store: SQLiteStateStore,
) -> None:
    tools = FakeTools()
    wrapper = IdempotentToolWrapper(tools, store)

    first = await wrapper.execute(
        run_id="r", step_id="s", tool_name="notify",
        args={"alpha": 1, "beta": {"y": 2, "x": 3}}, idempotent=False,
    )
    second = await wrapper.execute(
        run_id="r", step_id="s", tool_name="notify",
        args={"beta": {"x": 3, "y": 2}, "alpha": 1}, idempotent=False,
    )

    assert tools.executions == ["notify"]
    assert second.idempotent_reused is True
    assert second.data == first.data


@pytest.mark.asyncio
async def test_failed_result_is_not_retried(store: SQLiteStateStore) -> None:
    failure = ToolResult(
        ok=False,
        data=None,
        error={"message": "boom"},
        error_code="tool_failed",
        attempts=2,
    )
    tools = SequenceTools([failure, ToolResult(ok=True, data={"unused": True})])
    wrapper = IdempotentToolWrapper(tools, store)

    first = await wrapper.execute(
        run_id="r", step_id="s", tool_name="notify", args={"x": 1},
        idempotent=False,
    )
    second = await wrapper.execute(
        run_id="r", step_id="s", tool_name="notify", args={"x": 1},
        idempotent=False,
    )

    assert first.ok is False
    assert first.error_code == "tool_failed"
    assert tools.executions == ["notify"]
    assert second.ok is False
    assert second.error_code == "tool_failed"
    assert second.error == {"message": "boom"}
    assert second.attempts == 2
    assert second.idempotent_reused is True
    assert second.forced is False

    cached = store.get_idempotent(
        idempotency_key("r", "s", "notify", {"x": 1})
    )
    assert cached is not None
    assert cached["status"] == "failed"
    assert cached["result"]["forced"] is False


@pytest.mark.asyncio
async def test_force_retries_failed_result_and_marks_forced(
    store: SQLiteStateStore,
) -> None:
    failure = ToolResult(
        ok=False,
        data=None,
        error={"message": "boom"},
        error_code="tool_failed",
        attempts=2,
    )
    tools = SequenceTools([failure, ToolResult(ok=True, data={"retried": True})])
    wrapper = IdempotentToolWrapper(tools, store)

    first = await wrapper.execute(
        run_id="r", step_id="s", tool_name="notify", args={"x": 1},
        idempotent=False,
    )
    retried = await wrapper.execute(
        run_id="r", step_id="s", tool_name="notify", args={"x": 1},
        idempotent=False, force=True,
    )

    assert first.ok is False
    assert first.forced is False
    assert retried.ok is True
    assert retried.data == {"retried": True}
    assert retried.idempotent_reused is False
    assert retried.forced is True
    # The forced attempt is the third attempt overall (tool reported 2 on the
    # first failed attempt).
    assert retried.attempts == 3
    assert tools.executions == ["notify", "notify"]

    cached = store.get_idempotent(
        idempotency_key("r", "s", "notify", {"x": 1})
    )
    assert cached is not None
    assert cached["status"] == "succeeded"
    assert cached["result"]["forced"] is True


@pytest.mark.asyncio
async def test_running_call_is_waited_for_and_reused(tmp_path) -> None:
    store = RunningObservingStore(tmp_path / "running.db")
    tools = GatedTools()
    first_wrapper = IdempotentToolWrapper(
        tools, store, in_flight_timeout=1.0, poll_interval=0.005
    )
    second_wrapper = IdempotentToolWrapper(
        tools, store, in_flight_timeout=1.0, poll_interval=0.005
    )
    try:
        first_task = asyncio.create_task(
            first_wrapper.execute(
                run_id="r", step_id="s", tool_name="notify",
                args={"x": 1}, idempotent=False,
            )
        )
        await tools.started.wait()

        second_task = asyncio.create_task(
            second_wrapper.execute(
                run_id="r", step_id="s", tool_name="notify",
                args={"x": 1}, idempotent=False,
            )
        )
        # Bounded wait: the second caller must observe the persisted running
        # row before the first execution is released.
        await asyncio.wait_for(store.running_seen.wait(), timeout=1.0)
        tools.release.set()

        first, second = await asyncio.gather(first_task, second_task)
    finally:
        tools.release.set()
        store.close()

    assert first.ok is True
    assert second.ok is True
    assert second.idempotent_reused is True
    assert second.data == first.data
    assert tools.executions == ["notify"]


@pytest.mark.asyncio
async def test_in_flight_timeout_returns_tool_in_flight(tmp_path) -> None:
    store = RunningObservingStore(tmp_path / "timeout.db")
    tools = GatedTools()
    first_wrapper = IdempotentToolWrapper(tools, store)
    waiting_wrapper = IdempotentToolWrapper(
        tools, store, in_flight_timeout=0.05, poll_interval=0.005
    )
    try:
        first_task = asyncio.create_task(
            first_wrapper.execute(
                run_id="r", step_id="s", tool_name="notify",
                args={"x": 1}, idempotent=False,
            )
        )
        await tools.started.wait()

        result = await waiting_wrapper.execute(
            run_id="r", step_id="s", tool_name="notify",
            args={"x": 1}, idempotent=False,
        )

        assert result.ok is False
        assert result.error_code == "tool_in_flight"
        assert result.idempotent_reused is False
        # The original execution is unaffected by the waiter timing out.
        assert tools.executions == []

        tools.release.set()
        first = await first_task
    finally:
        tools.release.set()
        store.close()

    assert first.ok is True
    assert tools.executions == ["notify"]


@pytest.mark.asyncio
async def test_concurrent_same_key_executes_once(store: SQLiteStateStore) -> None:
    tools = GatedTools()
    wrapper = IdempotentToolWrapper(tools, store, in_flight_timeout=1.0)

    first_task = asyncio.create_task(
        wrapper.execute(
            run_id="r", step_id="s", tool_name="notify", args={"x": 1},
            idempotent=False,
        )
    )
    await tools.started.wait()
    second_task = asyncio.create_task(
        wrapper.execute(
            run_id="r", step_id="s", tool_name="notify", args={"x": 1},
            idempotent=False,
        )
    )
    tools.release.set()

    first, second = await asyncio.gather(first_task, second_task)

    assert first.ok is True
    assert second.ok is True
    assert second.idempotent_reused is True
    assert tools.executions == ["notify"]
    # The per-key lock prevented a second concurrent entry into the tool.
    assert tools.max_active == 1


@pytest.mark.asyncio
async def test_runtime_uses_wrapper_for_non_idempotent_spec(
    store: SQLiteStateStore,
) -> None:
    specs = [ToolSpec(name="notify", idempotent=False)]
    tools = FakeTools(specs=specs)
    wrapper = IdempotentToolWrapper(tools, store)

    # A settled attempt with the same run/step/args must be reused by the
    # runtime instead of executing the side effect again.
    await wrapper.execute(
        run_id="run-int", step_id="s1", tool_name="notify",
        args={"x": 1}, idempotent=False,
    )

    runtime = HarnessRuntime(
        store=store,
        llm=ScriptedLLM(
            [
                LLMResponse(
                    tool_calls=[
                        {"id": "s1", "name": "notify", "arguments": {"x": 1}}
                    ]
                ),
                LLMResponse(content="done"),
            ]
        ),
        tools=wrapper,
        workspace=FakeWorkspace(),
        sandbox=object(),
        tool_specs=specs,
    )
    result = await runtime.start({"goal": "notify once"}, run_id="run-int")

    assert result.status == RunState.COMPLETED
    assert tools.executions == ["notify"]

    tool_results = [
        event
        for event in store.load_events("run-int")
        if event["type"] == "TOOL_RESULT"
    ]
    assert len(tool_results) == 1
    assert tool_results[0]["payload"]["idempotent_reused"] is True


@pytest.mark.asyncio
async def test_same_wrapper_contender_times_out_instead_of_blocking(
    tmp_path,
) -> None:
    """The per-key lock must not be held across the tool execution."""
    store = RunningObservingStore(tmp_path / "same-wrapper.db")
    tools = GatedTools()
    wrapper = IdempotentToolWrapper(
        tools, store, in_flight_timeout=0.05, poll_interval=0.005
    )
    try:
        first_task = asyncio.create_task(
            wrapper.execute(
                run_id="r", step_id="s", tool_name="notify",
                args={"x": 1}, idempotent=False,
            )
        )
        await tools.started.wait()

        result = await wrapper.execute(
            run_id="r", step_id="s", tool_name="notify",
            args={"x": 1}, idempotent=False,
        )

        assert result.ok is False
        assert result.error_code == "tool_in_flight"
        assert tools.executions == []

        tools.release.set()
        first = await first_task
    finally:
        tools.release.set()
        store.close()

    assert first.ok is True
    assert tools.executions == ["notify"]


@pytest.mark.asyncio
async def test_two_wrappers_two_connections_execute_once(tmp_path) -> None:
    path = tmp_path / "two-connections.db"
    store_a = RunningObservingStore(path)
    store_b = RunningObservingStore(path)
    tools = GatedTools()
    wrapper_a = IdempotentToolWrapper(
        tools, store_a, in_flight_timeout=1.0, poll_interval=0.005
    )
    wrapper_b = IdempotentToolWrapper(
        tools, store_b, in_flight_timeout=1.0, poll_interval=0.005
    )
    try:
        first_task = asyncio.create_task(
            wrapper_a.execute(
                run_id="r", step_id="s", tool_name="notify",
                args={"x": 1}, idempotent=False,
            )
        )
        await tools.started.wait()

        second_task = asyncio.create_task(
            wrapper_b.execute(
                run_id="r", step_id="s", tool_name="notify",
                args={"x": 1}, idempotent=False,
            )
        )
        await asyncio.wait_for(store_b.running_seen.wait(), timeout=1.0)
        tools.release.set()

        first, second = await asyncio.gather(first_task, second_task)
    finally:
        tools.release.set()
        store_a.close()
        store_b.close()

    assert first.ok is True
    assert second.ok is True
    assert second.idempotent_reused is True
    assert tools.executions == ["notify"]
    assert tools.max_active == 1


def test_claim_idempotent_is_atomic_across_connections(tmp_path) -> None:
    path = tmp_path / "claim.db"
    store_a = SQLiteStateStore(path)
    store_b = SQLiteStateStore(path)
    try:
        assert store_a.claim_idempotent("k", "r", "s") is True
        assert store_b.claim_idempotent("k", "r", "s") is False

        store_a.put_idempotent(
            "k", "r", "s", "failed", {"ok": False, "attempts": 1}
        )
        assert (
            store_b.claim_idempotent(
                "k", "r", "s", expected_status="failed"
            )
            is True
        )
        assert (
            store_a.claim_idempotent(
                "k", "r", "s", expected_status="failed"
            )
            is False
        )
    finally:
        store_a.close()
        store_b.close()


@pytest.mark.asyncio
async def test_raised_tool_exception_leaves_failed_not_running(
    store: SQLiteStateStore,
) -> None:
    tools = RaisingTools()
    wrapper = IdempotentToolWrapper(tools, store)

    with pytest.raises(RuntimeError, match="boom"):
        await wrapper.execute(
            run_id="r", step_id="s", tool_name="notify", args={"x": 1},
            idempotent=False,
        )

    cached = store.get_idempotent(
        idempotency_key("r", "s", "notify", {"x": 1})
    )
    assert cached is not None
    assert cached["status"] == "failed"
    assert cached["result"]["ok"] is False
    assert cached["result"]["error_code"] == "tool_error"
    assert cached["result"]["error"]["type"] == "RuntimeError"
    assert cached["result"]["forced"] is False


@pytest.mark.asyncio
async def test_cancellation_does_not_leave_running(
    store: SQLiteStateStore,
) -> None:
    tools = GatedTools()
    wrapper = IdempotentToolWrapper(tools, store)
    key = idempotency_key("r", "s", "notify", {"x": 1})

    task = asyncio.create_task(
        wrapper.execute(
            run_id="r", step_id="s", tool_name="notify", args={"x": 1},
            idempotent=False,
        )
    )
    await tools.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    cached = store.get_idempotent(key)
    assert cached is not None
    assert cached["status"] == "failed"
    assert cached["result"]["error"]["type"] == "CancelledError"
    tools.release.set()


@pytest.mark.asyncio
async def test_unicode_args_use_engine_canonical_json(
    store: SQLiteStateStore,
) -> None:
    tools = FakeTools()
    wrapper = IdempotentToolWrapper(tools, store)
    args = {"name": "工具", "emoji": "✅"}

    first = await wrapper.execute(
        run_id="r", step_id="s", tool_name="notify", args=args,
        idempotent=False,
    )
    second = await wrapper.execute(
        run_id="r", step_id="s", tool_name="notify", args=dict(args),
        idempotent=False,
    )

    assert tools.executions == ["notify"]
    assert first.idempotent_reused is False
    assert second.idempotent_reused is True
    cached = store.get_idempotent(
        idempotency_key("r", "s", "notify", args)
    )
    assert cached is not None
    assert cached["status"] == "succeeded"


@pytest.mark.asyncio
async def test_spec_mandated_key_concatenation_collision(
    store: SQLiteStateStore,
) -> None:
    """Characterize the delimiter-free §8.3 key; the formula must not change."""
    tools = FakeTools()
    wrapper = IdempotentToolWrapper(tools, store)

    assert idempotency_key("ab", "c", "notify", {}) == idempotency_key(
        "a", "bc", "notify", {}
    )

    first = await wrapper.execute(
        run_id="ab", step_id="c", tool_name="notify", args={},
        idempotent=False,
    )
    second = await wrapper.execute(
        run_id="a", step_id="bc", tool_name="notify", args={},
        idempotent=False,
    )

    # Distinct logical calls collide by spec; the second is treated as a reuse.
    assert first.ok is True
    assert second.idempotent_reused is True
    assert tools.executions == ["notify"]


@pytest.mark.asyncio
async def test_runtime_builds_wrapper_for_plain_registry(
    store: SQLiteStateStore,
) -> None:
    specs = [ToolSpec(name="notify", idempotent=False)]
    tools = FakeTools(specs=specs)
    args = {"x": 1}
    key = idempotency_key("run-plain", "s1", "notify", args)
    store.put_idempotent(
        key,
        "run-plain",
        "s1",
        "succeeded",
        {
            "ok": True,
            "data": {"cached": True},
            "error": None,
            "error_code": None,
            "attempts": 1,
            "forced": False,
        },
    )

    runtime = HarnessRuntime(
        store=store,
        llm=ScriptedLLM(
            [
                LLMResponse(
                    tool_calls=[
                        {"id": "s1", "name": "notify", "arguments": args}
                    ]
                ),
                LLMResponse(content="done"),
            ]
        ),
        tools=tools,
        workspace=FakeWorkspace(),
        sandbox=object(),
        tool_specs=specs,
    )
    result = await runtime.start({"goal": "plain registry"}, run_id="run-plain")

    assert result.status == RunState.COMPLETED
    assert tools.executions == []
    tool_result = next(
        event
        for event in store.load_events("run-plain")
        if event["type"] == "TOOL_RESULT"
    )
    assert tool_result["payload"]["idempotent_reused"] is True
    assert tool_result["payload"]["result"] == {"cached": True}


@pytest.mark.asyncio
async def test_runtime_idempotent_spec_executes_directly(
    store: SQLiteStateStore,
) -> None:
    specs = [ToolSpec(name="read", idempotent=True)]
    tools = FakeTools(specs=specs)
    args = {"path": "a.txt"}
    key = idempotency_key("run-direct", "s1", "read", args)
    store.put_idempotent(
        key,
        "run-direct",
        "s1",
        "succeeded",
        {"ok": True, "data": {"cached": True}, "attempts": 1},
    )

    runtime = HarnessRuntime(
        store=store,
        llm=ScriptedLLM(
            [
                LLMResponse(
                    tool_calls=[
                        {"id": "s1", "name": "read", "arguments": args}
                    ]
                ),
                LLMResponse(content="done"),
            ]
        ),
        tools=tools,
        workspace=FakeWorkspace(),
        sandbox=object(),
        tool_specs=specs,
    )
    result = await runtime.start({"goal": "direct"}, run_id="run-direct")

    assert result.status == RunState.COMPLETED
    assert tools.executions == ["read"]
    tool_result = next(
        event
        for event in store.load_events("run-direct")
        if event["type"] == "TOOL_RESULT"
    )
    assert tool_result["payload"]["idempotent_reused"] is False


@pytest.mark.asyncio
async def test_runtime_forced_retry_is_visible_in_tool_result_event(
    store: SQLiteStateStore,
) -> None:
    specs = [ToolSpec(name="notify", idempotent=False)]
    tools = FakeTools(specs=specs)
    args = {"x": 1}
    key = idempotency_key("run-force", "s1", "notify", args)
    store.put_idempotent(
        key,
        "run-force",
        "s1",
        "failed",
        {
            "ok": False,
            "data": None,
            "error": {"message": "boom"},
            "error_code": "tool_failed",
            "attempts": 1,
            "forced": False,
        },
    )

    runtime = HarnessRuntime(
        store=store,
        llm=ScriptedLLM(
            [
                LLMResponse(
                    tool_calls=[
                        {
                            "id": "s1",
                            "name": "notify",
                            "arguments": args,
                            "force": True,
                        }
                    ]
                ),
                LLMResponse(content="done"),
            ]
        ),
        tools=tools,
        workspace=FakeWorkspace(),
        sandbox=object(),
        tool_specs=specs,
    )
    result = await runtime.start({"goal": "force"}, run_id="run-force")

    assert result.status == RunState.COMPLETED
    assert tools.executions == ["notify"]
    tool_result = next(
        event
        for event in store.load_events("run-force")
        if event["type"] == "TOOL_RESULT"
    )
    assert tool_result["payload"]["forced"] is True
    assert tool_result["payload"]["attempts"] == 2
    assert tool_result["payload"]["idempotent_reused"] is False
