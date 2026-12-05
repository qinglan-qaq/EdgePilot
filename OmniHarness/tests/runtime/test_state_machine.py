"""HarnessRuntime five-step event-sourced loop (spec §8.1, §8.2, §8.8).

These tests drive the public ``HarnessRuntime`` seam with boundary fakes only
(``ScriptedLLM``/``FakeTools``/``FakeWorkspace``) and inspect the persisted
event stream and snapshots through ``StateStore``.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from runtime.engine import HarnessRuntime
from runtime.models import (
    HarnessError,
    LLMResponse,
    RunState,
    RuntimeConfig,
    ToolSpec,
)
from runtime.state_store import SQLiteStateStore
from tests.runtime.support import (
    FakeTools,
    FakeWorkspace,
    RecordingBudget,
    RecordingCompactor,
    ScriptedLLM,
)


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


def tool_call(call_id: str, name: str = "echo", **arguments) -> dict:
    return {"id": call_id, "name": name, "arguments": arguments}


@pytest.mark.asyncio
async def test_completes_five_step_task(store: SQLiteStateStore) -> None:
    responses = [
        LLMResponse(
            tool_calls=[tool_call(f"c{i}", i=i)],
            usage={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
        )
        for i in range(5)
    ] + [LLMResponse(content="done", usage={"total_tokens": 5})]
    llm = ScriptedLLM(responses)
    tools = FakeTools()
    runtime = make_runtime(store, llm, tools)

    result = await runtime.start({"goal": "five steps"})

    assert result.status == RunState.COMPLETED
    assert result.final_output == "done"
    assert result.tool_calls == 5
    assert result.total_tokens == 30  # six responses, five tokens each
    assert tools.calls == ["echo"] * 5
    assert await runtime.status(result.run_id) == RunState.COMPLETED

    events = store.load_events(result.run_id)
    assert sum(1 for event in events if event["type"] == "TOOL_RESULT") == 5
    assert events[-1]["type"] == "RUN_FINISHED"
    assert events[-1]["payload"]["status"] == "COMPLETED"

    # The assistant tool_call and tool result are fed back to the next LLM.
    second_call = llm.calls[1]
    assistant = next(message for message in second_call if message["role"] == "assistant")
    tool_message = next(message for message in second_call if message["role"] == "tool")
    assert assistant["tool_calls"][0]["id"] == "c0"
    assert assistant["tool_calls"][0]["function"]["name"] == "echo"
    assert tool_message["tool_call_id"] == "c0"
    assert "echo" in tool_message["content"]
    assert len(llm.calls) == 6


@pytest.mark.asyncio
async def test_missing_tool_call_id_gets_generated_step_id(
    store: SQLiteStateStore,
) -> None:
    llm = ScriptedLLM(
        [
            LLMResponse(tool_calls=[{"name": "echo", "arguments": {"i": 0}}]),
            LLMResponse(content="done"),
        ]
    )
    tools = FakeTools()
    runtime = make_runtime(store, llm, tools)

    result = await runtime.start({"goal": "no call id"})

    expected = f"{result.run_id}:1"
    events = store.load_events(result.run_id)
    request = next(event for event in events if event["type"] == "TOOL_REQUEST")
    assert request["payload"]["step_id"] == expected
    assert tools.ctxs[0]["step_id"] == expected
    tool_message = next(
        message for message in llm.calls[1] if message["role"] == "tool"
    )
    assert tool_message["tool_call_id"] == expected


@pytest.mark.asyncio
async def test_event_order_state_transitions_and_snapshots(
    store: SQLiteStateStore, tmp_path
) -> None:
    responses = [
        LLMResponse(
            tool_calls=[tool_call("c0", i=0)],
            usage={"total_tokens": 5},
        ),
        LLMResponse(
            tool_calls=[tool_call("c1", i=1)],
            usage={"total_tokens": 5},
        ),
        LLMResponse(content="done", usage={"total_tokens": 5}),
    ]
    runtime = make_runtime(store, ScriptedLLM(responses), FakeTools())

    result = await runtime.start({"goal": "order"}, RuntimeConfig(max_steps=10))
    events = store.load_events(result.run_id)

    assert [event["type"] for event in events] == [
        "RUN_CREATED",
        "STATE_CHANGED",
        "LLM_REQUEST",
        "LLM_RESPONSE",
        "STATE_CHANGED",
        "TOOL_REQUEST",
        "TOOL_RESULT",
        "STATE_CHANGED",
        "STATE_CHANGED",
        "LLM_REQUEST",
        "LLM_RESPONSE",
        "STATE_CHANGED",
        "TOOL_REQUEST",
        "TOOL_RESULT",
        "STATE_CHANGED",
        "STATE_CHANGED",
        "LLM_REQUEST",
        "LLM_RESPONSE",
        "STATE_CHANGED",
        "RUN_FINISHED",
    ]
    assert [event["seq"] for event in events] == list(range(1, 21))
    transitions = [
        event["payload"]["to"]
        for event in events
        if event["type"] == "STATE_CHANGED"
    ]
    assert transitions == [
        "PLANNING",
        "EXECUTING_TOOL",
        "OBSERVING",
        "PLANNING",
        "EXECUTING_TOOL",
        "OBSERVING",
        "PLANNING",
        "COMPLETED",
    ]
    assert events[0]["payload"]["task"] == {"goal": "order"}
    assert events[0]["payload"]["config"]["max_steps"] == 10
    assert events[5]["payload"] == {
        "step_id": "c0",
        "name": "echo",
        "arguments": {"i": 0},
    }
    assert events[6]["payload"]["step_id"] == "c0"
    assert events[6]["payload"]["ok"] is True

    raw = sqlite3.connect(tmp_path / "state.db")
    try:
        rows = raw.execute(
            "SELECT seq, state_json FROM run_snapshots WHERE run_id = ? ORDER BY seq",
            (result.run_id,),
        ).fetchall()
    finally:
        raw.close()

    snapshot_seqs = {row[0] for row in rows}
    # Every state transition yields a snapshot; seq 20 also hits the default
    # every-20-events snapshot cadence.
    assert {2, 5, 8, 9, 12, 15, 16, 19, 20} <= snapshot_seqs
    assert 3 not in snapshot_seqs
    assert 4 not in snapshot_seqs

    latest = json.loads(rows[-1][1])
    assert latest["state"] == "COMPLETED"
    assert latest["status"] == "COMPLETED"
    assert latest["tool_calls"] == 2
    assert latest["tokens"] == 15
    assert latest["config"]["max_steps"] == 10
    assert [message["role"] for message in latest["messages"]] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
    ]


@pytest.mark.asyncio
async def test_no_tool_calls_completes_immediately(store: SQLiteStateStore) -> None:
    runtime = make_runtime(
        store,
        ScriptedLLM([LLMResponse(content="answer")]),
        FakeTools(),
    )

    result = await runtime.start({"goal": "no tools"})

    assert result.status == RunState.COMPLETED
    assert result.final_output == "answer"
    assert result.tool_calls == 0
    events = store.load_events(result.run_id)
    assert [event["type"] for event in events] == [
        "RUN_CREATED",
        "STATE_CHANGED",
        "LLM_REQUEST",
        "LLM_RESPONSE",
        "STATE_CHANGED",
        "RUN_FINISHED",
    ]
    assert [event["payload"]["to"] for event in events if event["type"] == "STATE_CHANGED"] == [
        "PLANNING",
        "COMPLETED",
    ]


@pytest.mark.asyncio
async def test_max_steps_fails_with_stable_error(store: SQLiteStateStore) -> None:
    responses = [
        LLMResponse(tool_calls=[tool_call(f"c{i}", i=i)], usage={"total_tokens": 5})
        for i in range(3)
    ]
    tools = FakeTools()
    runtime = make_runtime(store, ScriptedLLM(responses), tools)

    result = await runtime.start({"goal": "never ends"}, RuntimeConfig(max_steps=2))

    assert result.status == RunState.FAILED
    assert result.error_code == "max_steps"
    assert result.tool_calls == 2
    assert tools.calls == ["echo", "echo"]
    assert await runtime.status(result.run_id) == RunState.FAILED
    events = store.load_events(result.run_id)
    assert events[-1]["type"] == "RUN_FINISHED"
    assert events[-1]["payload"] == {"status": "FAILED", "error_code": "max_steps"}
    assert [event["payload"]["to"] for event in events if event["type"] == "STATE_CHANGED"][-1] == "FAILED"


@pytest.mark.asyncio
async def test_tool_exception_fails_without_crashing(store: SQLiteStateStore) -> None:
    tools = FakeTools(fail_with=HarnessError("tool_failed", "boom", retryable=True))
    runtime = make_runtime(
        store,
        ScriptedLLM([LLMResponse(tool_calls=[tool_call("c0")])]),
        tools,
    )

    result = await runtime.start({"goal": "tool explodes"})

    assert result.status == RunState.FAILED
    assert result.error_code == "tool_failed"
    assert result.tool_calls == 0
    assert await runtime.status(result.run_id) == RunState.FAILED
    events = store.load_events(result.run_id)
    assert events[-1]["type"] == "RUN_FINISHED"
    assert events[-1]["payload"]["status"] == "FAILED"
    assert events[-1]["payload"]["error_code"] == "tool_failed"
    assert not [event for event in events if event["type"] == "TOOL_RESULT"]
    assert [event["payload"]["to"] for event in events if event["type"] == "STATE_CHANGED"][-1] == "FAILED"


@pytest.mark.asyncio
async def test_unexpected_exception_maps_to_runtime_error(store: SQLiteStateStore) -> None:
    runtime = make_runtime(
        store,
        ScriptedLLM([], fail_with=ValueError("bad provider payload")),
        FakeTools(),
    )

    result = await runtime.start({"goal": "llm explodes"})

    assert result.status == RunState.FAILED
    assert result.error_code == "runtime_error"
    assert await runtime.status(result.run_id) == RunState.FAILED


@pytest.mark.asyncio
async def test_status_reads_persisted_run_from_new_runtime(
    store: SQLiteStateStore, tmp_path
) -> None:
    llm = ScriptedLLM([LLMResponse(content="done")])
    runtime = make_runtime(store, llm, FakeTools())
    result = await runtime.start({"goal": "persist"}, run_id="run-persisted")
    assert result.run_id == "run-persisted"
    assert result.status == RunState.COMPLETED

    store.close()
    reopened = SQLiteStateStore(tmp_path / "state.db")
    try:
        fresh = make_runtime(reopened, ScriptedLLM([]), FakeTools())
        assert await fresh.status("run-persisted") == RunState.COMPLETED
        assert await fresh.status("never-seen") == RunState.INIT
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_compactor_budget_and_checkpoint_seams(
    store: SQLiteStateStore, tmp_path
) -> None:
    responses = [
        LLMResponse(tool_calls=[tool_call("c0")], usage={"total_tokens": 5}),
        LLMResponse(content="done", usage={"total_tokens": 5}),
    ]
    llm = ScriptedLLM(responses)
    tools = FakeTools(specs=[ToolSpec(name="echo", side_effect=True)])
    workspace = FakeWorkspace()
    budget = RecordingBudget()
    compactor = RecordingCompactor()
    runtime = make_runtime(
        store,
        llm,
        tools,
        workspace=workspace,
        budget=budget,
        compactor=compactor,
    )

    result = await runtime.start({"goal": "seams"})

    assert result.status == RunState.COMPLETED
    assert compactor.calls == [
        (result.run_id, 1),
        (result.run_id, 3),
    ]
    assert len(budget.llm_checks) == 2
    assert all(run_id == result.run_id and tokens > 0 for run_id, tokens in budget.llm_checks)
    assert budget.llm_usage == [
        (result.run_id, {"total_tokens": 5}),
        (result.run_id, {"total_tokens": 5}),
    ]
    assert budget.tool_checks == [(result.run_id, "echo", {})]
    assert workspace.checkpoints == ["c0"]
    assert workspace.head == "checkpoint-c0"

    events = store.load_events(result.run_id)
    types = [event["type"] for event in events]
    assert "CONTEXT_COMPACTED" in types
    assert "CHECKPOINT_CREATED" in types
    assert types.index("CHECKPOINT_CREATED") < types.index("TOOL_REQUEST")

    raw = sqlite3.connect(tmp_path / "state.db")
    try:
        commit = raw.execute(
            "SELECT workspace_commit FROM run_snapshots WHERE run_id = ? ORDER BY seq DESC LIMIT 1",
            (result.run_id,),
        ).fetchone()[0]
    finally:
        raw.close()
    assert commit == "checkpoint-c0"
