"""Duplex barge-in semantics (spec §8.4, §8.8 S7).

Tests drive only the public ``HarnessRuntime`` / ``DuplexInterruptController``
seams.  Boundary fakes live at the LLM, tool, workspace and sandbox seams.
Synchronization uses events and bounded polling; no test sleeps to infer that
work happened.
"""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import suppress
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from runtime.barge_in import (
    DuplexInterruptController,
    InterruptMode,
    InterruptRequest,
)
from runtime.engine import HarnessRuntime
from runtime.governance import BudgetConfig, BudgetGuard
from runtime.models import (
    HarnessError,
    LLMResponse,
    RunState,
    RuntimeConfig,
    ToolResult,
    ToolSpec,
)
from runtime.state_store import SQLiteStateStore
from tests.runtime.support import FakeTracer, FakeTools, ScriptedLLM
from workspace.snapshot import WorkspaceSnapshotter


@pytest.fixture
def store(tmp_path):
    value = SQLiteStateStore(tmp_path / "state.db")
    yield value
    value.close()


def events_of(store: SQLiteStateStore, run_id: str, event_type: str) -> list[dict]:
    return [e for e in store.load_events(run_id) if e["type"] == event_type]


async def wait_for(predicate, *, attempts: int = 2000) -> None:
    """Bounded polling (5ms * 2000 ≈ 10s); never a fixed inference sleep."""
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition was not observed before the poll bound")


def tool_response(call_id: str, name: str = "write", **arguments) -> LLMResponse:
    return LLMResponse(
        tool_calls=[{"id": call_id, "name": name, "arguments": arguments}]
    )


class FakeWorkspace:
    """Workspace boundary fake with deterministic checkpoints/branches."""

    def __init__(self) -> None:
        self.head = "base-commit"
        self.checkpoints: list[str] = []
        self.branch_created: str | None = None
        self.branch_commit: str | None = None
        self.branches: list[tuple[str, str]] = []
        self.rolled_back_to: str | None = None
        self.rollback_head: str | None = None
        self.rollback_calls: list[str] = []
        self.fail_branch = False

    def current_head(self) -> str:
        return self.head

    def create_checkpoint(self, step_id: str, metadata: dict | None = None):
        self.head = f"checkpoint-{step_id}"
        self.checkpoints.append(step_id)
        return SimpleNamespace(commit_hash=self.head, step_id=step_id)

    def has_checkpoint(self, step_id: str) -> bool:
        return step_id in self.checkpoints

    def create_branch(self, name: str, commit: str) -> str:
        if self.fail_branch:
            raise RuntimeError("branch backend unavailable")
        self.branch_created = name
        self.branch_commit = commit
        self.branches.append((name, commit))
        return commit

    def rollback_to_step(self, step_id: str) -> None:
        self.rolled_back_to = step_id
        self.rollback_calls.append(step_id)
        self.head = f"checkpoint-{step_id}"
        self.rollback_head = self.head


class SingleRollbackWorkspace(FakeWorkspace):
    """Workspace fake that fails if a step is rolled back twice."""

    def rollback_to_step(self, step_id: str) -> None:
        if self.rolled_back_to is not None:
            raise AssertionError("duplicate rollback_to_step")
        super().rollback_to_step(step_id)


class FakeSandbox:
    """Sandbox boundary fake recording process-group kills."""

    def __init__(self) -> None:
        self.killed: list[tuple[str, int | None]] = []

    async def kill_process_group(
        self, sandbox_id: str, pgid: int | None = None
    ) -> None:
        self.killed.append((sandbox_id, pgid))


class GatedLLM(ScriptedLLM):
    """ScriptedLLM that records messages and can block one call."""

    def __init__(
        self, responses: list[LLMResponse], *, gate_on_call: int
    ) -> None:
        super().__init__(responses)
        self.gate_on_call = gate_on_call
        self.calls = 0
        self.seen_messages: list[list[dict]] = []
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()

    async def complete(
        self, messages, tools, *, run_id: str, step_id: str
    ) -> LLMResponse:
        self.calls += 1
        self.seen_messages.append(deepcopy(messages))
        if self.calls == self.gate_on_call:
            self.entered.set()
            await self.gate.wait()
        return await super().complete(
            messages, tools, run_id=run_id, step_id=step_id
        )


class MultiGateLLM(ScriptedLLM):
    """ScriptedLLM that records messages and gates multiple call numbers."""

    def __init__(
        self, responses: list[LLMResponse], *, gate_calls: set[int]
    ) -> None:
        super().__init__(responses)
        self.gate_calls = set(gate_calls)
        self.calls = 0
        self.seen_messages: list[list[dict]] = []
        self.entered: dict[int, asyncio.Event] = {
            number: asyncio.Event() for number in self.gate_calls
        }
        self.gates: dict[int, asyncio.Event] = {
            number: asyncio.Event() for number in self.gate_calls
        }

    async def complete(
        self, messages, tools, *, run_id: str, step_id: str
    ) -> LLMResponse:
        self.calls += 1
        self.seen_messages.append(deepcopy(messages))
        if self.calls in self.gate_calls:
            self.entered[self.calls].set()
            await self.gates[self.calls].wait()
        return await super().complete(
            messages, tools, run_id=run_id, step_id=step_id
        )


class BlockingCheckpointWorkspace(FakeWorkspace):
    """Workspace fake that blocks inside create_checkpoint once."""

    def __init__(self) -> None:
        super().__init__()
        self.checkpoint_started = asyncio.Event()
        self.checkpoint_gate = asyncio.Event()
        self._blocked_once = False

    async def create_checkpoint(self, step_id: str, metadata: dict | None = None):
        if not self._blocked_once:
            self._blocked_once = True
            self.checkpoint_started.set()
            await self.checkpoint_gate.wait()
        return super().create_checkpoint(step_id, metadata)


class BlockingTools(FakeTools):
    """Tool boundary fake that blocks once on the Nth execution."""

    def __init__(self, *, block_at: int) -> None:
        super().__init__()
        self.block_at = block_at
        self.calls = 0
        self.cancelled = 0
        self.blocked = asyncio.Event()
        self.gate = asyncio.Event()

    async def execute(self, name: str, args: dict, ctx):
        self.calls += 1
        if self.calls == self.block_at:
            self.blocked.set()
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        return await super().execute(name, args, ctx)


class StubbornTools(FakeTools):
    """Tool fake that swallows cancellation and returns a late result."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.calls = 0

    async def execute(self, name: str, args: dict, ctx):
        self.calls += 1
        if self.calls == 1:
            self.started.set()
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                return ToolResult(ok=True, data={"late": "discard-me"})
        return await super().execute(name, args, ctx)


class RecordingReleaseGuard(BudgetGuard):
    """Real guard that also records which reservation ids were released."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.released_ids: list[str] = []

    def release_llm(self, run_id: str, reservation_id: str | None = None) -> int:
        released = super().release_llm(run_id, reservation_id)
        if reservation_id is not None:
            self.released_ids.append(reservation_id)
        return released


