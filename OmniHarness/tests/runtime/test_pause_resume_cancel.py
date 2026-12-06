"""Pause, resume and cancel semantics (spec §8.1.1, §8.2, §8.8).

The tests drive the public ``HarnessRuntime`` seam.  The only fakes live at the
LLM, tool and sandbox boundaries.  Completion is observed through persisted
events and bounded polling; there are no fixed-duration sleeps.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import datetime, timezone

import pytest

from runtime.engine import HarnessRuntime
from runtime.models import (
    HarnessError,
    LLMResponse,
    RunState,
    RuntimeConfig,
    ToolResult,
)
from runtime.state_store import SQLiteStateStore
from tests.runtime.support import FakeTools, ScriptedLLM


@pytest.fixture
def store(tmp_path):
    value = SQLiteStateStore(tmp_path / "state.db")
    yield value
    value.close()


def make_runtime(store, llm, tools, **kwargs) -> HarnessRuntime:
    return HarnessRuntime(
        store=store,
        llm=llm,
        tools=tools,
        workspace=kwargs.pop("workspace", object()),
        sandbox=kwargs.pop("sandbox", object()),
        **kwargs,
    )


def tool_call(call_id: str, name: str = "notify", **arguments) -> dict:
    return {"id": call_id, "name": name, "arguments": arguments}


def events_of(store: SQLiteStateStore, run_id: str, event_type: str) -> list[dict]:
    return [
        event
        for event in store.load_events(run_id)
        if event["type"] == event_type
    ]


async def wait_for(predicate, *, attempts: int = 1000) -> None:
    """Bounded polling helper (5ms * 1000 ≈ 5s); no fixed-duration waits."""
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition was not observed before the poll bound")


class FakeSandbox:
    """Sandbox boundary fake: records release calls, never deletes a workspace."""

    def __init__(self) -> None:
        self.killed: list[tuple[str, int | None]] = []
        self.stopped: list[str] = []
        self.removed: list[str] = []

    async def kill_process_group(
        self, sandbox_id: str, pgid: int | None = None
    ) -> None:
        self.killed.append((sandbox_id, pgid))

    async def stop(self, sandbox_id: str, *, remove_volume: bool = False) -> None:
        # The runtime must not use stop/delete for a cancel: that could remove
        # the workspace volume.
        self.stopped.append(sandbox_id)

    async def delete(self, sandbox_id: str) -> None:
        self.removed.append(sandbox_id)


class GatedTools(FakeTools):
    """Boundary tool fake that blocks inside ``execute`` until released."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.started = asyncio.Event()

    async def execute(self, name: str, args: dict, ctx) -> ToolResult:
        self.executions.append(name)
        self.started.set()
        await self.gate.wait()
        return ToolResult(ok=True, data={"name": name})


class ExecBlockingSandbox:
    """Sandbox double whose exec can only stop when the child task is cancelled.

    ``kill_process_group`` records the kill but does not unblock the exec, so
    the child completes only after ``task.cancel()`` was sent *and* the kill was
    recorded.
    """

    def __init__(self) -> None:
        self.events: list[str] = []
        self.kill_calls: list[tuple[str, int | None]] = []
        self.exec_started = asyncio.Event()
        self.never = asyncio.Event()

    async def exec_command(self, sandbox_id: str, command: str):
        self.exec_started.set()
        try:
            await self.never.wait()
        finally:
            self.events.append("child_done")

    async def kill_process_group(
        self, sandbox_id: str, pgid: int | None = None
    ) -> None:
        self.kill_calls.append((sandbox_id, pgid))
        self.events.append("kill")


