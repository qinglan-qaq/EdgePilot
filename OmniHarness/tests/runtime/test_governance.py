"""Budget and loop governance (spec §8.5, §8.8).

The guard is exercised directly through its public seam and integrated into the
real ``HarnessRuntime`` over a real ``SQLiteStateStore``.  Only boundary fakes
are used: ``ScriptedLLM``, ``FakeTools``, ``FakeClock`` and a workspace probe
that owns a sentinel file so "workspace not deleted" is observable.  There are
no sleeps: the injected clock advances instantly and the runtime loop is
awaited directly.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from runtime.engine import HarnessRuntime
from runtime.governance import BudgetConfig, BudgetGuard
from runtime.models import HarnessError, LLMResponse, RunState, RuntimeConfig
from runtime.state_store import SQLiteStateStore
from tests.runtime.support import FakeTools, ScriptedLLM


class FakeClock:
    """Deterministic monotonic clock boundary (spec §5.11)."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class ProbeWorkspace:
    """Workspace boundary fake with an on-disk sentinel.

    The runtime must never delete or stop the workspace when a budget or loop
    suspension happens.  ``delete`` records an attempted removal so the tests
    can assert it was never called.
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.sentinel = self.root / "sentinel.txt"
        self.sentinel.write_text("keep-me", encoding="utf-8")
        self.deleted: list[str] = []

    def current_head(self) -> str:
        return "base-commit"

    def delete(self) -> None:
        self.deleted.append("delete")


async def wait_for(predicate, *, attempts: int = 1000) -> None:
    """Bounded polling helper (5ms * 1000 ≈ 5s); no fixed-duration waits."""
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition was not observed before the poll bound")


class RecordingLLM(ScriptedLLM):
    """LLM boundary fake that also records the messages it was given."""

    def __init__(self, responses: list[LLMResponse]) -> None:
        super().__init__(responses)
        self.seen: list[list[dict]] = []

    async def complete(self, messages, tools, *, run_id: str, step_id: str):
        self.seen.append(list(messages))
        return await super().complete(
            messages, tools, run_id=run_id, step_id=step_id
        )


class AdvancingLLM(ScriptedLLM):
    """LLM boundary fake that advances an injected clock after each call."""

    def __init__(self, responses, clock: FakeClock, advance: float) -> None:
        super().__init__(responses)
        self.clock = clock
        self.advance = advance

    async def complete(self, messages, tools, *, run_id: str, step_id: str):
        response = await super().complete(
            messages, tools, run_id=run_id, step_id=step_id
        )
        self.clock.advance(self.advance)
        return response


class ControlledLLM(ScriptedLLM):
    """Scripted LLM with an armable per-call clock advance."""

    def __init__(self, responses, clock: FakeClock) -> None:
        super().__init__(responses)
        self.clock = clock
        self.advance_next = 0.0

    async def complete(self, messages, tools, *, run_id: str, step_id: str):
        response = await super().complete(
            messages, tools, run_id=run_id, step_id=step_id
        )
        if self.advance_next:
            self.clock.advance(self.advance_next)
        return response


class GatedLLM:
    """LLM boundary fake that blocks inside ``complete`` until released."""

    def __init__(self, response: LLMResponse) -> None:
        self.response = response
        self.started = asyncio.Event()
        self.gate = asyncio.Event()

    async def complete(self, messages, tools, *, run_id: str, step_id: str):
        self.started.set()
        await self.gate.wait()
        return self.response


class GatedTools(FakeTools):
    """Tool boundary fake that blocks inside ``execute`` until released."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.gate = asyncio.Event()

    async def execute(self, name: str, args: dict, ctx):
        self.started.set()
        await self.gate.wait()
        return await super().execute(name, args, ctx)


class SlowBudgetExceededStore(SQLiteStateStore):
    """Real store whose first BUDGET_EXCEEDED append blocks in a thread."""

    def __init__(self, path) -> None:
        super().__init__(path)
        self.entered = threading.Event()
        self.release = threading.Event()
        self._blocked = False
        self._block_lock = threading.Lock()

    def append_event(self, run_id, event_type, payload) -> int:
        should_block = False
        if event_type == "BUDGET_EXCEEDED":
            with self._block_lock:
                if not self._blocked:
                    self._blocked = True
                    should_block = True
        if should_block:
            self.entered.set()
            if not self.release.wait(timeout=5):
                raise AssertionError("budget store gate was never released")
        return super().append_event(run_id, event_type, payload)


