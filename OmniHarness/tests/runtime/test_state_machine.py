"""HarnessRuntime five-step event-sourced loop (spec §8.1, §8.2, §8.8).

These tests drive the public ``HarnessRuntime`` seam with boundary fakes only
and assert persisted events, snapshots through ``StateStore``, final state and
tool-result contents.  Fake call histories are intentionally not exposed.
"""

from __future__ import annotations

import sqlite3
from copy import deepcopy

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
    FakeTracer,
    FakeWorkspace,
    RecordingBudget,
    RecordingCompactor,
    RecordingStateStore,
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


def event_types(store: SQLiteStateStore, run_id: str) -> list[str]:
    return [event["type"] for event in store.load_events(run_id)]


def transitions(store: SQLiteStateStore, run_id: str) -> list[str]:
    return [
        event["payload"]["to"]
        for event in store.load_events(run_id)
        if event["type"] == "STATE_CHANGED"
    ]


def replay_from_latest_snapshot(store: SQLiteStateStore, run_id: str):
    """Restore the latest snapshot and replay only the settled events after it."""
    snapshot = store.load_latest_snapshot(run_id)
    assert snapshot is not None
    messages = deepcopy(snapshot["messages"])
    tool_calls = int(snapshot["tool_calls"])
    tail = store.load_events(run_id, after_seq=snapshot["snapshot_seq"])
    for event in tail:
        # A settled snapshot is only followed by terminal bookkeeping in these
        # runs; any state-mutating event here means the snapshot was taken too
        # early and is not replayable.
        assert event["type"] == "RUN_FINISHED"
    return messages, tool_calls, snapshot, tail


def logical_message_identities(messages: list[dict]) -> list[tuple]:
    identities = []
    for message in messages:
        if message["role"] == "assistant":
            identities.append(
                (
                    "assistant",
                    tuple(call["id"] for call in message.get("tool_calls", [])),
                )
            )
        elif message["role"] == "tool":
            identities.append(("tool", message["tool_call_id"]))
        else:
            identities.append((message["role"], message["content"]))
    return identities


def logical_message_identities_from_events(events: list[dict]) -> list[tuple]:
    identities = [("user", events[0]["payload"]["task"].get("goal", ""))]
    for event in events:
        if event["type"] == "LLM_RESPONSE" and event["payload"].get("tool_calls"):
            identities.append(
                (
                    "assistant",
                    tuple(
                        call.get("id")
                        for call in event["payload"]["tool_calls"]
                    ),
                )
            )
        elif event["type"] == "TOOL_RESULT":
            identities.append(("tool", event["payload"]["step_id"]))
    return identities