class BlockingBudgetGuard(BudgetGuard):
    """Real guard whose first ``check_llm`` blocks in its worker thread."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = 0
        self._call_lock = threading.Lock()

    def check_llm(
        self,
        run_id: str,
        estimated_tokens: int = 0,
        reservation_id: str | None = None,
    ) -> str:
        with self._call_lock:
            self.calls += 1
            block = self.calls == 1
        if block:
            self.entered.set()
            if not self.release.wait(timeout=5):
                raise AssertionError("budget gate was never released")
        return super().check_llm(run_id, estimated_tokens, reservation_id)


SIDE_EFFECT_SPECS = [
    ToolSpec(name="write", side_effect=True, idempotent=True)
]


def make_runtime(
    store, llm, tools, workspace, sandbox, **kwargs
) -> HarnessRuntime:
    kwargs.setdefault("tool_specs", SIDE_EFFECT_SPECS)
    return HarnessRuntime(
        store=store,
        llm=llm,
        tools=tools,
        workspace=workspace,
        sandbox=sandbox,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_barge_in_rewind(store: SQLiteStateStore) -> None:
    """Third tool blocked -> cancel, rollback to step-2, branch, replan."""
    workspace = FakeWorkspace()
    sandbox = FakeSandbox()
    tools = BlockingTools(block_at=3)
    llm = ScriptedLLM(
        [tool_response(f"step-{i}", i=i) for i in range(1, 6)]
        + [LLMResponse(content="done")]
    )
    runtime = make_runtime(store, llm, tools, workspace, sandbox)
    controller = DuplexInterruptController(runtime)
    run_id = "run-barge"

    task = asyncio.create_task(
        runtime.start({"goal": "five", "sandbox_id": "sb-1"}, run_id=run_id)
    )
    await wait_for(tools.blocked.is_set)

    await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="重来",
            mode=InterruptMode.REWIND_AND_BRANCH,
            target_step_id="step-2",
        ),
    )
    result = await task

    assert result.status == RunState.COMPLETED
    assert result.finished_at is not None
    assert tools.cancelled == 1
    assert workspace.rolled_back_to == "step-2"
    assert workspace.rollback_head == "checkpoint-step-2"
    assert workspace.branch_created is not None
    assert workspace.branch_created.startswith(f"rewind/{run_id}/")
    assert workspace.branch_commit == "checkpoint-step-2"
    assert sandbox.killed == [("sb-1", None)]

    requested = events_of(store, run_id, "INTERRUPT_REQUESTED")
    applied = events_of(store, run_id, "INTERRUPT_APPLIED")
    assert len(requested) == 1
    assert len(applied) == 1
    assert applied[0]["payload"]["mode"] == InterruptMode.REWIND_AND_BRANCH.value
    assert applied[0]["payload"]["stale_tool_results"] == 1
    assert applied[0]["payload"]["ignored_target_step_id"] is False
    assert not events_of(store, run_id, "INTERRUPT_REJECTED")
    # The cancelled third tool never produced a settled (non-stale) result.
    assert not any(
        event["payload"].get("step_id") == "step-3"
        and not event["payload"].get("stale")
        for event in events_of(store, run_id, "TOOL_RESULT")
    )


@pytest.mark.asyncio
async def test_barge_in_append_keeps_completed_steps(
    store: SQLiteStateStore,
) -> None:
    """APPEND keeps step-1 and injects the instruction into the next LLM call."""
    workspace = FakeWorkspace()
    sandbox = FakeSandbox()
    tools = FakeTools()
    llm = GatedLLM(
        [tool_response("step-1"), LLMResponse(content="done")],
        gate_on_call=2,
    )
    runtime = make_runtime(store, llm, tools, workspace, sandbox)
    controller = DuplexInterruptController(runtime)
    run_id = "run-append"

    task = asyncio.create_task(
        runtime.start({"goal": "two", "sandbox_id": "sb-2"}, run_id=run_id)
    )
    await wait_for(llm.entered.is_set)

    await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="please add logging",
            mode=InterruptMode.APPEND_CONSTRAINT,
            target_step_id="step-1",
        ),
    )
    result = await task

    assert result.status == RunState.COMPLETED
    assert result.final_output == "done"
    assert workspace.branch_created is None
    assert workspace.rolled_back_to is None

    step1_results = [
        e
        for e in events_of(store, run_id, "TOOL_RESULT")
        if e["payload"].get("step_id") == "step-1"
    ]
    assert len(step1_results) == 1
    assert step1_results[0]["payload"]["ok"] is True
    assert step1_results[0]["payload"]["result"] is not None

    assert any(
        "please add logging" in json.dumps(messages, ensure_ascii=False)
        for messages in llm.seen_messages[2:]
    )
    applied = events_of(store, run_id, "INTERRUPT_APPLIED")[0]["payload"]
    assert applied["mode"] == InterruptMode.APPEND_CONSTRAINT.value
    assert applied["ignored_target_step_id"] is True


@pytest.mark.asyncio
async def test_stale_tool_result_is_discarded(store: SQLiteStateStore) -> None:
    """A tool that returns after cancellation is recorded stale, not in state."""
    workspace = FakeWorkspace()
    sandbox = FakeSandbox()
    tools = StubbornTools()
    llm = ScriptedLLM([tool_response("step-1"), LLMResponse(content="done")])
    runtime = make_runtime(store, llm, tools, workspace, sandbox)
    controller = DuplexInterruptController(runtime)
    run_id = "run-stale"

    task = asyncio.create_task(
        runtime.start({"goal": "stale", "sandbox_id": "sb-3"}, run_id=run_id)
    )
    await wait_for(tools.started.is_set)

    await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="stop and continue", mode=InterruptMode.APPEND_CONSTRAINT
        ),
    )
    result = await task

    assert result.status == RunState.COMPLETED
    assert result.tool_calls == 0

    stale = [
        e
        for e in events_of(store, run_id, "TOOL_RESULT")
        if e["payload"].get("stale")
    ]
    assert len(stale) == 1
    assert stale[0]["payload"]["step_id"] == "step-1"
    assert stale[0]["payload"]["ok"] is False
    assert stale[0]["payload"]["error_code"] == "interrupted"
    assert stale[0]["payload"]["discarded"] is True
    assert stale[0]["payload"]["late_result"] == {"late": "discard-me"}

    applied = events_of(store, run_id, "INTERRUPT_APPLIED")[0]["payload"]
    assert applied["stale_tool_results"] >= 1

    snapshot = store.load_latest_snapshot(run_id)
    assert snapshot is not None
    assert "discard-me" not in json.dumps(
        snapshot.get("messages"), ensure_ascii=False
    )


@pytest.mark.asyncio
async def test_rewind_rejects_missing_checkpoint(store: SQLiteStateStore) -> None:
    """A missing checkpoint is rejected; no branch and no rollback is fabricated."""
    workspace = FakeWorkspace()
    sandbox = FakeSandbox()
    tools = FakeTools()
    llm = GatedLLM([LLMResponse(content="done")], gate_on_call=1)
    runtime = make_runtime(store, llm, tools, workspace, sandbox)
    controller = DuplexInterruptController(runtime)
    run_id = "run-reject"

    task = asyncio.create_task(
        runtime.start({"goal": "reject", "sandbox_id": "sb-4"}, run_id=run_id)
    )
    await wait_for(llm.entered.is_set)

    await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="从第 9 步重来",
            mode=InterruptMode.REWIND_AND_BRANCH,
            target_step_id="step-404",
        ),
    )
    result = await task

    # A rejected rewind is not silently turned into APPEND: the run is parked
    # for a human and the approximately-queued LLM response is never consumed.
    assert result.status == RunState.WAITING_APPROVAL
    assert await runtime.status(run_id) == RunState.WAITING_APPROVAL
    rejected = events_of(store, run_id, "INTERRUPT_REJECTED")
    assert len(rejected) == 1
    assert rejected[0]["payload"]["reason"] == "checkpoint_not_found"
    assert rejected[0]["payload"]["target_step_id"] == "step-404"
    assert workspace.branch_created is None
    assert workspace.rolled_back_to is None
    assert len(events_of(store, run_id, "LLM_REQUEST")) == 1
    assert events_of(store, run_id, "LLM_RESPONSE") == []
    assert not events_of(store, run_id, "INSTRUCTION_APPENDED")
    snapshot = store.load_latest_snapshot(run_id)
    assert snapshot is not None
    assert not any(
        message.get("role") == "user"
        and "从第 9 步重来" in str(message.get("content"))
        for message in snapshot["messages"]
    )

    applied = events_of(store, run_id, "INTERRUPT_APPLIED")[0]["payload"]
    assert applied["rejected"] is True
    assert applied["waiting_approval"] is True
    assert applied["rejection_reason"] == "checkpoint_not_found"
    assert "fallback" not in applied


@pytest.mark.asyncio
async def test_low_confidence_voice_interrupt_waits_for_approval(
    store: SQLiteStateStore,
) -> None:
    """Low-confidence voice barge-in still interrupts but parks for approval."""
    workspace = FakeWorkspace()
    sandbox = FakeSandbox()
    tools = FakeTools()
    llm = GatedLLM([LLMResponse(content="done")], gate_on_call=1)
    runtime = make_runtime(store, llm, tools, workspace, sandbox)
    controller = DuplexInterruptController(runtime)
    run_id = "run-voice"

    task = asyncio.create_task(
        runtime.start({"goal": "voice", "sandbox_id": "sb-5"}, run_id=run_id)
    )
    await wait_for(llm.entered.is_set)

    await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="maybe rewrite it",
            source="voice_barge_in",
            transcript_confidence=0.4,
            mode=InterruptMode.APPEND_CONSTRAINT,
        ),
    )
    result = await task

    assert result.status == RunState.WAITING_APPROVAL
    assert result.finished_at is None
    assert await runtime.status(run_id) == RunState.WAITING_APPROVAL
    assert sandbox.killed == [("sb-5", None)]

    applied = events_of(store, run_id, "INTERRUPT_APPLIED")
    assert len(applied) == 1
    payload = applied[0]["payload"]
    assert payload["low_confidence"] is True
    assert payload["waiting_approval"] is True
    assert payload["transcript_confidence"] == 0.4
    assert payload["mode"] == InterruptMode.APPEND_CONSTRAINT.value
    assert not events_of(store, run_id, "INTERRUPT_REJECTED")


@pytest.mark.asyncio
async def test_keyword_routing(store: SQLiteStateStore) -> None:
    """Keyword classifier: 回滚 -> REWIND, ordinary text -> APPEND."""

    async def run_interrupt(instruction: str, run_id: str):
        workspace = FakeWorkspace()
        sandbox = FakeSandbox()
        tools = FakeTools()
        llm = GatedLLM(
            [tool_response("step-1"), LLMResponse(content="done")],
            gate_on_call=2,
        )
        runtime = make_runtime(store, llm, tools, workspace, sandbox)
        controller = DuplexInterruptController(runtime)
        task = asyncio.create_task(
            runtime.start(
                {"goal": "keywords", "sandbox_id": f"sb-{run_id}"},
                run_id=run_id,
            )
        )
        await wait_for(llm.entered.is_set)
        await controller.interrupt(run_id, InterruptRequest(instruction=instruction))
        result = await task
        applied = events_of(store, run_id, "INTERRUPT_APPLIED")[0]["payload"]
        return result, workspace, applied

    rewind_result, rewind_ws, rewind_applied = await run_interrupt(
        "回滚到上一步", "run-keyword-rewind"
    )
    assert rewind_result.status == RunState.COMPLETED
    assert rewind_applied["mode"] == InterruptMode.REWIND_AND_BRANCH.value
    assert rewind_applied["mode_source"] == "classifier"
    assert "回滚" in rewind_applied["classifier_rule"]
    assert rewind_ws.branch_created is not None
    assert rewind_ws.rolled_back_to == "step-1"

    append_result, append_ws, append_applied = await run_interrupt(
        "please keep going", "run-keyword-append"
    )
    assert append_result.status == RunState.COMPLETED
    assert append_applied["mode"] == InterruptMode.APPEND_CONSTRAINT.value
    assert append_applied["mode_source"] == "classifier"
    assert append_applied["classifier_rule"] == "default_append"
    assert append_ws.branch_created is None
    assert append_ws.rolled_back_to is None


@pytest.mark.asyncio
async def test_interrupt_while_planning_skips_tool_rollback(
    store: SQLiteStateStore,
) -> None:
    """Interrupting an LLM call kills the sandbox but never rolls a tool back."""
    workspace = FakeWorkspace()
    sandbox = FakeSandbox()
    tools = FakeTools()
    llm = GatedLLM([LLMResponse(content="done")], gate_on_call=1)
    runtime = make_runtime(store, llm, tools, workspace, sandbox)
    controller = DuplexInterruptController(runtime)
    run_id = "run-planning"

    task = asyncio.create_task(
        runtime.start({"goal": "planning", "sandbox_id": "sb-6"}, run_id=run_id)
    )
    await wait_for(llm.entered.is_set)

    await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="new constraint", mode=InterruptMode.APPEND_CONSTRAINT
        ),
    )
    result = await task

    assert result.status == RunState.COMPLETED
    assert workspace.rolled_back_to is None
    assert workspace.branch_created is None
    assert sandbox.killed == [("sb-6", None)]
    applied = events_of(store, run_id, "INTERRUPT_APPLIED")[0]["payload"]
    assert applied["interrupted_kind"] == "llm"
    assert applied["stale_tool_results"] == 0


def assert_balanced_tool_history(messages: list[dict]) -> None:
    """Every assistant tool_call occurrence has exactly one matching reply.

    Duplicate ids are legal after a D5 retry: the same step may be reissued
    once and needs one reply per assistant occurrence.
    """
    call_ids: list[str] = []
    for message in messages:
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or []:
                call_ids.append(call["id"])
    tool_ids = [
        message.get("tool_call_id")
        for message in messages
        if message.get("role") == "tool"
    ]
    assert sorted(call_ids) == sorted(tool_id for tool_id in tool_ids if tool_id)
    assert len(call_ids) == len(tool_ids)


@pytest.mark.asyncio
async def test_five_llm_interrupts_do_not_leak_reservations(
    store: SQLiteStateStore,
) -> None:
    """Every LLM interrupt releases its own reservation id exactly once."""
    guard = RecordingReleaseGuard(
        BudgetConfig(reserve_tokens_per_llm=100), clock=lambda: 0.0
    )
    workspace = FakeWorkspace()
    sandbox = FakeSandbox()
    tools = FakeTools()
    # Calls 1-5 are interrupted while gated; call 6 finishes the run.
    llm = MultiGateLLM(
        [LLMResponse(content="done", usage={"total_tokens": 7})],
        gate_calls={1, 2, 3, 4, 5},
    )
    runtime = make_runtime(
        store, llm, tools, workspace, sandbox, budget=guard
    )
    controller = DuplexInterruptController(runtime)
    run_id = "run-five-interrupts"

    task = asyncio.create_task(
        runtime.start(
            {"goal": "five interrupts", "sandbox_id": "sb-five"},
            run_id=run_id,
        )
    )
    for number in range(1, 6):
        await wait_for(llm.entered[number].is_set)
        await controller.interrupt(
            run_id,
            InterruptRequest(
                instruction=f"interrupt-{number}",
                mode=InterruptMode.APPEND_CONSTRAINT,
            ),
        )
    result = await asyncio.wait_for(task, timeout=10)

    assert result.status == RunState.COMPLETED
    snapshot = guard.snapshot(run_id)
    assert snapshot["reserved"] == 0
    assert guard._runs[run_id].reservations == {}
    # One release per interrupt; the final response consumed its own id.
    assert len(guard.released_ids) == 5
    assert guard.release_llm(run_id) == 0

    # A delayed response carrying an already-released id must not consume or
    # release anything else.
    late_run_id = "run-late-reservation"
    leaked_id = guard.check_llm(late_run_id, 10)
    assert guard.release_llm(late_run_id, leaked_id) == 100
    consumed_before = guard.snapshot(late_run_id)["consumed"]
    late_run = {
        "total_tokens": 0,
        "llm_reservation_id": leaked_id,
        "llm_reserved": False,
        "messages": [],
        "interrupt": None,
    }
    runtime._runs[late_run_id] = late_run
    await runtime._record_llm_response(
        late_run_id,
        late_run,
        "late-plan-0",
        LLMResponse(content=None, usage={"total_tokens": 999}),
    )

    late_snapshot = guard.snapshot(late_run_id)
    assert late_snapshot["reserved"] == 0
    assert late_snapshot["consumed"] == consumed_before
    assert guard._runs[late_run_id].reservations == {}


@pytest.mark.asyncio
async def test_interrupt_during_llm_reservation_does_not_leak(
    store: SQLiteStateStore,
) -> None:
    """A barge-in landing inside ``check_llm`` must refund that reservation."""
    guard = BlockingBudgetGuard(
        BudgetConfig(reserve_tokens_per_llm=100), clock=lambda: 0.0
    )
    workspace = FakeWorkspace()
    sandbox = FakeSandbox()
    llm = GatedLLM([LLMResponse(content="done")], gate_on_call=99)
    runtime = make_runtime(
        store, llm, FakeTools(), workspace, sandbox, budget=guard
    )
    controller = DuplexInterruptController(runtime)
    run_id = "run-reserve-interrupt"

    task = asyncio.create_task(
        runtime.start(
            {"goal": "interrupt during reserve", "sandbox_id": "sb-ri"},
            run_id=run_id,
        )
    )
    await wait_for(guard.entered.is_set)
    # ``check_llm`` is blocked in a worker thread and no child task exists
    # yet, so the interrupt has nothing to cancel.
    assert run_id not in runtime._current_tasks

    interrupt_task = asyncio.create_task(
        controller.interrupt(
            run_id,
            InterruptRequest(
                instruction="new constraint",
                mode=InterruptMode.APPEND_CONSTRAINT,
            ),
        )
    )
    await wait_for(lambda: bool(events_of(store, run_id, "INTERRUPT_REQUESTED")))
    guard.release.set()
    await interrupt_task

    result = await asyncio.wait_for(task, timeout=10)

    assert result.status == RunState.COMPLETED
    assert guard.snapshot(run_id)["reserved"] == 0
    assert guard._runs[run_id].reservations == {}


@pytest.mark.asyncio
async def test_interrupt_after_completed_is_rejected_without_events(
    store: SQLiteStateStore,
) -> None:
    """An already-terminal run returns a structured rejection and writes nothing."""
    runtime = make_runtime(
        store,
        ScriptedLLM([LLMResponse(content="done")]),
        FakeTools(),
        FakeWorkspace(),
        FakeSandbox(),
    )
    completed = await runtime.start({"goal": "already done"}, run_id="run-done")
    assert completed.status == RunState.COMPLETED
    before = store.load_events("run-done")
    controller = DuplexInterruptController(runtime)

    outcome = await controller.interrupt(
        "run-done",
        InterruptRequest(instruction="too late", mode=InterruptMode.APPEND_CONSTRAINT),
    )

    assert outcome["status"] == "rejected"
    assert outcome["reason"] == "run_terminal"
    assert outcome["appended"] is False
    assert store.load_events("run-done") == before
    assert not events_of(store, "run-done", "INTERRUPT_REQUESTED")
    assert not events_of(store, "run-done", "INTERRUPT_REJECTED")

    runtime_outcome = await runtime.interrupt(
        "run-done", InterruptRequest(instruction="still too late")
    )
    assert isinstance(runtime_outcome, dict)
    assert runtime_outcome["status"] == "rejected"
    assert store.load_events("run-done") == before


@pytest.mark.asyncio
async def test_interrupt_after_concurrent_finish_is_rejected(
    store: SQLiteStateStore,
) -> None:
    """A run finished by another task yields rejected(run_terminal), not run_terminal error."""
    workspace = FakeWorkspace()
    sandbox = FakeSandbox()
    tools = BlockingTools(block_at=1)
    llm = ScriptedLLM([tool_response("step-1")])
    runtime = make_runtime(store, llm, tools, workspace, sandbox)
    controller = DuplexInterruptController(runtime)
    run_id = "run-concurrent-finish"

    task = asyncio.create_task(
        runtime.start({"goal": "finish", "sandbox_id": "sb-cf"}, run_id=run_id)
    )
    await wait_for(tools.blocked.is_set)
    await runtime.cancel(run_id)
    tools.gate.set()
    result = await task
    assert result.status == RunState.FAILED
    before = store.load_events(run_id)

    outcome = await controller.interrupt(
        run_id,
        InterruptRequest(instruction="after finish", mode=InterruptMode.APPEND_CONSTRAINT),
    )

    assert outcome["status"] == "rejected"
    assert outcome["reason"] == "run_terminal"
    assert store.load_events(run_id) == before
    assert store.load_events(run_id)[-1]["type"] == "RUN_FINISHED"


@pytest.mark.asyncio
async def test_interrupt_running_tool_balances_tool_history(
    store: SQLiteStateStore,
) -> None:
    """Interrupting a tool settles it with one synthetic tool message."""
    workspace = FakeWorkspace()
    sandbox = FakeSandbox()
    tools = BlockingTools(block_at=1)
    llm = ScriptedLLM([tool_response("step-1"), LLMResponse(content="done")])
    runtime = make_runtime(store, llm, tools, workspace, sandbox)
    controller = DuplexInterruptController(runtime)
    run_id = "run-balanced"

    task = asyncio.create_task(
        runtime.start({"goal": "balance", "sandbox_id": "sb-b"}, run_id=run_id)
    )
    await wait_for(tools.blocked.is_set)

    await controller.interrupt(
        run_id,
        InterruptRequest(instruction="keep going", mode=InterruptMode.APPEND_CONSTRAINT),
    )
    result = await task

    assert result.status == RunState.COMPLETED
    assert result.tool_calls == 0
    snapshot = store.load_latest_snapshot(run_id)
    assert snapshot is not None
    assert snapshot["tool_calls"] == 0
    assert_balanced_tool_history(snapshot["messages"])
    tool_messages = [
        message for message in snapshot["messages"] if message.get("role") == "tool"
    ]
    assert tool_messages[0]["content"] == "interrupted"
    assert snapshot["messages"][-1]["role"] == "tool" or any(
        message.get("role") == "user" and "keep going" in message.get("content", "")
        for message in snapshot["messages"]
    )
    stale = [
        event["payload"]
        for event in events_of(store, run_id, "TOOL_RESULT")
        if event["payload"].get("stale")
    ]
    assert len(stale) == 1
    assert stale[0]["error_code"] == "interrupted"
    transitions = [
        event["payload"]
        for event in events_of(store, run_id, "STATE_CHANGED")
    ]
    assert {
        "from": RunState.EXECUTING_TOOL.value,
        "to": RunState.INTERRUPTED.value,
    } in transitions
    assert {
        "from": RunState.INTERRUPTED.value,
        "to": RunState.PLANNING.value,
    } in transitions


@pytest.mark.asyncio
async def test_interrupt_settles_every_call_in_assistant_turn(
    store: SQLiteStateStore,
) -> None:
    """All tool_calls in the interrupted assistant turn get one tool message each."""
    workspace = FakeWorkspace()
    tools = BlockingTools(block_at=1)
    llm = ScriptedLLM(
        [
            LLMResponse(
                tool_calls=[
                    {"id": "step-1", "name": "write", "arguments": {"i": 1}},
                    {"id": "step-2", "name": "write", "arguments": {"i": 2}},
                ]
            ),
            LLMResponse(content="done"),
        ]
    )
    runtime = make_runtime(store, llm, tools, workspace, FakeSandbox())
    controller = DuplexInterruptController(runtime)
    run_id = "run-multi-call"
    task = asyncio.create_task(
        runtime.start({"goal": "multi", "sandbox_id": "sb-m"}, run_id=run_id)
    )
    await wait_for(tools.blocked.is_set)
    await controller.interrupt(
        run_id,
        InterruptRequest(instruction="stop here", mode=InterruptMode.APPEND_CONSTRAINT),
    )
    result = await task

    assert result.status == RunState.COMPLETED
    assert result.tool_calls == 0
    snapshot = store.load_latest_snapshot(run_id)
    assert snapshot is not None
    assert_balanced_tool_history(snapshot["messages"])
    tool_ids = [
        message["tool_call_id"]
        for message in snapshot["messages"]
        if message.get("role") == "tool"
    ]
    assert sorted(tool_ids) == ["step-1", "step-2"]
    stale = [
        event["payload"]
        for event in events_of(store, run_id, "TOOL_RESULT")
        if event["payload"].get("stale")
    ]
    assert sorted(payload["step_id"] for payload in stale) == [
        "step-1",
        "step-2",
    ]
    applied = events_of(store, run_id, "INTERRUPT_APPLIED")[0]["payload"]
    assert applied["stale_tool_results"] == 2


@pytest.mark.asyncio
async def test_append_rollback_marker_does_not_skip_later_rewind(
    store: SQLiteStateStore,
) -> None:
    """A stale one-shot rollback marker from APPEND must not skip a later REWIND."""
    workspace = FakeWorkspace()
    tools = BlockingTools(block_at=1)
    llm = GatedLLM(
        [
            tool_response("step-1"),
            LLMResponse(content="done"),
            LLMResponse(content="done-again"),
        ],
        gate_on_call=2,
    )
    runtime = make_runtime(store, llm, tools, workspace, FakeSandbox())
    controller = DuplexInterruptController(runtime)
    run_id = "run-marker"

    task = asyncio.create_task(
        runtime.start({"goal": "marker", "sandbox_id": "sb-mk"}, run_id=run_id)
    )
    await wait_for(tools.blocked.is_set)
    await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="append first", mode=InterruptMode.APPEND_CONSTRAINT
        ),
    )
    assert workspace.rolled_back_to == "step-1"
    # Clear the boundary observation: only a second real rollback can set it
    # again when the later REWIND targets the same step.
    workspace.rolled_back_to = None
    await wait_for(llm.entered.is_set)

    await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="重来",
            mode=InterruptMode.REWIND_AND_BRANCH,
            target_step_id="step-1",
        ),
    )
    result = await task

    assert result.status == RunState.COMPLETED
    assert workspace.rolled_back_to == "step-1"


@pytest.mark.asyncio
async def test_rewind_replay_reexecutes_target_tool(store: SQLiteStateStore) -> None:
    """After restart, a reissued checkpoint step id executes instead of replaying."""
    workspace = FakeWorkspace()
    tools = BlockingTools(block_at=3)
    llm = GatedLLM(
        [
            tool_response("step-1"),
            tool_response("step-2"),
            tool_response("step-3"),
            LLMResponse(content="first-final"),
        ],
        gate_on_call=4,
    )
    runtime = make_runtime(store, llm, tools, workspace, FakeSandbox())
    controller = DuplexInterruptController(runtime)
    run_id = "run-reexecute"

    task = asyncio.create_task(
        runtime.start({"goal": "reexecute", "sandbox_id": "sb-rx"}, run_id=run_id)
    )
    await wait_for(tools.blocked.is_set)
    await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="重来",
            mode=InterruptMode.REWIND_AND_BRANCH,
            target_step_id="step-2",
        ),
    )
    await wait_for(llm.entered.is_set)
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task

    fresh_tools = FakeTools()
    fresh = make_runtime(
        store,
        ScriptedLLM(
            [tool_response("step-2"), LLMResponse(content="done")]
        ),
        fresh_tools,
        workspace,
        FakeSandbox(),
    )
    resumed = await fresh.resume(run_id)

    assert resumed.status == RunState.COMPLETED
    assert fresh_tools.executions == ["write"]
    assert resumed.tool_calls == 2
    rewind_seq = events_of(store, run_id, "REWIND")[0]["seq"]
    later = [
        event
        for event in store.load_events(run_id)
        if event["seq"] > rewind_seq
    ]
    requests = [
        event["payload"]
        for event in later
        if event["type"] == "TOOL_REQUEST"
        and event["payload"].get("step_id") == "step-2"
    ]
    assert len(requests) == 1
    results = [
        event["payload"]
        for event in later
        if event["type"] == "TOOL_RESULT"
        and event["payload"].get("step_id") == "step-2"
        and not event["payload"].get("replayed")
        and not event["payload"].get("stale")
    ]
    assert len(results) == 1


@pytest.mark.asyncio
async def test_rewind_replays_non_idempotent_tool_side_effect(
    store: SQLiteStateStore,
) -> None:
    """A rolled-back non-idempotent step must execute again, not reuse its record.

    The idempotency table is keyed by (run, step, tool, args), so a reissued
    step would otherwise return the pre-rewind result and never re-apply the
    side effect to the restored workspace.
    """
    workspace = FakeWorkspace()
    tools = BlockingTools(block_at=3)
    llm = GatedLLM(
        [
            tool_response("step-1"),
            tool_response("step-2"),
            tool_response("step-3"),
            LLMResponse(content="first-final"),
        ],
        gate_on_call=4,
    )
    runtime = make_runtime(
        store,
        llm,
        tools,
        workspace,
        FakeSandbox(),
        tool_specs=[ToolSpec(name="write", side_effect=True)],
    )
    controller = DuplexInterruptController(runtime)
    run_id = "run-reexecute-nonidempotent"

    task = asyncio.create_task(
        runtime.start({"goal": "reexecute", "sandbox_id": "sb-rx2"}, run_id=run_id)
    )
    await wait_for(tools.blocked.is_set)
    await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="重来",
            mode=InterruptMode.REWIND_AND_BRANCH,
            target_step_id="step-2",
        ),
    )
    await wait_for(llm.entered.is_set)
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task

    fresh_tools = FakeTools()
    fresh = make_runtime(
        store,
        ScriptedLLM([tool_response("step-2"), LLMResponse(content="done")]),
        fresh_tools,
        workspace,
        FakeSandbox(),
        tool_specs=[ToolSpec(name="write", side_effect=True)],
    )
    resumed = await fresh.resume(run_id)

    assert resumed.status == RunState.COMPLETED
    assert fresh_tools.executions == ["write"]
    rewind_seq = events_of(store, run_id, "REWIND")[0]["seq"]
    replayed_results = [
        event["payload"]
        for event in store.load_events(run_id)
        if event["seq"] > rewind_seq
        and event["type"] == "TOOL_RESULT"
        and event["payload"].get("step_id") == "step-2"
        and not event["payload"].get("replayed")
        and not event["payload"].get("stale")
    ]
    assert len(replayed_results) == 1
    assert replayed_results[0]["forced"] is True


@pytest.mark.asyncio
async def test_live_rewind_after_resume_reexecutes_target(
    store: SQLiteStateStore,
) -> None:
    """Resume at step 3, then live REWIND to step-1 must execute step-1 again."""
    workspace = FakeWorkspace()
    first_tools = BlockingTools(block_at=3)
    first_llm = ScriptedLLM(
        [
            tool_response("step-1"),
            tool_response("step-2"),
            tool_response("step-3"),
        ]
    )
    runtime = make_runtime(store, first_llm, first_tools, workspace, FakeSandbox())
    run_id = "run-live-rewind"
    task = asyncio.create_task(
        runtime.start({"goal": "live", "sandbox_id": "sb-lr"}, run_id=run_id)
    )
    await wait_for(first_tools.blocked.is_set)
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task

    fresh_tools = FakeTools()
    fresh_llm = GatedLLM(
        [tool_response("step-1"), LLMResponse(content="done")],
        gate_on_call=1,
    )
    fresh = make_runtime(
        store, fresh_llm, fresh_tools, workspace, FakeSandbox()
    )
    controller = DuplexInterruptController(fresh)
    # D5: the crash mid-step-3 is ambiguous, so the first resume parks.  Skip
    # is the explicit exit that lets the live-rewind scenario proceed.
    parked = await fresh.resume(run_id)
    assert parked.status == RunState.WAITING_APPROVAL
    assert fresh_tools.executions == []
    resume_task = asyncio.create_task(
        fresh.resume(run_id, approval="skip")
    )
    await wait_for(fresh_llm.entered.is_set)
    await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="重来",
            mode=InterruptMode.REWIND_AND_BRANCH,
            target_step_id="step-1",
        ),
    )
    result = await resume_task

    assert result.status == RunState.COMPLETED
    assert fresh_tools.executions == ["write"]
    # The checkpoint event persisted the pre-call conversation; after a fresh
    # runtime resumes, REWIND must truncate the discarded branch.
    resumed_view = fresh_llm.seen_messages[1]
    assert [message["content"] for message in resumed_view] == ["live", "重来"]
    rewind_seq = events_of(store, run_id, "REWIND")[0]["seq"]
    later = [
        event
        for event in store.load_events(run_id)
        if event["seq"] > rewind_seq
    ]
    assert any(
        event["type"] == "TOOL_REQUEST"
        and event["payload"].get("step_id") == "step-1"
        for event in later
    )
    assert any(
        event["type"] == "TOOL_RESULT"
        and event["payload"].get("step_id") == "step-1"
        and not event["payload"].get("replayed")
        and not event["payload"].get("stale")
        for event in later
    )


def _legacy_rewind_payload(store: SQLiteStateStore, run_id: str) -> dict:
    events = store.load_events(run_id)
    rewind = next(event for event in events if event["type"] == "REWIND")
    payload = dict(rewind["payload"])
    payload.pop("checkpoint_seq", None)
    store.conn.execute(
        "UPDATE run_events SET payload_json = ? WHERE run_id = ? AND type = 'REWIND'",
        (
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            run_id,
        ),
    )
    store.conn.commit()
    return payload


async def _crash_after_rewind_to_step_2(
    store: SQLiteStateStore, workspace: FakeWorkspace, run_id: str
) -> None:
    tools = BlockingTools(block_at=3)
    llm = GatedLLM(
        [
            tool_response("step-1"),
            tool_response("step-2"),
            tool_response("step-3"),
            LLMResponse(content="first-final"),
        ],
        gate_on_call=4,
    )
    runtime = make_runtime(store, llm, tools, workspace, FakeSandbox())
    controller = DuplexInterruptController(runtime)
    task = asyncio.create_task(
        runtime.start({"goal": "legacy", "sandbox_id": "sb-lg"}, run_id=run_id)
    )
    await wait_for(tools.blocked.is_set)
    await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="重来",
            mode=InterruptMode.REWIND_AND_BRANCH,
            target_step_id="step-2",
        ),
    )
    await wait_for(llm.entered.is_set)
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_rewind_replay_legacy_zero_checkpoint_seq(
    store: SQLiteStateStore,
) -> None:
    """A legacy REWIND without checkpoint_seq falls back to the checkpoint event."""
    workspace = FakeWorkspace()
    run_id = "run-legacy-seq"
    await _crash_after_rewind_to_step_2(store, workspace, run_id)
    _legacy_rewind_payload(store, run_id)

    fresh_tools = FakeTools()
    fresh = make_runtime(
        store,
        ScriptedLLM([tool_response("step-2"), LLMResponse(content="done")]),
        fresh_tools,
        workspace,
        FakeSandbox(),
    )
    resumed = await fresh.resume(run_id)

    assert resumed.status == RunState.COMPLETED
    assert fresh_tools.executions == ["write"]


@pytest.mark.asyncio
async def test_rewind_replay_without_checkpoint_is_corrupt(
    store: SQLiteStateStore,
) -> None:
    """If no preceding checkpoint can be resolved, replay refuses to guess."""
    workspace = FakeWorkspace()
    run_id = "run-corrupt-seq"
    await _crash_after_rewind_to_step_2(store, workspace, run_id)
    _legacy_rewind_payload(store, run_id)
    store.conn.execute(
        "UPDATE run_events SET type = 'CHECKPOINT_LEGACY' "
        "WHERE run_id = ? AND type = 'CHECKPOINT_CREATED'",
        (run_id,),
    )
    store.conn.commit()

    fresh = make_runtime(
        store,
        ScriptedLLM([LLMResponse(content="done")]),
        FakeTools(),
        workspace,
        FakeSandbox(),
    )
    with pytest.raises(HarnessError) as exc_info:
        await fresh.resume(run_id)
    assert exc_info.value.code == "state_store_corrupt"


@pytest.mark.asyncio
async def test_cross_rewind_resolved_requests_are_segmented(
    store: SQLiteStateStore,
) -> None:
    """A pre-REWIND stale result must not settle a post-REWIND same-id request."""
    run_id = "run-cross-resolved"
    config = RuntimeConfig().model_dump(mode="json")
    store.append_event(
        run_id,
        "RUN_CREATED",
        {
            "task": {"goal": "cross"},
            "config": config,
            "status": "INIT",
            "trace_id": "trace-cross",
            "started_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
    )
    store.append_event(run_id, "LLM_REQUEST", {"step_id": "plan-0"})
    store.append_event(
        run_id,
        "LLM_RESPONSE",
        {
            "step_id": "plan-0",
            "usage": {},
            "content": None,
            "tool_calls": [{"id": "step-1", "name": "write", "arguments": {}}],
        },
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "PLANNING", "to": "EXECUTING_TOOL"}
    )
    store.append_event(
        run_id,
        "TOOL_REQUEST",
        {"step_id": "step-1", "name": "write", "arguments": {}},
    )
    store.append_event(
        run_id,
        "TOOL_RESULT",
        {
            "step_id": "step-1",
            "name": "write",
            "ok": False,
            "error_code": "interrupted",
            "stale": True,
            "discarded": True,
        },
    )
    checkpoint_seq = store.append_event(
        run_id,
        "CHECKPOINT_CREATED",
        {
            "step_id": "step-1",
            "tool": "write",
            "workspace_commit": "checkpoint-step-1",
            "step": 0,
            "tool_calls": 0,
        },
    )
    store.append_event(
        run_id,
        "REWIND",
        {
            "target_step_id": "step-1",
            "branch": f"rewind/{run_id}/1",
            "workspace_commit": "checkpoint-step-1",
            "checkpoint_seq": checkpoint_seq,
            "messages": [{"role": "user", "content": "cross"}],
            "checkpoint_order": ["step-1"],
            "step": 0,
            "tool_calls": 0,
            "used_step_ids": [],
            "n": 1,
        },
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "EXECUTING_TOOL", "to": "INTERRUPTED"}
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INTERRUPTED", "to": "PLANNING"}
    )
    store.append_event(run_id, "LLM_REQUEST", {"step_id": "plan-1"})
    store.append_event(
        run_id,
        "LLM_RESPONSE",
        {
            "step_id": "plan-1",
            "usage": {},
            "content": None,
            "tool_calls": [{"id": "step-1", "name": "write", "arguments": {}}],
        },
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "PLANNING", "to": "EXECUTING_TOOL"}
    )
    store.append_event(
        run_id,
        "TOOL_REQUEST",
        {"step_id": "step-1", "name": "write", "arguments": {}},
    )

    tools = FakeTools()
    runtime = make_runtime(
        store,
        ScriptedLLM([LLMResponse(content="done")]),
        tools,
        FakeWorkspace(),
        FakeSandbox(),
    )
    result = await runtime.resume(run_id)

    # D5: the post-REWIND same-id TOOL_REQUEST has no result and is an
    # ambiguous crash-mid-tool, so it must park instead of being reissued.
    assert result.status == RunState.WAITING_APPROVAL
    assert tools.executions == []
    payloads = [
        event["payload"]
        for event in events_of(store, run_id, "TOOL_RESULT")
        if event["payload"].get("step_id") == "step-1"
    ]
    # The pre-REWIND stale result is not allowed to settle the post-REWIND
    # request: exactly one new synthetic interrupted_unknown result exists.
    synthetic = [
        payload
        for payload in payloads
        if payload.get("stale")
        and payload.get("error_code") == "interrupted_unknown"
    ]
    assert len(synthetic) == 1
    assert synthetic[0]["ok"] is False
    assert synthetic[0]["result"] is None
    assert not [
        payload
        for payload in payloads
        if not payload.get("stale")
        and payload.get("error_code") == "interrupted"
    ]
    snapshot = store.load_latest_snapshot(run_id)
    assert snapshot is not None
    assert snapshot["state"] == "WAITING_APPROVAL"
    assert_balanced_tool_history(snapshot["messages"])

    skipped = await runtime.resume(run_id, approval="skip")

    assert skipped.status == RunState.COMPLETED
    assert tools.executions == []
    snapshot = store.load_latest_snapshot(run_id)
    assert snapshot is not None
    assert_balanced_tool_history(snapshot["messages"])


@pytest.mark.asyncio
async def test_pause_before_tool_request_resumes_balanced(
    store: SQLiteStateStore,
) -> None:
    """Pause while the pre-call checkpoint runs leaves no dangling tool call."""
    workspace = BlockingCheckpointWorkspace()
    llm = ScriptedLLM([tool_response("step-1")])
    runtime = make_runtime(store, llm, FakeTools(), workspace, FakeSandbox())
    run_id = "run-pause-before-request"
    task = asyncio.create_task(
        runtime.start({"goal": "pause pre-request"}, run_id=run_id)
    )
    await wait_for(workspace.checkpoint_started.is_set)
    await runtime.pause(run_id)
    workspace.checkpoint_gate.set()
    paused = await task

    assert paused.status == RunState.INTERRUPTED
    assert not events_of(store, run_id, "TOOL_REQUEST")

    fresh_llm = GatedLLM([LLMResponse(content="done")], gate_on_call=99)
    fresh = make_runtime(
        store, fresh_llm, FakeTools(), workspace, FakeSandbox()
    )
    resumed = await fresh.resume(run_id)

    assert resumed.status == RunState.COMPLETED
    snapshot = store.load_latest_snapshot(run_id)
    assert snapshot is not None
    assert_balanced_tool_history(snapshot["messages"])
    assert fresh_llm.seen_messages
    assert_balanced_tool_history(fresh_llm.seen_messages[0])


@pytest.mark.asyncio
async def test_crash_before_tool_request_resumes_balanced(
    store: SQLiteStateStore,
) -> None:
    """A kill during the pre-call checkpoint replays a balanced history."""
    workspace = BlockingCheckpointWorkspace()
    llm = ScriptedLLM([tool_response("step-1")])
    runtime = make_runtime(store, llm, FakeTools(), workspace, FakeSandbox())
    run_id = "run-crash-before-request"
    task = asyncio.create_task(
        runtime.start({"goal": "crash pre-request"}, run_id=run_id)
    )
    await wait_for(workspace.checkpoint_started.is_set)
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task

    assert not events_of(store, run_id, "TOOL_REQUEST")
    fresh_llm = GatedLLM([LLMResponse(content="done")], gate_on_call=99)
    fresh = make_runtime(
        store, fresh_llm, FakeTools(), workspace, FakeSandbox()
    )
    resumed = await fresh.resume(run_id)

    assert resumed.status == RunState.COMPLETED
    snapshot = store.load_latest_snapshot(run_id)
    assert snapshot is not None
    assert_balanced_tool_history(snapshot["messages"])
    assert fresh_llm.seen_messages
    assert_balanced_tool_history(fresh_llm.seen_messages[0])


@pytest.mark.asyncio
async def test_no_child_interrupt_during_checkpoint_settles_history(
    store: SQLiteStateStore,
) -> None:
    """A barge-in while create_checkpoint runs must not append tool events."""
    workspace = BlockingCheckpointWorkspace()
    llm = ScriptedLLM(
        [tool_response("step-1"), LLMResponse(content="done")]
    )
    runtime = make_runtime(store, llm, FakeTools(), workspace, FakeSandbox())
    controller = DuplexInterruptController(runtime)
    run_id = "run-no-child"
    task = asyncio.create_task(
        runtime.start({"goal": "no child", "sandbox_id": "sb-nc"}, run_id=run_id)
    )
    await wait_for(workspace.checkpoint_started.is_set)

    interrupt_task = asyncio.create_task(
        controller.interrupt(
            run_id,
            InterruptRequest(
                instruction="stop and replan", mode=InterruptMode.APPEND_CONSTRAINT
            ),
        )
    )
    await wait_for(lambda: bool(events_of(store, run_id, "INTERRUPT_APPLIED")))
    applied_seq = events_of(store, run_id, "INTERRUPT_APPLIED")[0]["seq"]
    workspace.checkpoint_gate.set()
    await interrupt_task
    result = await task

    assert result.status == RunState.COMPLETED
    later_tool_events = [
        event
        for event in store.load_events(run_id)
        if event["seq"] > applied_seq
        and event["type"] in {"CHECKPOINT_CREATED", "TOOL_REQUEST"}
    ]
    assert later_tool_events == []
    snapshot = store.load_latest_snapshot(run_id)
    assert snapshot is not None
    assert_balanced_tool_history(snapshot["messages"])


@pytest.mark.asyncio
async def test_no_child_interrupt_serializes_two_controllers(
    store: SQLiteStateStore,
) -> None:
    """The second controller waits for the loop to consume the first outcome."""
    workspace = BlockingCheckpointWorkspace()
    llm = ScriptedLLM(
        [tool_response("step-1"), LLMResponse(content="done")]
    )
    runtime = make_runtime(store, llm, FakeTools(), workspace, FakeSandbox())
    controller_a = DuplexInterruptController(runtime)
    controller_b = DuplexInterruptController(runtime)
    run_id = "run-no-child-two"
    task = asyncio.create_task(
        runtime.start({"goal": "two", "sandbox_id": "sb-nc2"}, run_id=run_id)
    )
    await wait_for(workspace.checkpoint_started.is_set)

    first = asyncio.create_task(
        controller_a.interrupt(
            run_id,
            InterruptRequest(
                instruction="first", mode=InterruptMode.APPEND_CONSTRAINT
            ),
        )
    )
    await wait_for(lambda: bool(events_of(store, run_id, "INTERRUPT_APPLIED")))
    second = asyncio.create_task(
        controller_b.interrupt(
            run_id,
            InterruptRequest(
                instruction="second", mode=InterruptMode.APPEND_CONSTRAINT
            ),
        )
    )
    await asyncio.sleep(0)
    # The first controller still owns the run until the blocked loop consumes
    # its outcome, so the second has not even persisted a request yet.
    assert len(events_of(store, run_id, "INTERRUPT_REQUESTED")) == 1

    workspace.checkpoint_gate.set()
    outcomes = await asyncio.gather(first, second)
    result = await task

    assert all(isinstance(outcome, dict) for outcome in outcomes)
    assert result.status in {RunState.COMPLETED, RunState.WAITING_APPROVAL}
    events = store.load_events(run_id)
    finished_at = next(
        (index for index, event in enumerate(events) if event["type"] == "RUN_FINISHED"),
        None,
    )
    if finished_at is not None:
        assert all(
            event["type"] == "RUN_FINISHED" for event in events[finished_at:]
        )


@pytest.mark.asyncio
async def test_resume_after_append_replays_instruction(
    store: SQLiteStateStore,
) -> None:
    """INSTRUCTION_APPENDED is replayed when no later snapshot covers it."""
    workspace = FakeWorkspace()
    llm = MultiGateLLM(
        [LLMResponse(content="done"), LLMResponse(content="later")],
        gate_calls={1, 2},
    )
    runtime = make_runtime(store, llm, FakeTools(), workspace, FakeSandbox())
    controller = DuplexInterruptController(runtime)
    run_id = "run-append-replay"
    task = asyncio.create_task(
        runtime.start({"goal": "append", "sandbox_id": "sb-ar"}, run_id=run_id)
    )
    await wait_for(llm.entered[1].is_set)
    await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="new constraint", mode=InterruptMode.APPEND_CONSTRAINT
        ),
    )
    await wait_for(llm.entered[2].is_set)
    instruction_event = events_of(store, run_id, "INSTRUCTION_APPENDED")[0]
    snapshot = store.load_latest_snapshot(run_id)
    assert snapshot["snapshot_seq"] < instruction_event["seq"]
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task

    fresh_llm = GatedLLM([LLMResponse(content="done")], gate_on_call=99)
    fresh = make_runtime(
        store, fresh_llm, FakeTools(), workspace, FakeSandbox()
    )
    resumed = await fresh.resume(run_id)

    assert resumed.status == RunState.COMPLETED
    assert fresh_llm.seen_messages
    assert any(
        message.get("role") == "user"
        and "new constraint" in str(message.get("content"))
        for message in fresh_llm.seen_messages[0]
    )


@pytest.mark.asyncio
async def test_reconciled_interrupted_call_executes_on_next_resume(
    store: SQLiteStateStore,
) -> None:
    """A reconciled stale call is not treated as completed by a later replay."""
    run_id = "run-reconciled"
    config = RuntimeConfig().model_dump(mode="json")
    store.append_event(
        run_id,
        "RUN_CREATED",
        {
            "task": {"goal": "reconcile"},
            "config": config,
            "status": "INIT",
            "trace_id": "trace-reconcile",
            "started_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
    )
    store.append_event(run_id, "LLM_REQUEST", {"step_id": "plan-0"})
    store.append_event(
        run_id,
        "LLM_RESPONSE",
        {
            "step_id": "plan-0",
            "usage": {},
            "content": None,
            "tool_calls": [{"id": "step-1", "name": "write", "arguments": {}}],
        },
    )

    first_llm = MultiGateLLM(
        [LLMResponse(content="never")], gate_calls={1}
    )
    first = make_runtime(
        store, first_llm, FakeTools(), FakeWorkspace(), FakeSandbox()
    )
    first_task = asyncio.create_task(first.resume(run_id))
    await wait_for(first_llm.entered[1].is_set)
    first_task.cancel()
    with suppress(asyncio.CancelledError):
        await first_task

    reconciled = [
        event["payload"]
        for event in events_of(store, run_id, "TOOL_RESULT")
        if event["payload"].get("step_id") == "step-1"
    ]
    assert len(reconciled) == 1
    assert reconciled[0]["stale"] is True
    assert reconciled[0]["discarded"] is True
    assert reconciled[0]["error_code"] == "interrupted"

    fresh_tools = FakeTools()
    fresh = make_runtime(
        store,
        ScriptedLLM(
            [tool_response("step-1"), LLMResponse(content="done")]
        ),
        fresh_tools,
        FakeWorkspace(),
        FakeSandbox(),
    )
    resumed = await fresh.resume(run_id)

    assert resumed.status == RunState.COMPLETED
    assert resumed.tool_calls == 1
    assert fresh_tools.executions == ["write"]
    assert any(
        event["type"] == "TOOL_REQUEST"
        and event["payload"].get("step_id") == "step-1"
        for event in events_of(store, run_id, "TOOL_REQUEST")
    )


@pytest.mark.asyncio
async def test_interrupt_on_suspended_run_replays_instruction(
    store: SQLiteStateStore,
) -> None:
    """APPEND on a paused run (no live loop) survives a later resume."""
    run_id = "run-suspended-append"
    config = RuntimeConfig().model_dump(mode="json")
    store.append_event(
        run_id,
        "RUN_CREATED",
        {
            "task": {"goal": "suspended"},
            "config": config,
            "status": "INIT",
            "trace_id": "trace-suspended",
            "started_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
    )
    store.append_event(
        run_id, "PAUSE", {"previous_state": "PLANNING", "reason": "paused"}
    )

    runtime = make_runtime(
        store, ScriptedLLM([]), FakeTools(), FakeWorkspace(), FakeSandbox()
    )
    controller = DuplexInterruptController(runtime)
    outcome = await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="after suspension", mode=InterruptMode.APPEND_CONSTRAINT
        ),
    )
    assert outcome["status"] == "applied"
    assert events_of(store, run_id, "INSTRUCTION_APPENDED")

    fresh_llm = GatedLLM([LLMResponse(content="done")], gate_on_call=99)
    fresh = make_runtime(
        store, fresh_llm, FakeTools(), FakeWorkspace(), FakeSandbox()
    )
    resumed = await fresh.resume(run_id)

    assert resumed.status == RunState.COMPLETED
    assert any(
        message.get("role") == "user"
        and "after suspension" in str(message.get("content"))
        for message in fresh_llm.seen_messages[0]
    )


@pytest.mark.asyncio
async def test_rewind_reapplies_instruction(store: SQLiteStateStore) -> None:
    """A REWIND instruction is re-applied after the checkpoint restore."""
    workspace = FakeWorkspace()
    tools = BlockingTools(block_at=1)
    llm = GatedLLM(
        [tool_response("step-1"), LLMResponse(content="done")],
        gate_on_call=99,
    )
    runtime = make_runtime(store, llm, tools, workspace, FakeSandbox())
    controller = DuplexInterruptController(runtime)
    run_id = "run-rewind-instruction"
    task = asyncio.create_task(
        runtime.start({"goal": "rewind", "sandbox_id": "sb-ri"}, run_id=run_id)
    )
    await wait_for(tools.blocked.is_set)
    await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="方案 B",
            mode=InterruptMode.REWIND_AND_BRANCH,
            target_step_id="step-1",
        ),
    )
    result = await task

    assert result.status == RunState.COMPLETED
    rewind_seq = events_of(store, run_id, "REWIND")[0]["seq"]
    appended = [
        event
        for event in events_of(store, run_id, "INSTRUCTION_APPENDED")
        if event["seq"] > rewind_seq
    ]
    assert len(appended) == 1
    assert appended[0]["payload"]["instruction"] == "方案 B"
    assert any(
        message.get("role") == "user"
        and "方案 B" in str(message.get("content"))
        for message in llm.seen_messages[1]
    )


@pytest.mark.asyncio
async def test_replayed_tool_result_keeps_original_seq(
    store: SQLiteStateStore,
) -> None:
    """A replayed TOOL_RESULT must not move the canonical seq used by REWIND."""
    run_id = "run-replayed-seq"
    config = RuntimeConfig().model_dump(mode="json")
    store.append_event(
        run_id,
        "RUN_CREATED",
        {
            "task": {"goal": "seq"},
            "config": config,
            "status": "INIT",
            "trace_id": "trace-seq",
            "started_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
    )
    store.append_event(run_id, "LLM_REQUEST", {"step_id": "plan-0"})
    store.append_event(
        run_id,
        "LLM_RESPONSE",
        {
            "step_id": "plan-0",
            "usage": {},
            "content": None,
            "tool_calls": [{"id": "step-1", "name": "write", "arguments": {}}],
        },
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "PLANNING", "to": "EXECUTING_TOOL"}
    )
    store.append_event(
        run_id,
        "TOOL_REQUEST",
        {"step_id": "step-1", "name": "write", "arguments": {}},
    )
    store.append_event(
        run_id,
        "TOOL_RESULT",
        {
            "step_id": "step-1",
            "name": "write",
            "ok": True,
            "result": {"v": 1},
        },
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "EXECUTING_TOOL", "to": "OBSERVING"}
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "OBSERVING", "to": "PLANNING"}
    )
    checkpoint_seq = store.append_event(
        run_id,
        "CHECKPOINT_CREATED",
        {
            "step_id": "step-2",
            "tool": "write",
            "workspace_commit": "checkpoint-step-2",
            "step": 1,
            "tool_calls": 1,
        },
    )
    store.append_event(
        run_id,
        "TOOL_RESULT",
        {
            "step_id": "step-1",
            "name": "write",
            "ok": True,
            "result": {"v": 1},
            "replayed": True,
            "stale": False,
        },
    )
    store.append_event(
        run_id,
        "REWIND",
        {
            "target_step_id": "step-2",
            "branch": f"rewind/{run_id}/1",
            "workspace_commit": "checkpoint-step-2",
            "checkpoint_seq": checkpoint_seq,
            "messages": [
                {"role": "user", "content": "seq"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "step-1",
                            "type": "function",
                            "function": {
                                "name": "write",
                                "arguments": "{}",
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "step-1",
                    "content": '{"v":1}',
                },
            ],
            "checkpoint_order": ["step-1", "step-2"],
            "step": 1,
            "tool_calls": 1,
            "used_step_ids": ["step-1"],
            "n": 1,
        },
    )

    fresh_tools = FakeTools()
    fresh = make_runtime(
        store,
        ScriptedLLM(
            [tool_response("step-1"), LLMResponse(content="done")]
        ),
        fresh_tools,
        FakeWorkspace(),
        FakeSandbox(),
    )
    resumed = await fresh.resume(run_id)

    assert resumed.status == RunState.COMPLETED
    # step-1's original result precedes the checkpoint, so the reissued id is
    # replayed rather than executed again.
    assert fresh_tools.executions == []
    rewind_seq = events_of(store, run_id, "REWIND")[0]["seq"]
    assert not any(
        event["type"] == "TOOL_REQUEST"
        and event["payload"].get("step_id") == "step-1"
        for event in store.load_events(run_id)
        if event["seq"] > rewind_seq
    )


@pytest.mark.asyncio
async def test_rewind_is_event_sourced_and_resumes_after_restart(
    store: SQLiteStateStore,
) -> None:
    """REWIND persists restored state; a fresh runtime resumes from the checkpoint."""
    workspace = FakeWorkspace()
    sandbox = FakeSandbox()
    tools = BlockingTools(block_at=3)
    llm = GatedLLM(
        [
            tool_response("step-1"),
            tool_response("step-2"),
            tool_response("step-3"),
            LLMResponse(content="first-final"),
        ],
        gate_on_call=4,
    )
    runtime = make_runtime(store, llm, tools, workspace, sandbox)
    controller = DuplexInterruptController(runtime)
    run_id = "run-rewind-restart"

    task = asyncio.create_task(
        runtime.start({"goal": "restart", "sandbox_id": "sb-r"}, run_id=run_id)
    )
    await wait_for(tools.blocked.is_set)
    await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="重来",
            mode=InterruptMode.REWIND_AND_BRANCH,
            target_step_id="step-2",
        ),
    )
    # The loop is now replanning from the checkpoint; kill the process here.
    await wait_for(llm.entered.is_set)
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task

    rewind_events = events_of(store, run_id, "REWIND")
    assert len(rewind_events) == 1
    rewind_payload = rewind_events[0]["payload"]
    assert rewind_payload["target_step_id"] == "step-2"
    assert rewind_payload["step"] == 1
    assert rewind_payload["tool_calls"] == 1
    assert rewind_payload["checkpoint_seq"] > 0
    assert rewind_payload["checkpoint_order"] == ["step-1", "step-2"]
    restored = json.dumps(rewind_payload["messages"], ensure_ascii=False)
    assert "step-1" in restored
    assert "step-2" not in restored
    assert "step-3" not in restored

    fresh_llm = GatedLLM([LLMResponse(content="resumed")], gate_on_call=99)
    fresh = make_runtime(
        store, fresh_llm, FakeTools(), workspace, FakeSandbox()
    )
    resumed = await fresh.resume(run_id)

    assert resumed.status == RunState.COMPLETED
    assert resumed.final_output == "resumed"
    assert await fresh.status(run_id) == RunState.COMPLETED
    first_messages = json.dumps(fresh_llm.seen_messages[0], ensure_ascii=False)
    assert "step-1" in first_messages
    assert "step-2" not in first_messages
    assert "step-3" not in first_messages


@pytest.mark.asyncio
async def test_rewind_apply_error_is_rejected_and_parked(
    store: SQLiteStateStore,
) -> None:
    """A branch backend error rejects the interrupt and resolves the loop."""
    workspace = FakeWorkspace()
    workspace.fail_branch = True
    sandbox = FakeSandbox()
    tools = BlockingTools(block_at=1)
    llm = ScriptedLLM([tool_response("step-1"), LLMResponse(content="done")])
    runtime = make_runtime(store, llm, tools, workspace, sandbox)
    controller = DuplexInterruptController(runtime)
    run_id = "run-apply-error"

    task = asyncio.create_task(
        runtime.start({"goal": "error", "sandbox_id": "sb-e"}, run_id=run_id)
    )
    await wait_for(tools.blocked.is_set)
    outcome = await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="重来",
            mode=InterruptMode.REWIND_AND_BRANCH,
            target_step_id="step-1",
        ),
    )
    result = await task

    assert outcome["status"] == "rejected"
    assert outcome["reason"] == "interrupt_failed"
    assert result.status == RunState.WAITING_APPROVAL
    assert await runtime.status(run_id) == RunState.WAITING_APPROVAL
    rejected = events_of(store, run_id, "INTERRUPT_REJECTED")
    assert len(rejected) == 1
    assert rejected[0]["payload"]["reason"] == "interrupt_failed"
    applied = events_of(store, run_id, "INTERRUPT_APPLIED")[0]["payload"]
    assert applied["rejected"] is True
    assert applied["waiting_approval"] is True
    assert workspace.branch_created is None

    # The failed create consumed no branch number: the next success is /1.
    workspace.fail_branch = False
    success = await runtime.rewind(run_id, "step-1")
    assert success["ok"] is True
    assert success["branch"] == f"rewind/{run_id}/1"


@pytest.mark.asyncio
async def test_rewind_branching_unavailable_fails_loudly(
    store: SQLiteStateStore,
) -> None:
    """A workspace without create_branch is rejected, never silently skipped."""
    class NoBranchWorkspace(FakeWorkspace):
        create_branch = None  # type: ignore[assignment]

    workspace = NoBranchWorkspace()
    runtime = make_runtime(
        store,
        ScriptedLLM([tool_response("step-1"), LLMResponse(content="done")]),
        BlockingTools(block_at=1),
        workspace,
        FakeSandbox(),
    )
    controller = DuplexInterruptController(runtime)
    run_id = "run-no-branch"
    task = asyncio.create_task(
        runtime.start({"goal": "no branch", "sandbox_id": "sb-n"}, run_id=run_id)
    )
    tools = runtime.tools
    await wait_for(tools.blocked.is_set)
    outcome = await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="回滚",
            mode=InterruptMode.REWIND_AND_BRANCH,
            target_step_id="step-1",
        ),
    )
    result = await task

    assert outcome["status"] == "rejected"
    assert outcome["reason"] == "branching_unavailable"
    assert result.status == RunState.WAITING_APPROVAL
    assert workspace.branch_created is None
    assert events_of(store, run_id, "INTERRUPT_REJECTED")[0]["payload"][
        "reason"
    ] == "branching_unavailable"


@pytest.mark.asyncio
async def test_two_controllers_serialize_interrupts(
    store: SQLiteStateStore,
) -> None:
    """Two controller instances share the runtime per-run interrupt lock."""
    workspace = FakeWorkspace()
    sandbox = FakeSandbox()
    tools = BlockingTools(block_at=1)
    llm = ScriptedLLM(
        [tool_response("step-1"), LLMResponse(content="one")]
    )
    runtime = make_runtime(store, llm, tools, workspace, sandbox)
    controller_a = DuplexInterruptController(runtime)
    controller_b = DuplexInterruptController(runtime)
    run_id = "run-two-controllers"

    task = asyncio.create_task(
        runtime.start({"goal": "controllers", "sandbox_id": "sb-tc"}, run_id=run_id)
    )
    await wait_for(tools.blocked.is_set)

    outcomes = await asyncio.gather(
        controller_a.interrupt(
            run_id,
            InterruptRequest(
                instruction="first", mode=InterruptMode.APPEND_CONSTRAINT
            ),
        ),
        controller_b.interrupt(
            run_id,
            InterruptRequest(
                instruction="second", mode=InterruptMode.APPEND_CONSTRAINT
            ),
        ),
    )
    result = await asyncio.wait_for(task, timeout=10)

    assert all(isinstance(outcome, dict) for outcome in outcomes)
    assert all(outcome.get("status") in {"applied", "rejected"} for outcome in outcomes)
    assert result.status in {
        RunState.COMPLETED,
        RunState.WAITING_APPROVAL,
        RunState.FAILED,
    }
    events = store.load_events(run_id)
    finished_at = next(
        (index for index, event in enumerate(events) if event["type"] == "RUN_FINISHED"),
        None,
    )
    if finished_at is not None:
        assert all(
            event["type"] == "RUN_FINISHED" for event in events[finished_at:]
        )


@pytest.mark.parametrize("instruction", ["重来", "回滚", "撤销", "从第 3 步开始"])
def test_classifier_rewind_keywords(instruction: str) -> None:
    mode, rule, confidence = DuplexInterruptController.classify(instruction)
    assert mode == InterruptMode.REWIND_AND_BRANCH
    assert rule in instruction
    assert confidence > 0


@pytest.mark.parametrize("instruction", ["加一行日志", "继续执行", ""])
def test_classifier_defaults_to_append(instruction: str) -> None:
    mode, rule, confidence = DuplexInterruptController.classify(instruction)
    assert mode == InterruptMode.APPEND_CONSTRAINT
    assert rule == "default_append"
    assert confidence == 0.0


@pytest.mark.asyncio
async def test_interrupt_rejection_is_traced(store: SQLiteStateStore) -> None:
    """INTERRUPT_REJECTED emits an interrupt trace span."""
    tracer = FakeTracer()
    workspace = FakeWorkspace()
    llm = GatedLLM([LLMResponse(content="done")], gate_on_call=1)
    runtime = make_runtime(
        store, llm, FakeTools(), workspace, FakeSandbox(), tracer=tracer
    )
    controller = DuplexInterruptController(runtime)
    run_id = "run-trace"
    task = asyncio.create_task(
        runtime.start({"goal": "trace", "sandbox_id": "sb-tr"}, run_id=run_id)
    )
    await wait_for(llm.entered.is_set)
    outcome = await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="重来",
            mode=InterruptMode.REWIND_AND_BRANCH,
            target_step_id="step-404",
        ),
    )
    assert outcome["status"] == "rejected"
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    names = [span["name"] for span in tracer.spans]
    assert "barge_in_rejected" in names
    interrupt_spans = [
        span
        for span in tracer.spans
        if span["name"] in {"barge_in", "barge_in_rejected"}
    ]
    assert interrupt_spans
    assert all(span["type"] == "interrupt" for span in interrupt_spans)


@pytest.mark.asyncio
async def test_rewind_to_interrupted_tool_rolls_back_once(
    store: SQLiteStateStore,
) -> None:
    """Rewinding to the interrupted tool's own checkpoint does not roll back twice."""
    workspace = SingleRollbackWorkspace()
    tools = BlockingTools(block_at=2)
    llm = ScriptedLLM(
        [tool_response("step-1"), tool_response("step-2"), LLMResponse(content="done")]
    )
    runtime = make_runtime(store, llm, tools, workspace, FakeSandbox())
    controller = DuplexInterruptController(runtime)
    run_id = "run-single-rollback"
    task = asyncio.create_task(
        runtime.start({"goal": "rollback once", "sandbox_id": "sb-ro"}, run_id=run_id)
    )
    await wait_for(tools.blocked.is_set)
    await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="重来",
            mode=InterruptMode.REWIND_AND_BRANCH,
            target_step_id="step-2",
        ),
    )
    result = await task

    assert result.status == RunState.COMPLETED
    # SingleRollbackWorkspace raises if the target is rolled back twice.
    assert workspace.rolled_back_to == "step-2"


