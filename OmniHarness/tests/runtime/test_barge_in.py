"""Duplex barge-in semantics (spec §8.4, §8.8 S7).

Tests drive only the public ``HarnessRuntime`` / ``DuplexInterruptController``
seams.  Boundary fakes live at the LLM, tool, workspace and sandbox seams.
Synchronization uses events and bounded polling; no test sleeps to infer that
work happened.
"""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from runtime.barge_in import (
    DuplexInterruptController,
    InterruptMode,
    InterruptRequest,
)
from runtime.engine import HarnessRuntime
from runtime.models import LLMResponse, RunState, ToolResult, ToolSpec
from runtime.state_store import SQLiteStateStore
from tests.runtime.support import FakeTools, ScriptedLLM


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
        self.rolled_back_to: str | None = None
        self.rollback_head: str | None = None

    def current_head(self) -> str:
        return self.head

    def create_checkpoint(self, step_id: str, metadata: dict | None = None):
        self.head = f"checkpoint-{step_id}"
        self.checkpoints.append(step_id)
        return SimpleNamespace(commit_hash=self.head, step_id=step_id)

    def has_checkpoint(self, step_id: str) -> bool:
        return step_id in self.checkpoints

    def create_branch(self, name: str, commit: str) -> str:
        self.branch_created = name
        self.branch_commit = commit
        return commit

    def rollback_to_step(self, step_id: str) -> None:
        self.rolled_back_to = step_id
        self.head = f"checkpoint-{step_id}"
        self.rollback_head = self.head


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


class BlockingTools(FakeTools):
    """Tool boundary fake that blocks once on the Nth execution."""

    def __init__(self, *, block_at: int) -> None:
        super().__init__()
        self.block_at = block_at
        self.calls = 0
        self.cancelled = 0
        self.blocked = asyncio.Event()

    async def execute(self, name: str, args: dict, ctx):
        self.calls += 1
        if self.calls == self.block_at:
            self.blocked.set()
            try:
                await asyncio.sleep(3600)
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


SIDE_EFFECT_SPECS = [
    ToolSpec(name="write", side_effect=True, idempotent=True)
]


def make_runtime(store, llm, tools, workspace, sandbox) -> HarnessRuntime:
    return HarnessRuntime(
        store=store,
        llm=llm,
        tools=tools,
        workspace=workspace,
        sandbox=sandbox,
        tool_specs=SIDE_EFFECT_SPECS,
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
    assert applied[0]["payload"]["stale_tool_results"] == 0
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
    assert stale[0]["payload"]["result"] == {"late": "discard-me"}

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

    assert result.status == RunState.COMPLETED
    rejected = events_of(store, run_id, "INTERRUPT_REJECTED")
    assert len(rejected) == 1
    assert rejected[0]["payload"]["reason"] == "checkpoint_not_found"
    assert rejected[0]["payload"]["target_step_id"] == "step-404"
    assert workspace.branch_created is None
    assert workspace.rolled_back_to is None

    applied = events_of(store, run_id, "INTERRUPT_APPLIED")[0]["payload"]
    assert applied["rejected"] is True
    assert applied["fallback"] == InterruptMode.APPEND_CONSTRAINT.value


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