def assert_tool_history_balanced(messages: list[dict]) -> None:
    """Every assistant tool_call must have a matching role=tool message."""
    tool_ids = {
        message.get("tool_call_id")
        for message in messages
        if isinstance(message, dict) and message.get("role") == "tool"
    }
    assistant_ids: set[str] = set()
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            call_id = call.get("id")
            assistant_ids.add(call_id)
            assert call_id in tool_ids, (
                f"assistant tool_call {call_id!r} has no tool message"
            )
    assert tool_ids <= assistant_ids


def seed_paused_after_llm_response(
    store: SQLiteStateStore, run_id: str, *, usage_tokens: int = 100
) -> None:
    """Seed a paused run whose snapshot lags a persisted LLM_RESPONSE.

    The snapshot is taken at PLANNING (budget consumed 0).  The LLM_RESPONSE
    event then records ``usage_tokens`` and a PAUSE follows; no snapshot is
    written after the response, exactly like a real pause between the response
    append and the next transition.
    """
    config = RuntimeConfig().model_dump(mode="json")
    task = {"goal": "seeded paused run"}
    store.append_event(
        run_id,
        "RUN_CREATED",
        {
            "task": task,
            "config": config,
            "status": "INIT",
            "trace_id": "trace-reconcile",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "budget_started_at": 0.0,
        },
    )
    planning_seq = store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
    )
    store.save_snapshot(
        run_id,
        planning_seq,
        {
            "run_id": run_id,
            "state": "PLANNING",
            "status": "PLANNING",
            "messages": [{"role": "user", "content": task["goal"]}],
            "tool_calls": 0,
            "tokens": 0,
            "config": config,
            "task": task,
            "step": 0,
            "workspace_id": run_id,
            "workspace_commit": None,
            "step_ids": [],
            "budget": {
                "consumed": 0,
                "reserved": 0,
                "tool_calls": 0,
                "started_at": 0.0,
            },
            "budget_started_at": 0.0,
        },
        None,
    )
    store.append_event(
        run_id,
        "LLM_REQUEST",
        {"step_id": f"{run_id}:plan-0", "message_count": 1},
    )
    store.append_event(
        run_id,
        "LLM_RESPONSE",
        {
            "step_id": f"{run_id}:plan-0",
            "usage": {"total_tokens": usage_tokens},
            "content": "partial",
            "tool_calls": [],
            "model": "",
        },
    )
    store.append_event(
        run_id, "PAUSE", {"previous_state": "PLANNING", "reason": "paused"}
    )


@pytest.fixture
def store(tmp_path):
    value = SQLiteStateStore(tmp_path / "state.db")
    yield value
    value.close()


def make_runtime(
    store,
    llm,
    tools,
    *,
    workspace=None,
    budget=None,
) -> HarnessRuntime:
    return HarnessRuntime(
        store=store,
        llm=llm,
        tools=tools,
        workspace=workspace if workspace is not None else object(),
        sandbox=object(),
        budget=budget,
    )


def tool_call(call_id: str, name: str = "echo", **arguments) -> dict:
    return {"id": call_id, "name": name, "arguments": arguments}


def events_of(store: SQLiteStateStore, run_id: str, event_type: str) -> list[dict]:
    return [
        event
        for event in store.load_events(run_id)
        if event["type"] == event_type
    ]


def assert_workspace_intact(workspace: ProbeWorkspace) -> None:
    assert workspace.root.exists()
    assert workspace.sentinel.read_text(encoding="utf-8") == "keep-me"
    assert workspace.deleted == []


# -- guard seam ------------------------------------------------------------


def test_budget_config_defaults() -> None:
    config = BudgetConfig()

    assert config.max_tokens == 60_000
    assert config.max_wall_time_sec == 300.0
    assert config.max_tool_calls == 50
    assert config.max_consecutive_same_tool == 3
    assert config.similarity_threshold == 0.90
    assert config.reserve_tokens_per_llm == 4_096


def test_loop_guard_blocks_fourth_direct_call() -> None:
    guard = BudgetGuard(
        BudgetConfig(max_consecutive_same_tool=3), clock=lambda: 0.0
    )

    for _ in range(3):
        guard.check_tool("r", "echo", {"x": 1})

    with pytest.raises(HarnessError) as exc_info:
        guard.check_tool("r", "echo", {"x": 1})

    assert exc_info.value.code == "loop_detected"
    # The blocked fourth call was neither admitted nor appended to history.
    assert guard.snapshot("r")["tool_calls"] == 3


def test_loop_guard_canonicalizes_argument_order() -> None:
    guard = BudgetGuard(
        BudgetConfig(max_consecutive_same_tool=3), clock=lambda: 0.0
    )

    guard.check_tool("r", "echo", {"a": 1, "b": 2})
    guard.check_tool("r", "echo", {"b": 2, "a": 1})
    guard.check_tool("r", "echo", {"a": 1, "b": 2})

    with pytest.raises(HarnessError) as exc_info:
        guard.check_tool("r", "echo", {"b": 2, "a": 1})

    assert exc_info.value.code == "loop_detected"