class StubbornExecSandbox:
    """Sandbox double whose exec ignores cancellation and never exits on its own."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.kill_calls: list[tuple[str, int | None]] = []
        self.exec_started = asyncio.Event()
        self.release = asyncio.Event()

    async def exec_command(self, sandbox_id: str, command: str):
        self.exec_started.set()
        while True:
            try:
                await self.release.wait()
                return {"exit_code": 0}
            except asyncio.CancelledError:
                # Simulate a child that suppresses cancellation.
                continue

    async def kill_process_group(
        self, sandbox_id: str, pgid: int | None = None
    ) -> None:
        self.kill_calls.append((sandbox_id, pgid))
        self.events.append("kill")


class SandboxExecTools(FakeTools):
    """Tool fake that blocks inside the sandbox's ``exec_command``."""

    def __init__(self, sandbox) -> None:
        super().__init__()
        self.sandbox = sandbox

    async def execute(self, name: str, args: dict, ctx) -> ToolResult:
        self.executions.append(name)
        await self.sandbox.exec_command("sb-exec", "sleep 60")
        return ToolResult(ok=True, data={"name": name})


class _OneShotThreadGate:
    """Block one store call in its worker thread, deterministically."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self._used = False
        self._guard = threading.Lock()

    def block(self) -> bool:
        with self._guard:
            if self._used:
                return False
            self._used = True
        self.entered.set()
        if not self.release.wait(timeout=5):
            raise AssertionError("slow store gate was never released")
        return True


class SlowObservingSnapshotStore(SQLiteStateStore):
    """Store boundary double whose first OBSERVING snapshot blocks."""

    def __init__(self, path) -> None:
        super().__init__(path)
        self.gate = _OneShotThreadGate()

    def save_snapshot(self, run_id, seq, state, workspace_commit) -> None:
        if state.get("state") == RunState.OBSERVING.value:
            self.gate.block()
        super().save_snapshot(run_id, seq, state, workspace_commit)


class SlowToolResultStore(SQLiteStateStore):
    """Store boundary double whose first TOOL_RESULT append blocks."""

    def __init__(self, path) -> None:
        super().__init__(path)
        self.gate = _OneShotThreadGate()

    def append_event(self, run_id, event_type, payload) -> int:
        if event_type == "TOOL_RESULT":
            self.gate.block()
        return super().append_event(run_id, event_type, payload)



def seed_observing_run(
    store: SQLiteStateStore, run_id: str, sandbox_id: str = "sb-observing"
) -> None:
    """Create a settled run sitting in OBSERVING through the public store API."""
    config = RuntimeConfig().model_dump(mode="json")
    task = {"goal": "pause in observing", "sandbox_id": sandbox_id}
    store.append_event(
        run_id,
        "RUN_CREATED",
        {
            "task": task,
            "config": config,
            "status": "INIT",
            "trace_id": "trace-pause",
            "started_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
    )
    store.append_event(
        run_id, "LLM_REQUEST", {"step_id": f"{run_id}:plan-0"}
    )
    store.append_event(
        run_id,
        "LLM_RESPONSE",
        {
            "step_id": f"{run_id}:plan-0",
            "usage": {"total_tokens": 2},
            "content": None,
            "tool_calls": [tool_call("s1")],
            "model": "",
        },
    )
    store.append_event(
        run_id,
        "STATE_CHANGED",
        {"from": "PLANNING", "to": "EXECUTING_TOOL"},
    )
    store.append_event(
        run_id,
        "TOOL_REQUEST",
        {"step_id": "s1", "name": "notify", "arguments": {}},
    )
    store.append_event(
        run_id,
        "TOOL_RESULT",
        {
            "step_id": "s1",
            "name": "notify",
            "ok": True,
            "result": {"notified": True},
            "error_code": None,
        },
    )
    store.append_event(
        run_id,
        "STATE_CHANGED",
        {"from": "EXECUTING_TOOL", "to": "OBSERVING"},
    )


@pytest.mark.asyncio
async def test_resume_restores_previous_state(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-observing"
    seed_observing_run(store, run_id)

    runtime = make_runtime(store, ScriptedLLM([]), FakeTools())
    await runtime.pause(run_id)

    assert await runtime.status(run_id) == RunState.INTERRUPTED
    pauses = events_of(store, run_id, "PAUSE")
    assert len(pauses) == 1
    assert pauses[0]["payload"] == {
        "previous_state": RunState.OBSERVING.value,
        "reason": "paused",
    }
    # The PAUSE event must not fabricate an illegal OBSERVING->INTERRUPTED
    # STATE_CHANGED row.
    assert not any(
        event["payload"].get("to") == RunState.INTERRUPTED.value
        for event in events_of(store, run_id, "STATE_CHANGED")
    )

    # Re-pausing is idempotent: no second PAUSE event.
    events_before = store.load_events(run_id)
    await runtime.pause(run_id)
    assert store.load_events(run_id) == events_before
    assert len(events_of(store, run_id, "PAUSE")) == 1

    # A fresh runtime proves the pause was persisted, not held in memory.
    resumed_runtime = make_runtime(
        store,
        ScriptedLLM([LLMResponse(content="done", usage={"total_tokens": 1})]),
        FakeTools(),
    )
    result = await resumed_runtime.resume(run_id)

    assert result.status == RunState.COMPLETED
    assert result.final_output == "done"
    assert await resumed_runtime.status(run_id) == RunState.COMPLETED

    transitions = [
        event["payload"]
        for event in events_of(store, run_id, "STATE_CHANGED")
    ]
    assert {"from": "INTERRUPTED", "to": "OBSERVING"} in transitions

    resumes = events_of(store, run_id, "RESUME")
    assert len(resumes) == 1
    assert resumes[0]["payload"]["state"] == RunState.OBSERVING.value
    assert resumes[0]["payload"]["previous_state"] == RunState.OBSERVING.value


@pytest.mark.asyncio
async def test_pause_is_not_undone_by_queued_transition(tmp_path) -> None:
    """A transition already queued behind PAUSE must not leave INTERRUPTED."""
    store = SlowObservingSnapshotStore(tmp_path / "slow-snapshot.db")
    run_id = "run-pause-queued"
    try:
        runtime = make_runtime(
            store,
            ScriptedLLM([LLMResponse(tool_calls=[tool_call("c1")])]),
            FakeTools(),
        )
        task = asyncio.create_task(
            runtime.start({"goal": "queued pause"}, run_id=run_id)
        )

        # The loop holds the run lock while the OBSERVING snapshot blocks.
        await wait_for(store.gate.entered.is_set)
        pause_task = asyncio.create_task(runtime.pause(run_id))
        # Let pause set its control flag and queue itself on the run lock before
        # the loop continues to OBSERVING -> PLANNING.
        await asyncio.sleep(0)
        store.gate.release.set()

        await pause_task
        result = await task

        assert await runtime.status(run_id) == RunState.INTERRUPTED
        assert result.status == RunState.INTERRUPTED
        events = store.load_events(run_id)
        assert events[-1]["type"] == "PAUSE"
        assert not any(
            event["type"] == "STATE_CHANGED"
            and event["payload"].get("from") == RunState.INTERRUPTED.value
            for event in events
        ), "a queued transition moved the paused run out of INTERRUPTED"

        # The pause is durable: a fresh runtime resumes from OBSERVING.
        fresh = make_runtime(
            store,
            ScriptedLLM([LLMResponse(content="resumed")]),
            FakeTools(),
        )
        resumed = await fresh.resume(run_id)
        assert resumed.status == RunState.COMPLETED
        assert (
            events_of(store, run_id, "RESUME")[0]["payload"]["state"]
            == RunState.OBSERVING.value
        )
    finally:
        store.close()


@pytest.mark.asyncio
async def test_cancel_race_prefers_persisted_cancelled_outcome(tmp_path) -> None:
    """A late run_terminal guard must not rewrite cancelled into the result."""
    store = SlowToolResultStore(tmp_path / "slow-tool-result.db")
    run_id = "run-cancel-race"
    sandbox = FakeSandbox()
    try:
        runtime = make_runtime(
            store,
            ScriptedLLM([LLMResponse(tool_calls=[tool_call("c1")])]),
            FakeTools(),
            sandbox=sandbox,
        )
        task = asyncio.create_task(
            runtime.start(
                {"goal": "cancel race", "sandbox_id": "sb-race"},
                run_id=run_id,
            )
        )

        # The loop holds the run lock while TOOL_RESULT is being appended.
        await wait_for(store.gate.entered.is_set)
        cancel_task = asyncio.create_task(runtime.cancel(run_id))
        await asyncio.sleep(0)  # let cancel queue on the run lock
        store.gate.release.set()

        await cancel_task
        result = await task

        assert result.status == RunState.FAILED
        assert result.error_code == "cancelled"
        assert sandbox.killed == [("sb-race", None)]

        finished = events_of(store, run_id, "RUN_FINISHED")
        assert len(finished) == 1
        assert finished[0]["payload"]["status"] == RunState.FAILED.value
        assert finished[0]["payload"]["error_code"] == "cancelled"
        assert store.load_events(run_id)[-1]["type"] == "RUN_FINISHED"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_pause_during_running_tool_stops_after_current_await(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-pause-tool"
    tools = GatedTools()
    llm = ScriptedLLM(
        [
            LLMResponse(
                tool_calls=[
                    tool_call("c1", "notify"),
                    tool_call("c2", "write"),
                ]
            )
        ]
    )
    runtime = make_runtime(store, llm, tools, sandbox=FakeSandbox())

    task = asyncio.create_task(
        runtime.start(
            {"goal": "pause while tooling", "sandbox_id": "sb-pause"},
            run_id=run_id,
        )
    )
    await wait_for(tools.started.is_set)

    await runtime.pause(run_id)

    assert await runtime.status(run_id) == RunState.INTERRUPTED
    pauses = events_of(store, run_id, "PAUSE")
    assert len(pauses) == 1
    assert pauses[0]["payload"]["previous_state"] == (
        RunState.EXECUTING_TOOL.value
    )

    # Releasing the in-flight tool lets the loop reach its next await boundary.
    tools.gate.set()
    result = await task

    assert result.status == RunState.INTERRUPTED
    # The second call in the same LLM response must never start.
    assert tools.executions == ["notify"]
    assert events_of(store, run_id, "TOOL_RESULT") == []
    assert events_of(store, run_id, "RUN_FINISHED") == []
    # Nothing may be appended after the pause the loop observed.
    assert store.load_events(run_id)[-1]["type"] == "PAUSE"


@pytest.mark.asyncio
async def test_cancel_marks_failed_and_releases_sandbox(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-cancel-tool"
    sandbox = FakeSandbox()
    tools = GatedTools()
    llm = ScriptedLLM(
        [
            LLMResponse(
                tool_calls=[
                    tool_call("c1", "notify"),
                    tool_call("c2", "write"),
                ]
            )
        ]
    )
    runtime = make_runtime(store, llm, tools, sandbox=sandbox)

    task = asyncio.create_task(
        runtime.start(
            {"goal": "cancel while tooling", "sandbox_id": "sb-cancel"},
            run_id=run_id,
        )
    )
    await wait_for(tools.started.is_set)

    await runtime.cancel(run_id)

    assert await runtime.status(run_id) == RunState.FAILED
    assert sandbox.killed == [("sb-cancel", None)]
    # Cancel releases the process group only; it must not delete the
    # workspace or stop/remove the sandbox volume.
    assert sandbox.stopped == []
    assert sandbox.removed == []

    cancels = events_of(store, run_id, "CANCEL")
    assert len(cancels) == 1
    assert cancels[0]["payload"]["reason"] == "cancelled"
    finished = events_of(store, run_id, "RUN_FINISHED")
    assert len(finished) == 1
    assert finished[0]["payload"]["status"] == RunState.FAILED.value
    assert finished[0]["payload"]["error_code"] == "cancelled"

    # The loop must stop without a second tool call or a TOOL_RESULT.
    tools.gate.set()
    result = await task
    assert result.status == RunState.FAILED
    assert result.error_code == "cancelled"
    assert tools.executions == ["notify"]
    assert events_of(store, run_id, "TOOL_RESULT") == []

    # Terminal cancel is idempotent: no duplicate RUN_FINISHED, no second kill.
    events_before = store.load_events(run_id)
    await runtime.cancel(run_id)
    assert store.load_events(run_id) == events_before
    assert len(events_of(store, run_id, "RUN_FINISHED")) == 1
    assert sandbox.killed == [("sb-cancel", None)]
    assert store.load_events(run_id)[-1]["type"] == "RUN_FINISHED"


@pytest.mark.asyncio
async def test_cancel_awaits_active_child_before_terminal(
    store: SQLiteStateStore,
) -> None:
    """Cancel kills the process group before it awaits the in-flight child."""
    run_id = "run-cancel-child"
    sandbox = ExecBlockingSandbox()
    tools = SandboxExecTools(sandbox)
    runtime = make_runtime(
        store,
        ScriptedLLM([LLMResponse(tool_calls=[tool_call("c1")])]),
        tools,
        sandbox=sandbox,
    )

    task = asyncio.create_task(
        runtime.start(
            {"goal": "blocked in exec", "sandbox_id": "sb-exec"},
            run_id=run_id,
        )
    )
    await wait_for(sandbox.exec_started.is_set)

    started = time.monotonic()
    await asyncio.wait_for(runtime.cancel(run_id), timeout=1.0)
    elapsed = time.monotonic() - started

    # The kill must be recorded before the child finishes, and cancel must not
    # return while the child is still running.
    assert elapsed < 1.0
    assert sandbox.events[:2] == ["kill", "child_done"], sandbox.events
    assert sandbox.kill_calls == [("sb-exec", None)]
    assert await runtime.status(run_id) == RunState.FAILED

    result = await asyncio.wait_for(task, timeout=2.0)
    assert result.status == RunState.FAILED
    assert result.error_code == "cancelled"
    assert events_of(store, run_id, "RUN_FINISHED")[-1]["payload"][
        "error_code"
    ] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_releases_run_lock_when_child_times_out(
    store: SQLiteStateStore, caplog
) -> None:
    """A child that suppresses cancellation cannot keep the run lock hostage."""
    run_id = "run-cancel-stubborn"
    sandbox = StubbornExecSandbox()
    runtime = make_runtime(
        store,
        ScriptedLLM([LLMResponse(tool_calls=[tool_call("c1")])]),
        SandboxExecTools(sandbox),
        sandbox=sandbox,
    )

    task = asyncio.create_task(
        runtime.start(
            {"goal": "stubborn child", "sandbox_id": "sb-stubborn"},
            run_id=run_id,
        )
    )
    await wait_for(sandbox.exec_started.is_set)

    with caplog.at_level(logging.WARNING, logger="runtime.engine"):
        started = time.monotonic()
        await asyncio.wait_for(runtime.cancel(run_id), timeout=3.0)
        elapsed = time.monotonic() - started

    # The bounded await returns (it did not hang on the stubborn child) and the
    # timeout is surfaced as a warning, not as a silent success.
    assert elapsed < 3.0
    assert any(
        "did not stop" in record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    )
    assert await runtime.status(run_id) == RunState.FAILED

    # The run lock is free: a subsequent operation can acquire it.
    lock = runtime._lock_for(run_id)
    assert await asyncio.wait_for(lock.acquire(), timeout=1.0)
    lock.release()

    # Let the stubborn child return late so the loop can unwind cleanly.
    sandbox.release.set()
    result = await asyncio.wait_for(task, timeout=3.0)
    assert result.status == RunState.FAILED


@pytest.mark.asyncio
async def test_cancel_survives_child_exception(
    store: SQLiteStateStore, caplog
) -> None:
    """A child that already failed must not abort the CANCEL/FAILED trail."""
    run_id = "run-cancel-child-error"
    tools = GatedTools()
    runtime = make_runtime(
        store,
        ScriptedLLM([LLMResponse(tool_calls=[tool_call("c1")])]),
        tools,
        sandbox=FakeSandbox(),
    )
    task = asyncio.create_task(
        runtime.start(
            {"goal": "child error", "sandbox_id": "sb-err"}, run_id=run_id
        )
    )
    await wait_for(tools.started.is_set)

    async def explode() -> None:
        raise RuntimeError("child exploded during cancel")

    failed_child = asyncio.create_task(explode())
    await wait_for(failed_child.done)
    # Simulate a child that completed with an exception at the same moment the
    # cancel path observes it.
    runtime._current_tasks[run_id]["task"] = failed_child

    with caplog.at_level(logging.WARNING, logger="runtime.engine"):
        await asyncio.wait_for(runtime.cancel(run_id), timeout=3.0)

    assert await runtime.status(run_id) == RunState.FAILED
    finished = events_of(store, run_id, "RUN_FINISHED")
    assert len(finished) == 1
    assert finished[0]["payload"]["status"] == RunState.FAILED.value
    assert finished[0]["payload"]["error_code"] == "cancelled"
    assert any(
        "failed while being cancelled" in record.getMessage()
        for record in caplog.records
    )

    # Let the real (gated) child return so the loop can unwind.
    tools.gate.set()
    result = await asyncio.wait_for(task, timeout=3.0)
    assert result.status == RunState.FAILED
    assert result.error_code == "cancelled"


@pytest.mark.asyncio
async def test_cancel_while_resume_is_running(store: SQLiteStateStore) -> None:
    run_id = "run-resume-cancel"
    seed_observing_run(store, run_id)
    paused = make_runtime(store, ScriptedLLM([]), FakeTools())
    await paused.pause(run_id)

    sandbox = FakeSandbox()
    tools = GatedTools()
    resumed = make_runtime(
        store,
        ScriptedLLM(
            [
                LLMResponse(
                    tool_calls=[
                        tool_call("c1", "notify"),
                        tool_call("c2", "write"),
                    ]
                )
            ]
        ),
        tools,
        sandbox=sandbox,
    )
    task = asyncio.create_task(resumed.resume(run_id))
    await wait_for(tools.started.is_set)

    await resumed.cancel(run_id)

    assert await resumed.status(run_id) == RunState.FAILED
    assert sandbox.killed == [("sb-observing", None)]

    tools.gate.set()
    result = await task
    assert result.status == RunState.FAILED
    assert result.error_code == "cancelled"
    assert tools.executions == ["notify"]
    assert len(events_of(store, run_id, "RUN_FINISHED")) == 1


@pytest.mark.asyncio
async def test_cancel_unknown_run_is_typed_error(
    store: SQLiteStateStore,
) -> None:
    sandbox = FakeSandbox()
    runtime = make_runtime(store, ScriptedLLM([]), FakeTools(), sandbox=sandbox)

    with pytest.raises(HarnessError) as exc_info:
        await runtime.cancel("run-never-started")

    assert exc_info.value.code == "run_not_found"
    assert sandbox.killed == []
    assert store.load_events("run-never-started") == []

    with pytest.raises(HarnessError) as pause_exc:
        await runtime.pause("run-never-started")
    assert pause_exc.value.code == "run_not_found"


@pytest.mark.asyncio
async def test_cancel_completed_run_is_noop(store: SQLiteStateStore) -> None:
    sandbox = FakeSandbox()
    runtime = make_runtime(
        store,
        ScriptedLLM([LLMResponse(content="finished")]),
        FakeTools(),
        sandbox=sandbox,
    )
    completed = await runtime.start({"goal": "already done"})
    events_before = store.load_events(completed.run_id)

    await runtime.cancel(completed.run_id)

    assert await runtime.status(completed.run_id) == RunState.COMPLETED
    assert store.load_events(completed.run_id) == events_before
    assert len(events_of(store, completed.run_id, "RUN_FINISHED")) == 1
    assert sandbox.killed == []


@pytest.mark.asyncio
async def test_pause_terminal_run_is_rejected(store: SQLiteStateStore) -> None:
    runtime = make_runtime(
        store, ScriptedLLM([LLMResponse(content="finished")]), FakeTools()
    )
    completed = await runtime.start({"goal": "already done"})
    events_before = store.load_events(completed.run_id)

    with pytest.raises(HarnessError) as exc_info:
        await runtime.pause(completed.run_id)

    assert exc_info.value.code == "run_terminal"
    assert store.load_events(completed.run_id) == events_before