@pytest.mark.asyncio
async def test_completes_five_step_task(store: SQLiteStateStore) -> None:
    responses = [
        LLMResponse(
            tool_calls=[tool_call(f"c{i}", i=i)],
            usage={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
        )
        for i in range(5)
    ] + [LLMResponse(content="done", usage={"total_tokens": 5})]
    runtime = make_runtime(store, ScriptedLLM(responses), FakeTools())

    result = await runtime.start({"goal": "five steps"})

    assert result.status == RunState.COMPLETED
    assert result.final_output == "done"
    assert result.tool_calls == 5
    assert result.total_tokens == 30  # six responses, five tokens each
    assert await runtime.status(result.run_id) == RunState.COMPLETED

    events = store.load_events(result.run_id)
    results = [event for event in events if event["type"] == "TOOL_RESULT"]
    assert len(results) == 5
    assert events[-1]["type"] == "RUN_FINISHED"
    assert events[-1]["payload"]["status"] == "COMPLETED"
    for index, event in enumerate(results):
        payload = event["payload"]
        assert payload["step_id"] == f"c{index}"
        assert payload["result"]["step_id"] == f"c{index}"
        assert payload["result"]["name"] == "echo"
        assert payload["result"]["args"] == {"i": index}
        assert payload["result"]["workspace_id"] == result.run_id
        assert payload["result"]["run_id"] == result.run_id
        assert payload["result"]["trace_id"]

    messages, tool_calls, snapshot, tail = replay_from_latest_snapshot(
        store, result.run_id
    )
    assert [event["type"] for event in tail] == ["RUN_FINISHED"]
    assert tool_calls == 5
    assert snapshot["state"] == "COMPLETED"
    assert snapshot["snapshot_seq"] == events[-2]["seq"]
    assert [message["role"] for message in messages] == ["user"] + [
        role for _ in range(5) for role in ("assistant", "tool")
    ]
    assert [
        message["tool_call_id"] for message in messages if message["role"] == "tool"
    ] == [f"c{i}" for i in range(5)]
    assert [
        call["id"]
        for message in messages
        if message["role"] == "assistant"
        for call in message["tool_calls"]
    ] == [f"c{i}" for i in range(5)]


@pytest.mark.asyncio
async def test_missing_tool_call_id_gets_generated_step_id(
    store: SQLiteStateStore,
) -> None:
    runtime = make_runtime(
        store,
        ScriptedLLM(
            [
                LLMResponse(tool_calls=[{"name": "echo", "arguments": {"i": 0}}]),
                LLMResponse(content="done"),
            ]
        ),
        FakeTools(),
    )

    result = await runtime.start({"goal": "no call id", "workspace_id": "ws-42"})

    expected = f"{result.run_id}:1"
    events = store.load_events(result.run_id)
    request = next(event for event in events if event["type"] == "TOOL_REQUEST")
    assert request["payload"]["step_id"] == expected
    result_event = next(event for event in events if event["type"] == "TOOL_RESULT")
    assert result_event["payload"]["step_id"] == expected
    assert result_event["payload"]["result"]["step_id"] == expected
    assert result_event["payload"]["result"]["workspace_id"] == "ws-42"
    assert result_event["payload"]["result"]["run_id"] == result.run_id

    snapshot = store.load_latest_snapshot(result.run_id)
    tool_message = next(
        message for message in snapshot["messages"] if message["role"] == "tool"
    )
    assert tool_message["tool_call_id"] == expected


@pytest.mark.asyncio
async def test_duplicate_tool_call_ids_are_made_unique(
    store: SQLiteStateStore,
) -> None:
    runtime = make_runtime(
        store,
        ScriptedLLM(
            [
                LLMResponse(
                    tool_calls=[
                        tool_call("dup", i=0),
                        tool_call("dup", i=1),
                    ]
                ),
                LLMResponse(tool_calls=[tool_call("dup", i=2)]),
                LLMResponse(content="done"),
            ]
        ),
        FakeTools(),
    )

    result = await runtime.start({"goal": "duplicate ids"})

    events = store.load_events(result.run_id)
    request_ids = [
        event["payload"]["step_id"]
        for event in events
        if event["type"] == "TOOL_REQUEST"
    ]
    assert request_ids == ["dup", "dup#1", "dup#2"]
    assert result.tool_calls == 3

    snapshot = store.load_latest_snapshot(result.run_id)
    tool_ids = [
        message["tool_call_id"]
        for message in snapshot["messages"]
        if message["role"] == "tool"
    ]
    assert tool_ids == ["dup", "dup#1", "dup#2"]
    assert snapshot["step_ids"] == ["dup", "dup#1", "dup#2"]


@pytest.mark.asyncio
async def test_event_order_state_transitions_and_snapshots(
    store: SQLiteStateStore,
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
    assert transitions(store, result.run_id) == [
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

    messages, tool_calls, snapshot, tail = replay_from_latest_snapshot(
        store, result.run_id
    )
    assert [event["type"] for event in tail] == ["RUN_FINISHED"]
    assert snapshot["snapshot_seq"] == events[-2]["seq"]
    assert snapshot["state"] == "COMPLETED"
    assert snapshot["status"] == "COMPLETED"
    assert snapshot["tool_calls"] == 2
    assert snapshot["tokens"] == 15
    assert snapshot["config"]["max_steps"] == 10
    assert tool_calls == 2
    assert messages == snapshot["messages"]
    assert logical_message_identities(messages) == logical_message_identities_from_events(
        events
    )
    assert tool_calls == sum(
        1 for event in events if event["type"] == "TOOL_RESULT"
    )
    assert [message["role"] for message in messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
    ]


@pytest.mark.asyncio
async def test_snapshots_only_on_transitions_and_all_replay(tmp_path) -> None:
    store = RecordingStateStore(tmp_path / "state.db")
    try:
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
        # If the old mid-event cadence path is ever restored, this forces it to
        # snapshot after LLM_RESPONSE before the assistant message exists.
        runtime.SNAPSHOT_EVERY = 1

        result = await runtime.start({"goal": "transition snapshots"})

        events = store.load_events(result.run_id)
        transition_seqs = [
            event["seq"] for event in events if event["type"] == "STATE_CHANGED"
        ]
        assert [snapshot["seq"] for snapshot in store.snapshots] == transition_seqs
        assert transition_seqs

        expected_identities = logical_message_identities_from_events(events)
        expected_tool_calls = sum(
            1 for event in events if event["type"] == "TOOL_RESULT"
        )
        for snapshot in store.snapshots:
            state = snapshot["state"]
            identities = logical_message_identities(state["messages"])
            tool_calls = int(state["tool_calls"])
            for event in events:
                if event["seq"] <= snapshot["seq"]:
                    continue
                if event["type"] == "LLM_RESPONSE" and event["payload"].get(
                    "tool_calls"
                ):
                    identities.append(
                        (
                            "assistant",
                            tuple(
                                call.get("id")
                                for call in event["payload"]["tool_calls"]
                            ),
                        )
                    )
                elif event["type"] == "TOOL_RESULT":
                    identities.append(("tool", event["payload"]["step_id"]))
                    tool_calls += 1
            assert identities == expected_identities
            assert tool_calls == expected_tool_calls
    finally:
        store.close()


@pytest.mark.asyncio
async def test_tracer_uses_concrete_span_contract(store: SQLiteStateStore) -> None:
    tracer = FakeTracer()
    runtime = make_runtime(
        store,
        ScriptedLLM(
            [
                LLMResponse(tool_calls=[tool_call("c0")]),
                LLMResponse(content="done"),
            ]
        ),
        FakeTools(),
        tracer=tracer,
    )

    result = await runtime.start({"goal": "trace spans"})

    assert result.status == RunState.COMPLETED
    assert {span["type"] for span in tracer.spans} == {"llm", "tool"}
    llm_spans = [span for span in tracer.spans if span["type"] == "llm"]
    tool_spans = [span for span in tracer.spans if span["type"] == "tool"]
    assert [span["input"]["step_id"] for span in llm_spans] == [
        f"{result.run_id}:plan-0",
        f"{result.run_id}:plan-1",
    ]
    assert all(span["input"]["run_id"] == result.run_id for span in tracer.spans)
    assert tool_spans[0]["input"]["step_id"] == "c0"
    assert tool_spans[0]["input"]["tool"] == "echo"


@pytest.mark.asyncio
async def test_multi_tool_single_response_uses_legal_transitions(
    store: SQLiteStateStore,
) -> None:
    runtime = make_runtime(
        store,
        ScriptedLLM(
            [
                LLMResponse(
                    tool_calls=[
                        tool_call("a", i=0),
                        tool_call("b", i=1),
                    ],
                    usage={"total_tokens": 5},
                ),
                LLMResponse(content="done", usage={"total_tokens": 5}),
            ]
        ),
        FakeTools(),
    )

    result = await runtime.start({"goal": "parallel calls"})

    assert result.status == RunState.COMPLETED
    assert result.tool_calls == 2
    assert event_types(store, result.run_id) == [
        "RUN_CREATED",
        "STATE_CHANGED",
        "LLM_REQUEST",
        "LLM_RESPONSE",
        "STATE_CHANGED",
        "TOOL_REQUEST",
        "TOOL_RESULT",
        "STATE_CHANGED",
        "STATE_CHANGED",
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
    assert transitions(store, result.run_id) == [
        "PLANNING",
        "EXECUTING_TOOL",
        "OBSERVING",
        "PLANNING",
        "EXECUTING_TOOL",
        "OBSERVING",
        "PLANNING",
        "COMPLETED",
    ]

    events = store.load_events(result.run_id)
    assert [
        event["payload"]["step_id"]
        for event in events
        if event["type"] == "TOOL_RESULT"
    ] == ["a", "b"]
    snapshot = store.load_latest_snapshot(result.run_id)
    assert snapshot["tool_calls"] == 2
    assert [message["role"] for message in snapshot["messages"]] == [
        "user",
        "assistant",
        "tool",
        "tool",
    ]
    assert [message["tool_call_id"] for message in snapshot["messages"] if message["role"] == "tool"] == [
        "a",
        "b",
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
    assert event_types(store, result.run_id) == [
        "RUN_CREATED",
        "STATE_CHANGED",
        "LLM_REQUEST",
        "LLM_RESPONSE",
        "STATE_CHANGED",
        "RUN_FINISHED",
    ]
    assert transitions(store, result.run_id) == ["PLANNING", "COMPLETED"]
    snapshot = store.load_latest_snapshot(result.run_id)
    assert snapshot["state"] == "COMPLETED"
    assert snapshot["tool_calls"] == 0
    assert [message["role"] for message in snapshot["messages"]] == ["user"]


@pytest.mark.asyncio
async def test_max_steps_fails_with_stable_error(store: SQLiteStateStore) -> None:
    responses = [
        LLMResponse(tool_calls=[tool_call(f"c{i}", i=i)], usage={"total_tokens": 5})
        for i in range(3)
    ]
    runtime = make_runtime(store, ScriptedLLM(responses), FakeTools())

    result = await runtime.start({"goal": "never ends"}, RuntimeConfig(max_steps=2))

    assert result.status == RunState.FAILED
    assert result.error_code == "max_steps"
    assert result.tool_calls == 2
    assert await runtime.status(result.run_id) == RunState.FAILED
    events = store.load_events(result.run_id)
    assert len([event for event in events if event["type"] == "TOOL_RESULT"]) == 2
    assert events[-1]["type"] == "RUN_FINISHED"
    assert events[-1]["payload"] == {"status": "FAILED", "error_code": "max_steps"}
    assert transitions(store, result.run_id)[-1] == "FAILED"
    snapshot = store.load_latest_snapshot(result.run_id)
    assert snapshot["state"] == "FAILED"
    assert snapshot["tool_calls"] == 2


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
    assert transitions(store, result.run_id)[-1] == "FAILED"
    assert store.load_latest_snapshot(result.run_id)["state"] == "FAILED"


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
    assert store.load_events(result.run_id)[-1]["payload"]["error_code"] == "runtime_error"


@pytest.mark.asyncio
async def test_status_reads_persisted_run_from_new_runtime(
    store: SQLiteStateStore, tmp_path
) -> None:
    runtime = make_runtime(store, ScriptedLLM([LLMResponse(content="done")]), FakeTools())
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
async def test_status_propagates_store_errors(store: SQLiteStateStore) -> None:
    store.close()
    runtime = make_runtime(store, ScriptedLLM([]), FakeTools())

    with pytest.raises(sqlite3.ProgrammingError):
        await runtime.status("missing")


@pytest.mark.asyncio
async def test_duplicate_start_with_existing_run_id_is_rejected(
    store: SQLiteStateStore,
) -> None:
    runtime = make_runtime(store, ScriptedLLM([LLMResponse(content="done")]), FakeTools())
    await runtime.start({"goal": "first"}, run_id="run-once")
    before = store.load_events("run-once")

    with pytest.raises(HarnessError) as exc_info:
        await runtime.start({"goal": "second"}, run_id="run-once")

    assert exc_info.value.code == "run_exists"
    assert store.load_events("run-once") == before


@pytest.mark.asyncio
async def test_budget_check_tool_failure_suspends_with_stable_code(
    store: SQLiteStateStore,
) -> None:
    runtime = make_runtime(
        store,
        ScriptedLLM([LLMResponse(tool_calls=[tool_call("c0")])]),
        FakeTools(),
        budget=RecordingBudget(
            fail_check_tool=HarnessError("budget_exceeded", "no budget")
        ),
    )

    result = await runtime.start({"goal": "budget stops tool"})

    # §8.5: budget/loop violations are graceful suspensions for human
    # approval, not technical failures.
    assert result.status == RunState.WAITING_APPROVAL
    assert result.error_code == "budget_exceeded"
    assert result.tool_calls == 0
    events = store.load_events(result.run_id)
    assert not [event for event in events if event["type"] == "TOOL_REQUEST"]
    exceeded = next(event for event in events if event["type"] == "BUDGET_EXCEEDED")
    assert exceeded["payload"]["code"] == "budget_exceeded"
    assert "FAILED" not in transitions(store, result.run_id)
    assert store.load_latest_snapshot(result.run_id)["state"] == "WAITING_APPROVAL"


@pytest.mark.asyncio
async def test_compactor_budget_and_checkpoint_seams(
    store: SQLiteStateStore,
) -> None:
    responses = [
        LLMResponse(tool_calls=[tool_call("c0")], usage={"total_tokens": 5}),
        LLMResponse(content="done", usage={"total_tokens": 5}),
    ]
    workspace = FakeWorkspace()
    runtime = make_runtime(
        store,
        ScriptedLLM(responses),
        FakeTools(specs=[ToolSpec(name="echo", side_effect=True)]),
        workspace=workspace,
        budget=RecordingBudget(),
        compactor=RecordingCompactor(),
    )

    result = await runtime.start({"goal": "seams"})

    assert result.status == RunState.COMPLETED
    events = store.load_events(result.run_id)
    types = [event["type"] for event in events]
    assert "CONTEXT_COMPACTED" in types
    assert "CHECKPOINT_CREATED" in types
    assert types.index("CHECKPOINT_CREATED") < types.index("TOOL_REQUEST")
    compact_events = [
        event["payload"]
        for event in events
        if event["type"] == "CONTEXT_COMPACTED"
    ]
    assert compact_events
    for payload in compact_events:
        assert payload["tokens_before"] == 100
        assert payload["tokens_after"] == 90
        assert payload["dropped_span_ids"] == ["span-old"]
        assert payload["summary_span_ids"] == ["span-summary"]

    snapshot = store.load_latest_snapshot(result.run_id)
    assert snapshot["state"] == "COMPLETED"
    assert snapshot["workspace_commit"] == "checkpoint-c0"
    assert snapshot["tool_calls"] == 1
    assert [message["role"] for message in snapshot["messages"]] == [
        "user",
        "assistant",
        "tool",
    ]