def test_loop_guard_admits_a_different_tool() -> None:
    guard = BudgetGuard(
        BudgetConfig(max_consecutive_same_tool=3), clock=lambda: 0.0
    )

    guard.check_tool("r", "echo", {"payload": "a" * 200})
    guard.check_tool("r", "echo", {"payload": "a" * 200})
    guard.check_tool("r", "echo", {"payload": "a" * 200})
    # A different tool breaks the consecutive same-tool run.
    guard.check_tool("r", "write", {"payload": "b" * 200})

    assert guard.snapshot("r")["tool_calls"] == 4


def test_record_llm_usage_refunds_and_supplements() -> None:
    guard = BudgetGuard(
        BudgetConfig(max_tokens=10_000, reserve_tokens_per_llm=1_000),
        clock=lambda: 0.0,
    )

    # Refund: actual usage is below the reservation.
    guard.check_llm("r", 10)
    assert guard.snapshot("r")["reserved"] == 1_000
    guard.record_llm_usage("r", {"total_tokens": 100})

    snapshot = guard.snapshot("r")
    assert snapshot["consumed"] == 100
    assert snapshot["reserved"] == 0
    assert snapshot["remaining"] == 9_900

    # Multi-refund and supplement: two reservations, each actual > reservation.
    guard.check_llm("r", 10)
    guard.check_llm("r", 10)
    assert guard.snapshot("r")["reserved"] == 2_000

    guard.record_llm_usage("r", {"input_tokens": 1_000, "output_tokens": 500})
    guard.record_llm_usage("r", {"total_tokens": 1_500})

    snapshot = guard.snapshot("r")
    assert snapshot["consumed"] == 3_100
    assert snapshot["reserved"] == 0
    assert snapshot["remaining"] == 6_900

    # A usage record without an outstanding reservation is a supplement.
    guard.record_llm_usage("r", {"total_tokens": 50})
    snapshot = guard.snapshot("r")
    assert snapshot["consumed"] == 3_150
    assert snapshot["remaining"] == 6_850


def test_snapshot_reports_budget() -> None:
    clock = FakeClock()
    guard = BudgetGuard(
        BudgetConfig(
            max_tokens=1_000,
            max_wall_time_sec=100.0,
            max_tool_calls=4,
            reserve_tokens_per_llm=100,
        ),
        clock=clock,
    )

    guard.check_llm("r", 25)
    guard.check_tool("r", "echo", {"a": 1})
    clock.advance(12.5)

    snapshot = guard.snapshot("r")
    assert snapshot["run_id"] == "r"
    assert snapshot["max_tokens"] == 1_000
    assert snapshot["consumed"] == 0
    assert snapshot["reserved"] == 100
    assert snapshot["remaining"] == 900
    assert snapshot["tool_calls"] == 1
    assert snapshot["tool_calls_remaining"] == 3
    assert snapshot["elapsed_sec"] == pytest.approx(12.5)
    assert snapshot["wall_time_remaining"] == pytest.approx(87.5)


# -- runtime integration ---------------------------------------------------


@pytest.mark.asyncio
async def test_loop_detected_after_three_similar_calls(
    store: SQLiteStateStore, tmp_path
) -> None:
    workspace = ProbeWorkspace(tmp_path / "loop-ws")
    tools = FakeTools()
    llm = ScriptedLLM(
        [
            LLMResponse(
                tool_calls=[tool_call(f"c{i}", x=1)],
                usage={"total_tokens": 5},
            )
            for i in range(4)
        ]
    )
    runtime = make_runtime(
        store,
        llm,
        tools,
        workspace=workspace,
        budget=BudgetConfig(max_consecutive_same_tool=3),
    )

    result = await runtime.start(
        {"goal": "loop"}, RuntimeConfig(max_steps=10)
    )

    assert result.status == RunState.WAITING_APPROVAL
    assert result.error_code == "loop_detected"
    assert result.tool_calls == 3
    assert tools.executions == ["echo", "echo", "echo"]
    assert [
        event["payload"]["step_id"]
        for event in events_of(store, result.run_id, "TOOL_REQUEST")
    ] == ["c0", "c1", "c2"]
    assert not [
        event
        for event in events_of(store, result.run_id, "TOOL_REQUEST")
        if event["payload"]["step_id"] == "c3"
    ]

    exceeded = events_of(store, result.run_id, "BUDGET_EXCEEDED")
    assert len(exceeded) == 1
    assert exceeded[0]["payload"]["code"] == "loop_detected"
    assert exceeded[0]["payload"]["reason"]
    # Admission now happens while still PLANNING, before the EXECUTING_TOOL
    # snapshot (which also prevents a dangling assistant call on crash).
    assert exceeded[0]["payload"]["previous_state"] == RunState.PLANNING.value

    assert await runtime.status(result.run_id) == RunState.WAITING_APPROVAL
    snapshot = store.load_latest_snapshot(result.run_id)
    assert snapshot["state"] == RunState.WAITING_APPROVAL.value
    assert snapshot["tool_calls"] == 3

    # The suspension is persisted, not just in-memory: a fresh runtime reads it.
    fresh = make_runtime(store, ScriptedLLM([]), FakeTools())
    assert await fresh.status(result.run_id) == RunState.WAITING_APPROVAL
    assert_workspace_intact(workspace)