@pytest.mark.asyncio
async def test_interrupt_with_real_snapshotter_creates_branch(
    store: SQLiteStateStore, tmp_path
) -> None:
    """The production WorkspaceSnapshotter supports has_checkpoint/create_branch."""
    workspace = WorkspaceSnapshotter(tmp_path / "workspace")
    workspace.init()
    tools = BlockingTools(block_at=2)
    llm = ScriptedLLM(
        [tool_response("step-1"), tool_response("step-2"), LLMResponse(content="done")]
    )
    runtime = make_runtime(store, llm, tools, workspace, FakeSandbox())
    controller = DuplexInterruptController(runtime)
    run_id = "run-real-snapshot"
    task = asyncio.create_task(
        runtime.start({"goal": "real", "sandbox_id": "sb-real"}, run_id=run_id)
    )
    await wait_for(tools.blocked.is_set)
    await controller.interrupt(
        run_id,
        InterruptRequest(
            instruction="重来",
            mode=InterruptMode.REWIND_AND_BRANCH,
            target_step_id="step-1",
        ),
    )
    result = await task

    assert result.status == RunState.COMPLETED
    assert workspace.has_checkpoint("step-1")
    branch_ref = f"rewind/{run_id}/1"
    resolved = workspace.git(
        "rev-parse", "--verify", f"refs/heads/{branch_ref}", check=False
    )
    assert resolved.returncode == 0
    assert resolved.stdout.strip()
