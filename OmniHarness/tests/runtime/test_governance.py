"""Budget and loop governance (spec §8.5, §8.8).

The guard is exercised directly through its public seam and integrated into the
real ``HarnessRuntime`` over a real ``SQLiteStateStore``.  Only boundary fakes
are used: ``ScriptedLLM``, ``FakeTools``, ``FakeClock`` and a workspace probe
that owns a sentinel file so "workspace not deleted" is observable.  There are
no sleeps: the injected clock advances instantly and the runtime loop is
awaited directly.
"""

from __future__ import annotations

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
    assert exceeded[0]["payload"]["previous_state"] == RunState.EXECUTING_TOOL.value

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
    # The guard starts its wall clock at construction.  No real waiting: the
    # injected clock jumps past the limit before the run begins.
    clock.advance(11.0)

    runtime = make_runtime(
        store,
        ScriptedLLM([LLMResponse(content="must not be reached")]),
        FakeTools(),
        budget=guard,
    )

    result = await runtime.start({"goal": "wall clock"})

    assert result.status == RunState.WAITING_APPROVAL
    assert result.error_code == "budget_exceeded"
    assert result.tool_calls == 0
    assert result.total_tokens == 0
    assert events_of(store, result.run_id, "LLM_REQUEST") == []
    assert events_of(store, result.run_id, "LLM_RESPONSE") == []

    exceeded = events_of(store, result.run_id, "BUDGET_EXCEEDED")
    assert len(exceeded) == 1
    assert exceeded[0]["payload"]["code"] == "budget_exceeded"
    assert "wall" in exceeded[0]["payload"]["reason"].lower()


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
    assert events_of(store, run_id, "TOOL_RESULT") == []

    exceeded = events_of(store, run_id, "BUDGET_EXCEEDED")
    assert len(exceeded) == 1
    assert exceeded[0]["payload"]["code"] == "budget_exceeded"
    assert "tool" in exceeded[0]["payload"]["reason"].lower()
    assert guard.snapshot(run_id)["tool_calls"] == 50