@pytest.mark.asyncio
async def test_token_budget_suspends_gracefully(
    store: SQLiteStateStore, tmp_path
) -> None:
    workspace = ProbeWorkspace(tmp_path / "token-ws")
    tools = FakeTools()
    llm = ScriptedLLM(
        [
            LLMResponse(
                tool_calls=[tool_call("c0", i=0)],
                usage={"total_tokens": 5},
            ),
            LLMResponse(content="must not be reached"),
        ]
    )
    runtime = make_runtime(
        store,
        llm,
        tools,
        workspace=workspace,
        budget=BudgetConfig(max_tokens=1_000, reserve_tokens_per_llm=1_000),
    )

    result = await runtime.start(
        {"goal": "tokens"}, RuntimeConfig(max_steps=10)
    )

    assert result.status == RunState.WAITING_APPROVAL
    assert result.error_code == "budget_exceeded"
    assert result.tool_calls == 1
    assert result.total_tokens == 5
    # The second LLM call was blocked before it happened.
    assert len(events_of(store, result.run_id, "LLM_RESPONSE")) == 1
    assert len(events_of(store, result.run_id, "TOOL_RESULT")) == 1

    exceeded = events_of(store, result.run_id, "BUDGET_EXCEEDED")
    assert len(exceeded) == 1
    assert exceeded[0]["payload"]["code"] == "budget_exceeded"
    assert "token" in exceeded[0]["payload"]["reason"].lower()

    assert await runtime.status(result.run_id) == RunState.WAITING_APPROVAL
    assert (
        store.load_latest_snapshot(result.run_id)["state"]
        == RunState.WAITING_APPROVAL.value
    )
    assert [
        row["run_id"] for row in store.list_runs(status=RunState.WAITING_APPROVAL.value)
    ] == [result.run_id]
    assert_workspace_intact(workspace)


@pytest.mark.asyncio
async def test_wall_clock_budget_uses_injected_clock(
    store: SQLiteStateStore,
) -> None:
    clock = FakeClock()
    guard = BudgetGuard(
        BudgetConfig(max_wall_time_sec=10.0), clock=clock
    )
    # No real waiting: the LLM boundary fake advances the injected clock past
    # the limit, and the very next loop check suspends the run.
    tools = FakeTools()
    runtime = make_runtime(
        store,
        AdvancingLLM(
            [LLMResponse(tool_calls=[tool_call("c0")])], clock, 11.0
        ),
        tools,
        budget=guard,
    )

    result = await runtime.start({"goal": "wall clock"}, run_id="run-wall")

    assert result.status == RunState.WAITING_APPROVAL
    assert result.error_code == "budget_exceeded"
    assert tools.executions == []
    assert events_of(store, "run-wall", "LLM_REQUEST")
    exceeded = events_of(store, "run-wall", "BUDGET_EXCEEDED")
    assert len(exceeded) == 1
    assert exceeded[0]["payload"]["code"] == "budget_exceeded"
    assert "wall" in exceeded[0]["payload"]["reason"].lower()
    assert exceeded[0]["payload"]["detail"]["budget"] == "wall_clock"
    assert guard.snapshot("run-wall")["elapsed_sec"] == pytest.approx(11.0)


@pytest.mark.asyncio
async def test_wall_clock_is_per_run_on_reused_runtime(
    store: SQLiteStateStore,
) -> None:
    clock = FakeClock()
    guard = BudgetGuard(
        BudgetConfig(max_wall_time_sec=10.0), clock=clock
    )
    llm = ControlledLLM(
        [
            LLMResponse(content="first done"),
            LLMResponse(tool_calls=[tool_call("c0")]),
            LLMResponse(content="must not be reached"),
        ],
        clock,
    )
    runtime = make_runtime(store, llm, FakeTools(), budget=guard)

    first = await runtime.start({"goal": "first"}, run_id="run-wall-one")
    assert first.status == RunState.COMPLETED
    assert guard.snapshot("run-wall-one")["elapsed_sec"] == pytest.approx(0.0)

    # A long gap between runs must not be charged to the second run.
    clock.advance(100.0)
    llm.advance_next = 11.0
    second = await runtime.start({"goal": "second"}, run_id="run-wall-two")

    assert second.status == RunState.WAITING_APPROVAL
    assert second.error_code == "budget_exceeded"
    # The second run's first check happened at its own start (elapsed 0), and
    # only the in-run advance pushed it over the limit.
    assert guard.snapshot("run-wall-two")["elapsed_sec"] == pytest.approx(11.0)
    exceeded = events_of(store, "run-wall-two", "BUDGET_EXCEEDED")
    assert exceeded[0]["payload"]["detail"]["elapsed_sec"] == pytest.approx(11.0)
    assert len(events_of(store, "run-wall-two", "LLM_REQUEST")) == 1


@pytest.mark.asyncio
async def test_tool_call_budget_blocks_51st_call(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-tool-budget"
    guard = BudgetGuard(
        BudgetConfig(max_tool_calls=50, max_consecutive_same_tool=1_000),
        clock=lambda: 0.0,
    )
    for index in range(50):
        guard.check_tool(run_id, "warmup", {"i": index})
    assert guard.snapshot(run_id)["tool_calls"] == 50

    tools = FakeTools()
    runtime = make_runtime(
        store,
        ScriptedLLM(
            [
                LLMResponse(tool_calls=[tool_call("c51", i=50)]),
                LLMResponse(content="must not be reached"),
            ]
        ),
        tools,
        budget=guard,
    )

    result = await runtime.start(
        {"goal": "51 tools"}, RuntimeConfig(max_steps=5), run_id=run_id
    )

    assert result.status == RunState.WAITING_APPROVAL
    assert result.error_code == "budget_exceeded"
    assert result.tool_calls == 0
    assert tools.executions == []
    assert events_of(store, run_id, "TOOL_REQUEST") == []
    results = events_of(store, run_id, "TOOL_RESULT")
    assert len(results) == 1
    assert results[0]["payload"]["step_id"] == "c51"
    assert results[0]["payload"]["suspended"] is True
    assert results[0]["payload"]["error_code"] == "budget_exceeded"

    exceeded = events_of(store, run_id, "BUDGET_EXCEEDED")
    assert len(exceeded) == 1
    assert exceeded[0]["payload"]["code"] == "budget_exceeded"
    assert "tool" in exceeded[0]["payload"]["reason"].lower()
    assert guard.snapshot(run_id)["tool_calls"] == 50


@pytest.mark.asyncio
async def test_budget_reserved_event_is_persisted(
    store: SQLiteStateStore,
) -> None:
    guard = BudgetGuard(BudgetConfig(), clock=lambda: 0.0)
    runtime = make_runtime(
        store,
        ScriptedLLM(
            [LLMResponse(content="done", usage={"total_tokens": 7})]
        ),
        FakeTools(),
        budget=guard,
    )

    result = await runtime.start({"goal": "reserve"}, run_id="run-reserved")

    assert result.status == RunState.COMPLETED
    events = store.load_events("run-reserved")
    types = [event["type"] for event in events]
    assert types.count("BUDGET_RESERVED") == 1
    index = types.index("BUDGET_RESERVED")
    assert types[index + 1] == "LLM_REQUEST"
    payload = events[index]["payload"]
    assert payload["reserved"] == 4_096
    assert payload["consumed"] == 0
    assert payload["remaining"] == 60_000 - 4_096
    assert payload["estimated_tokens"] >= 1
    completed = store.load_latest_snapshot("run-reserved")
    assert completed["budget"]["consumed"] == 7
    assert completed["budget"]["reserved"] == 0


@pytest.mark.asyncio
async def test_runtime_honors_config_budget_when_constructor_budget_absent(
    store: SQLiteStateStore,
) -> None:
    runtime = make_runtime(
        store,
        ScriptedLLM([LLMResponse(content="must not be reached")]),
        FakeTools(),
    )

    result = await runtime.start(
        {"goal": "config budget"},
        RuntimeConfig(
            budget={"max_tokens": 100, "reserve_tokens_per_llm": 101}
        ),
        run_id="run-config-budget",
    )

    assert result.status == RunState.WAITING_APPROVAL
    assert result.error_code == "budget_exceeded"
    assert events_of(store, "run-config-budget", "LLM_REQUEST") == []

    # A later run without a config budget must not inherit the earlier guard.
    runtime.llm = ScriptedLLM([LLMResponse(content="done")])
    second = await runtime.start({"goal": "no budget"}, run_id="run-no-budget")
    assert second.status == RunState.COMPLETED


@pytest.mark.asyncio
async def test_pause_releases_llm_reservation(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-pause-budget"
    guard = BudgetGuard(BudgetConfig(), clock=lambda: 0.0)
    llm = GatedLLM(LLMResponse(content="unused"))
    runtime = make_runtime(store, llm, FakeTools(), budget=guard)
    task = asyncio.create_task(
        runtime.start({"goal": "pause after reserve"}, run_id=run_id)
    )

    await wait_for(llm.started.is_set)
    assert guard.snapshot(run_id)["reserved"] == 4_096

    await runtime.pause(run_id)
    # pause refunds immediately, before the abandoned response unwinds.
    assert guard.snapshot(run_id)["reserved"] == 0

    llm.gate.set()
    result = await task
    assert result.status == RunState.INTERRUPTED
    assert guard.snapshot(run_id)["reserved"] == 0

    fresh_guard = BudgetGuard(BudgetConfig(), clock=lambda: 0.0)
    fresh = make_runtime(
        store,
        ScriptedLLM(
            [LLMResponse(content="done", usage={"total_tokens": 1})]
        ),
        FakeTools(),
        budget=fresh_guard,
    )
    resumed = await fresh.resume(run_id)

    assert resumed.status == RunState.COMPLETED
    assert fresh_guard.snapshot(run_id)["reserved"] == 0
    assert fresh_guard.snapshot(run_id)["consumed"] == 1


@pytest.mark.asyncio
async def test_cancel_releases_llm_reservation(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-cancel-budget"
    guard = BudgetGuard(BudgetConfig(), clock=lambda: 0.0)
    llm = GatedLLM(LLMResponse(content="unused"))
    runtime = make_runtime(store, llm, FakeTools(), budget=guard)
    task = asyncio.create_task(
        runtime.start({"goal": "cancel after reserve"}, run_id=run_id)
    )

    await wait_for(llm.started.is_set)
    assert guard.snapshot(run_id)["reserved"] == 4_096

    await runtime.cancel(run_id)
    assert guard.snapshot(run_id)["reserved"] == 0

    llm.gate.set()
    result = await task
    assert result.status == RunState.FAILED
    assert result.error_code == "cancelled"
    assert guard.snapshot(run_id)["reserved"] == 0


@pytest.mark.asyncio
async def test_llm_error_releases_llm_reservation(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-error-budget"
    guard = BudgetGuard(BudgetConfig(), clock=lambda: 0.0)
    runtime = make_runtime(
        store,
        ScriptedLLM([], fail_with=RuntimeError("provider exploded")),
        FakeTools(),
        budget=guard,
    )

    result = await runtime.start({"goal": "llm error"}, run_id=run_id)

    assert result.status == RunState.FAILED
    assert result.error_code == "runtime_error"
    assert guard.snapshot(run_id)["reserved"] == 0


@pytest.mark.asyncio
async def test_resume_rehydrates_token_budget(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-resume-token"
    config = BudgetConfig(max_tokens=1_000, reserve_tokens_per_llm=1_000)
    guard = BudgetGuard(config, clock=lambda: 0.0)
    runtime = make_runtime(
        store,
        ScriptedLLM(
            [
                LLMResponse(
                    tool_calls=[tool_call("c0", i=0)],
                    usage={"total_tokens": 5},
                ),
                LLMResponse(content="must not be reached"),
            ]
        ),
        FakeTools(),
        budget=guard,
    )

    first = await runtime.start(
        {"goal": "tokens"}, RuntimeConfig(max_steps=10), run_id=run_id
    )
    assert first.status == RunState.WAITING_APPROVAL
    assert len(events_of(store, run_id, "BUDGET_EXCEEDED")) == 1
    snapshot = store.load_latest_snapshot(run_id)
    assert snapshot["budget"]["consumed"] == 5
    assert snapshot["budget"]["tool_calls"] == 1
    assert snapshot["budget_started_at"] is not None

    fresh_guard = BudgetGuard(config, clock=lambda: 0.0)
    fresh = make_runtime(
        store,
        ScriptedLLM([LLMResponse(content="must not be reached")]),
        FakeTools(),
        budget=fresh_guard,
    )
    resumed = await fresh.resume(run_id)

    assert resumed.status == RunState.WAITING_APPROVAL
    assert resumed.error_code == "budget_exceeded"
    rehydrated = fresh_guard.snapshot(run_id)
    assert rehydrated["consumed"] == 5
    assert rehydrated["reserved"] == 0
    assert rehydrated["tool_calls"] == 1
    # The exhausted cap is still enforced and the LLM was not called again.
    assert len(events_of(store, run_id, "LLM_REQUEST")) == 1
    # Repeated resume is idempotent: no duplicate BUDGET_EXCEEDED.
    again = await fresh.resume(run_id)
    assert again.status == RunState.WAITING_APPROVAL
    assert len(events_of(store, run_id, "BUDGET_EXCEEDED")) == 1


@pytest.mark.asyncio
async def test_resume_rehydrates_tool_call_budget(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-resume-tools"
    config = BudgetConfig(max_tool_calls=50, max_consecutive_same_tool=1_000)
    guard = BudgetGuard(config, clock=lambda: 0.0)
    for index in range(50):
        guard.check_tool(run_id, "warmup", {"i": index})
    tools = FakeTools()
    runtime = make_runtime(
        store,
        ScriptedLLM(
            [
                LLMResponse(tool_calls=[tool_call("c51")]),
                LLMResponse(content="must not be reached"),
            ]
        ),
        tools,
        budget=guard,
    )

    first = await runtime.start(
        {"goal": "tools"}, RuntimeConfig(max_steps=5), run_id=run_id
    )
    assert first.status == RunState.WAITING_APPROVAL
    assert tools.executions == []
    assert len(events_of(store, run_id, "BUDGET_EXCEEDED")) == 1

    fresh_guard = BudgetGuard(config, clock=lambda: 0.0)
    fresh_tools = FakeTools()
    fresh = make_runtime(
        store,
        ScriptedLLM(
            [
                LLMResponse(tool_calls=[tool_call("c52")]),
                LLMResponse(content="must not be reached"),
            ]
        ),
        fresh_tools,
        budget=fresh_guard,
    )
    resumed = await fresh.resume(run_id)

    assert resumed.status == RunState.WAITING_APPROVAL
    assert resumed.error_code == "budget_exceeded"
    assert fresh_tools.executions == []
    assert fresh_guard.snapshot(run_id)["tool_calls"] == 50
    assert len(events_of(store, run_id, "BUDGET_EXCEEDED")) == 1


@pytest.mark.asyncio
async def test_suspension_keeps_tool_history_balanced(
    store: SQLiteStateStore, tmp_path
) -> None:
    run_id = "run-balanced"
    workspace = ProbeWorkspace(tmp_path / "balanced-ws")
    guard = BudgetGuard(
        BudgetConfig(max_consecutive_same_tool=3), clock=lambda: 0.0
    )
    llm = ScriptedLLM(
        [
            LLMResponse(tool_calls=[tool_call(f"c{i}", x=1)])
            for i in range(4)
        ]
    )
    runtime = make_runtime(
        store, llm, FakeTools(), workspace=workspace, budget=guard
    )

    result = await runtime.start(
        {"goal": "balanced"}, RuntimeConfig(max_steps=10), run_id=run_id
    )

    assert result.status == RunState.WAITING_APPROVAL
    snapshot = store.load_latest_snapshot(run_id)
    assert_tool_history_balanced(snapshot["messages"])
    synthetic = [
        event
        for event in events_of(store, run_id, "TOOL_RESULT")
        if event["payload"].get("suspended")
    ]
    assert len(synthetic) == 1
    payload = synthetic[0]["payload"]
    assert payload["step_id"] == "c3"
    assert payload["ok"] is False
    assert payload["error_code"] == "loop_detected"
    assert "c3" in [
        message["tool_call_id"]
        for message in snapshot["messages"]
        if message.get("role") == "tool"
    ]

    # Resume: the next planning call must see the same balanced history.
    fresh_llm = RecordingLLM([LLMResponse(content="done")])
    fresh = make_runtime(
        store,
        fresh_llm,
        FakeTools(),
        workspace=workspace,
        budget=BudgetGuard(BudgetConfig(), clock=lambda: 0.0),
    )
    resumed = await fresh.resume(run_id)

    assert resumed.status == RunState.COMPLETED
    assert fresh_llm.seen
    assert_tool_history_balanced(fresh_llm.seen[0])
    assert_tool_history_balanced(
        store.load_latest_snapshot(run_id)["messages"]
    )
    assert_workspace_intact(workspace)


@pytest.mark.asyncio
async def test_concurrent_cancel_wins_over_budget_suspension(
    tmp_path,
) -> None:
    store = SlowBudgetExceededStore(tmp_path / "slow-budget.db")
    try:
        run_id = "run-budget-cancel-race"
        guard = BudgetGuard(
            BudgetConfig(max_tokens=100, reserve_tokens_per_llm=101),
            clock=lambda: 0.0,
        )
        runtime = make_runtime(
            store,
            ScriptedLLM([LLMResponse(content="must not be reached")]),
            FakeTools(),
            budget=guard,
        )
        task = asyncio.create_task(
            runtime.start({"goal": "race"}, run_id=run_id)
        )

        await wait_for(store.entered.is_set)
        cancel_task = asyncio.create_task(runtime.cancel(run_id))
        await asyncio.sleep(0)  # let cancel queue on the run lock
        store.release.set()

        await cancel_task
        result = await task

        assert result.status == RunState.FAILED
        assert result.error_code == "cancelled"
        assert await runtime.status(run_id) == RunState.FAILED
        events = store.load_events(run_id)
        assert events[-1]["type"] == "RUN_FINISHED"
        assert events[-1]["payload"]["status"] == RunState.FAILED.value
        assert events[-1]["payload"]["error_code"] == "cancelled"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_resume_reconciles_paused_tool_count_from_events(
    store: SQLiteStateStore,
) -> None:
    """A pause after admission but before TOOL_RESULT must survive resume."""
    run_id = "run-pause-tool-count"
    guard = BudgetGuard(BudgetConfig(), clock=lambda: 0.0)
    tools = GatedTools()
    llm = ScriptedLLM([LLMResponse(tool_calls=[tool_call("c0")])])
    runtime = make_runtime(store, llm, tools, budget=guard)
    task = asyncio.create_task(
        runtime.start({"goal": "pause in tool"}, run_id=run_id)
    )

    await wait_for(tools.started.is_set)
    await runtime.pause(run_id)
    tools.gate.set()
    paused = await task

    assert paused.status == RunState.INTERRUPTED
    snapshot = store.load_latest_snapshot(run_id)
    # Admission happens while PLANNING, so the EXECUTING_TOOL snapshot already
    # includes the admitted call.
    assert snapshot["budget"]["tool_calls"] == 1
    assert len(events_of(store, run_id, "TOOL_REQUEST")) == 1
    assert events_of(store, run_id, "TOOL_RESULT") == []

    fresh_guard = BudgetGuard(BudgetConfig(), clock=lambda: 0.0)
    fresh = make_runtime(
        store,
        ScriptedLLM([LLMResponse(content="done")]),
        FakeTools(),
        budget=fresh_guard,
    )
    resumed = await fresh.resume(run_id)

    assert resumed.status == RunState.COMPLETED
    # The replay projection (interrupted TOOL_REQUEST) counts one admitted
    # call even though the snapshot still says zero.
    assert fresh_guard.snapshot(run_id)["tool_calls"] == 1


@pytest.mark.asyncio
async def test_resume_reconciles_consumed_tokens_from_replay(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-pause-consumed"
    seed_paused_after_llm_response(store, run_id, usage_tokens=100)

    snapshot = store.load_latest_snapshot(run_id)
    assert snapshot["budget"]["consumed"] == 0
    events = events_of(store, run_id, "LLM_RESPONSE")
    assert events[0]["payload"]["usage"]["total_tokens"] == 100

    fresh_guard = BudgetGuard(BudgetConfig(), clock=lambda: 0.0)
    fresh = make_runtime(
        store,
        ScriptedLLM([LLMResponse(content="done")]),
        FakeTools(),
        budget=fresh_guard,
    )
    resumed = await fresh.resume(run_id)

    assert resumed.status == RunState.COMPLETED
    assert resumed.total_tokens == 100
    # Snapshot lag (0) is reconciled against the replayed usage (100).
    assert fresh_guard.snapshot(run_id)["consumed"] == 100
    assert fresh_guard.snapshot(run_id)["reserved"] == 0


@pytest.mark.asyncio
async def test_cancelled_start_task_releases_llm_reservation(
    store: SQLiteStateStore,
) -> None:
    """Cancelling the enclosing task must release via the finally path."""
    run_id = "run-task-cancel"
    guard = BudgetGuard(BudgetConfig(), clock=lambda: 0.0)
    llm = GatedLLM(LLMResponse(content="unused"))
    runtime = make_runtime(store, llm, FakeTools(), budget=guard)
    task = asyncio.create_task(
        runtime.start({"goal": "task cancelled"}, run_id=run_id)
    )

    await wait_for(llm.started.is_set)
    assert guard.snapshot(run_id)["reserved"] == 4_096

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # No _fail/_RunCancelled handler ran; only the start() finally path did.
    assert guard.snapshot(run_id)["reserved"] == 0
