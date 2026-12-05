"""Crash recovery and event replay (spec §8.1.2, §8.2, §8.8).

The tests drive the public ``HarnessRuntime`` and ``StateStore`` seams with
boundary fakes.  A crash is simulated either by cancelling the running task
after a tool result was persisted (no RUN_FINISHED) or by injecting a settled
event tail through the public store API.
"""

from __future__ import annotations

import asyncio
import json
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
from tests.runtime.support import FakeTools, FakeWorkspace, ScriptedLLM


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
    """Bounded polling helper; no fixed-duration waits."""
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition was not observed before the poll bound")


class ToolThenBlockLLM:
    """First plan emits one side-effect tool call, then blocks like a crash."""

    def __init__(self) -> None:
        self.calls = 0
        self.blocked = asyncio.Event()

    async def complete(self, messages, tools, *, run_id: str, step_id: str):
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(tool_calls=[tool_call("s1")])
        self.blocked.set()
        await asyncio.Event().wait()


class CapturingLLM:
    def __init__(self) -> None:
        self.messages: list[dict] | None = None

    async def complete(self, messages, tools, *, run_id: str, step_id: str):
        self.messages = [dict(message) for message in messages]
        return LLMResponse(content="done")


class GappedStateStore(SQLiteStateStore):
    """Boundary store double hiding one event to simulate a physical gap."""

    def __init__(self, path) -> None:
        super().__init__(path)
        self.hidden_seq: int | None = None

    def load_events(self, run_id: str, after_seq: int = 0) -> list[dict]:
        events = super().load_events(run_id, after_seq)
        if self.hidden_seq is None:
            return events
        return [event for event in events if event["seq"] != self.hidden_seq]


class ErrorResultTools(FakeTools):
    async def execute(self, name: str, args: dict, ctx):
        self.executions.append(name)
        return ToolResult(
            ok=False,
            data=None,
            error={"message": "boom"},
            error_code="tool_failed",
        )


def config_dict(**overrides) -> dict:
    return RuntimeConfig(**overrides).model_dump(mode="json")


def assistant_message(payload: dict, content=None) -> dict:
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {
                "id": call["id"],
                "type": "function",
                "function": {
                    "name": call["name"],
                    "arguments": "{}",
                },
            }
            for call in payload["tool_calls"]
        ],
    }


def assert_valid_tool_history(messages: list[dict]) -> None:
    """Every assistant tool_call must be answered by exactly one tool message."""
    pending: list[str] = []
    for message in messages:
        if message["role"] == "assistant":
            pending.extend(
                call["id"] for call in message.get("tool_calls") or []
            )
        elif message["role"] == "tool":
            assert message["tool_call_id"] in pending
            pending.remove(message["tool_call_id"])
    assert pending == []


@pytest.mark.asyncio
async def test_resume_does_not_repeat_side_effect(store: SQLiteStateStore) -> None:
    tools = FakeTools()
    first = make_runtime(store, ToolThenBlockLLM(), tools)

    task = asyncio.create_task(first.start({"goal": "x"}, run_id="run-crash"))
    await wait_for(
        lambda: len(events_of(store, "run-crash", "TOOL_RESULT")) == 1
    )
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not events_of(store, "run-crash", "RUN_FINISHED")

    second = make_runtime(
        store,
        ScriptedLLM([LLMResponse(content="recovered", usage={"total_tokens": 4})]),
        tools,
    )
    result = await second.resume("run-crash")

    assert result.status == RunState.COMPLETED
    assert result.final_output == "recovered"
    assert result.tool_calls == 1
    # §8.8 literally: the side-effect tool ran exactly once across both runtimes.
    assert tools.executions == ["notify"]
    assert len(events_of(store, "run-crash", "TOOL_REQUEST")) == 1
    assert len(events_of(store, "run-crash", "TOOL_RESULT")) == 1
    assert store.load_events("run-crash")[-1]["type"] == "RUN_FINISHED"


@pytest.mark.asyncio
async def test_resume_completed_run_is_noop(store: SQLiteStateStore) -> None:
    first = make_runtime(
        store, ScriptedLLM([LLMResponse(content="done")]), FakeTools()
    )
    completed = await first.start({"goal": "complete"})
    events_before = store.load_events(completed.run_id)

    second = make_runtime(store, ScriptedLLM([]), FakeTools())
    resumed = await second.resume(completed.run_id)

    assert resumed.status == RunState.COMPLETED
    assert resumed.final_output == "done"
    assert resumed.run_id == completed.run_id
    assert resumed.trace_id == completed.trace_id
    assert resumed.tool_calls == completed.tool_calls == 0
    assert store.load_events(completed.run_id) == events_before


@pytest.mark.asyncio
async def test_resume_failed_run_returns_stored_error(
    store: SQLiteStateStore,
) -> None:
    first = make_runtime(
        store,
        ScriptedLLM([LLMResponse(tool_calls=[tool_call("s1")])]),
        FakeTools(),
    )
    failed = await first.start(
        {"goal": "never plans"}, RuntimeConfig(max_steps=0), run_id="run-failed"
    )
    assert failed.status == RunState.FAILED
    events_before = store.load_events("run-failed")

    second = make_runtime(store, ScriptedLLM([]), FakeTools())
    resumed = await second.resume("run-failed")

    assert resumed.status == RunState.FAILED
    assert resumed.error_code == "max_steps"
    assert store.load_events("run-failed") == events_before


@pytest.mark.asyncio
async def test_resume_replays_snapshot_tail(store: SQLiteStateStore) -> None:
    run_id = "run-tail"
    cfg = config_dict(max_steps=10)
    store.append_event(
        run_id,
        "RUN_CREATED",
        {
            "task": {"goal": "tail"},
            "config": cfg,
            "status": "INIT",
            "trace_id": "trace-tail",
            "started_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
    )
    store.append_event(
        run_id,
        "LLM_REQUEST",
        {"step_id": f"{run_id}:plan-0", "message_count": 1},
    )
    first_response = {
        "step_id": f"{run_id}:plan-0",
        "usage": {"total_tokens": 7},
        "content": None,
        "tool_calls": [tool_call("s1", n=1)],
        "model": "",
    }
    store.append_event(run_id, "LLM_RESPONSE", first_response)
    store.append_event(
        run_id,
        "STATE_CHANGED",
        {"from": "PLANNING", "to": "EXECUTING_TOOL"},
    )
    store.append_event(
        run_id,
        "TOOL_REQUEST",
        {"step_id": "s1", "name": "notify", "arguments": {"n": 1}},
    )
    store.append_event(
        run_id,
        "TOOL_RESULT",
        {
            "step_id": "s1",
            "name": "notify",
            "ok": True,
            "result": {"notified": 1},
            "error_code": None,
        },
    )
    store.append_event(
        run_id,
        "STATE_CHANGED",
        {"from": "EXECUTING_TOOL", "to": "OBSERVING"},
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "OBSERVING", "to": "PLANNING"}
    )
    store.append_event(
        run_id,
        "LLM_REQUEST",
        {"step_id": f"{run_id}:plan-1", "message_count": 3},
    )
    second_response = {
        "step_id": f"{run_id}:plan-1",
        "usage": {"total_tokens": 3},
        "content": None,
        "tool_calls": [tool_call("s2", n=2)],
        "model": "",
    }
    store.append_event(run_id, "LLM_RESPONSE", second_response)
    store.append_event(
        run_id,
        "STATE_CHANGED",
        {"from": "PLANNING", "to": "EXECUTING_TOOL"},
    )

    snapshot_seq = store.load_events(run_id)[-1]["seq"]
    messages = [
        {"role": "user", "content": "tail"},
        assistant_message(first_response),
        {
            "role": "tool",
            "tool_call_id": "s1",
            "content": '{"notified":1}',
        },
        assistant_message(second_response),
    ]
    store.save_snapshot(
        run_id,
        snapshot_seq,
        {
            "state": "EXECUTING_TOOL",
            "status": "EXECUTING_TOOL",
            "messages": messages,
            "tool_calls": 1,
            "tokens": 10,
            "config": cfg,
            "task": {"goal": "tail"},
            "step": 1,
            "workspace_id": "ws-tail",
            "workspace_commit": "snap-head",
            "step_ids": ["s1"],
        },
        "snap-head",
    )

    # The crash tail: a second tool result settled before the transition.
    store.append_event(
        run_id,
        "TOOL_REQUEST",
        {"step_id": "s2", "name": "notify", "arguments": {"n": 2}},
    )
    store.append_event(
        run_id,
        "TOOL_RESULT",
        {
            "step_id": "s2",
            "name": "notify",
            "ok": True,
            "result": {"notified": 2},
            "error_code": None,
        },
    )
    events_before = store.load_events(run_id)

    runtime = make_runtime(
        store,
        ScriptedLLM([LLMResponse(content="done", usage={"total_tokens": 5})]),
        FakeTools(),
    )
    result = await runtime.resume(run_id)

    assert result.status == RunState.COMPLETED
    assert result.final_output == "done"
    assert result.tool_calls == 2
    assert result.total_tokens == 15  # 7 + 3 from replay, 5 from the new plan
    assert len(events_of(store, run_id, "TOOL_REQUEST")) == 2
    assert len(events_of(store, run_id, "TOOL_RESULT")) == 2

    events_after = store.load_events(run_id)
    assert events_after[: len(events_before)] == events_before
    assert events_after[-1]["type"] == "RUN_FINISHED"

    snapshot = store.load_latest_snapshot(run_id)
    assert snapshot["tool_calls"] == 2
    assert snapshot["tokens"] == 15
    assert snapshot["step_ids"] == ["s1", "s2"]
    assert snapshot["workspace_commit"] == "snap-head"
    assert [message["role"] for message in snapshot["messages"]] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
    ]
    assert [
        message["tool_call_id"]
        for message in snapshot["messages"]
        if message["role"] == "tool"
    ] == ["s1", "s2"]


@pytest.mark.asyncio
async def test_missing_event_seq_is_corrupt(store: SQLiteStateStore) -> None:
    run_id = "run-corrupt"
    store.append_event(
        run_id, "RUN_CREATED", {"task": {"goal": "gap"}, "status": "INIT"}
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
    )
    store.append_event(
        run_id, "LLM_REQUEST", {"step_id": f"{run_id}:plan-0"}
    )
    # The snapshot claims to cover events the store does not have.
    store.save_snapshot(
        run_id,
        50,
        {"state": "PLANNING", "status": "PLANNING", "messages": []},
        None,
    )
    events_before = store.load_events(run_id)

    runtime = make_runtime(store, ScriptedLLM([]), FakeTools())
    with pytest.raises(HarnessError) as exc_info:
        await runtime.resume(run_id)

    assert exc_info.value.code == "state_store_corrupt"
    assert store.load_events(run_id) == events_before


@pytest.mark.asyncio
async def test_resume_uses_snapshot_workspace_commit(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-workspace"
    cfg = config_dict()
    task = {"goal": "workspace", "workspace_id": "ws-snap"}
    store.append_event(
        run_id,
        "RUN_CREATED",
        {
            "task": task,
            "config": cfg,
            "status": "INIT",
            "trace_id": "trace-ws",
            "started_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
    )
    store.save_snapshot(
        run_id,
        2,
        {
            "state": "PLANNING",
            "status": "PLANNING",
            "messages": [{"role": "user", "content": "workspace"}],
            "tool_calls": 0,
            "tokens": 0,
            "config": cfg,
            "task": task,
            "step": 0,
            "workspace_id": "ws-snap",
            "workspace_commit": "snap-head",
            "step_ids": [],
        },
        "snap-head",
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
            "usage": {"total_tokens": 2},
            "content": None,
            "tool_calls": [tool_call("s1")],
            "model": "",
        },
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

    runtime = make_runtime(
        store,
        ScriptedLLM([LLMResponse(content="done", usage={"total_tokens": 3})]),
        FakeTools(),
        # The live fake HEAD differs from the recovered snapshot HEAD; the
        # settled snapshot commit must win until a new checkpoint supersedes it.
        workspace=FakeWorkspace(),
    )
    result = await runtime.resume(run_id)

    assert result.status == RunState.COMPLETED
    assert result.tool_calls == 1
    assert result.total_tokens == 5
    snapshot = store.load_latest_snapshot(run_id)
    assert snapshot["workspace_id"] == "ws-snap"
    assert snapshot["workspace_commit"] == "snap-head"


@pytest.mark.asyncio
async def test_resume_without_snapshot_replays_from_seq_one(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-nosnap"
    cfg = config_dict()
    task = {"goal": "no snapshot"}
    store.append_event(
        run_id,
        "RUN_CREATED",
        {"task": task, "config": cfg, "status": "INIT"},
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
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
            "usage": {"total_tokens": 6},
            "content": None,
            "tool_calls": [tool_call("s1")],
            "model": "",
        },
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

    runtime = make_runtime(
        store,
        ScriptedLLM([LLMResponse(content="recovered", usage={"total_tokens": 4})]),
        FakeTools(),
    )
    result = await runtime.resume(run_id)

    assert result.status == RunState.COMPLETED
    assert result.tool_calls == 1
    assert result.total_tokens == 10
    assert len(events_of(store, run_id, "TOOL_REQUEST")) == 1
    assert len(events_of(store, run_id, "TOOL_RESULT")) == 1
    snapshot = store.load_latest_snapshot(run_id)
    assert [message["role"] for message in snapshot["messages"]] == [
        "user",
        "assistant",
        "tool",
    ]
    assert snapshot["messages"][2]["content"] == '{"notified":true}'


@pytest.mark.asyncio
async def test_resume_replayed_step_id_is_not_executed(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-replayed"
    cfg = config_dict()
    store.append_event(
        run_id,
        "RUN_CREATED",
        {"task": {"goal": "replay id"}, "config": cfg, "status": "INIT"},
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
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
            "usage": {"total_tokens": 2},
            "content": None,
            "tool_calls": [tool_call("s1")],
            "model": "",
        },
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

    runtime = make_runtime(
        store,
        ScriptedLLM(
            [
                LLMResponse(tool_calls=[tool_call("s1", again=True)]),
                LLMResponse(content="done"),
            ]
        ),
        FakeTools(),
    )
    result = await runtime.resume(run_id)

    assert result.status == RunState.COMPLETED
    assert result.tool_calls == 1
    results = events_of(store, run_id, "TOOL_RESULT")
    assert len(results) == 1 + 1  # the settled result plus one replay record
    assert "replayed" not in results[0]["payload"]
    assert results[1]["payload"]["replayed"] is True
    assert results[1]["payload"]["step_id"] == "s1"
    # No second execution means no second TOOL_REQUEST for the same step.
    assert len(events_of(store, run_id, "TOOL_REQUEST")) == 1


@pytest.mark.asyncio
async def test_resume_tolerates_pause_previous_state(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-paused"
    cfg = config_dict()
    store.append_event(
        run_id,
        "RUN_CREATED",
        {"task": {"goal": "paused"}, "config": cfg, "status": "INIT"},
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
    )
    store.append_event(
        run_id,
        "STATE_CHANGED",
        {"from": "PLANNING", "to": "OBSERVING"},
    )
    store.append_event(
        run_id,
        "PAUSE",
        {"previous_state": "OBSERVING", "reason": "paused"},
    )

    runtime = make_runtime(
        store,
        ScriptedLLM([LLMResponse(content="resumed", usage={"total_tokens": 1})]),
        FakeTools(),
    )
    result = await runtime.resume(run_id)

    assert result.status == RunState.COMPLETED
    assert result.final_output == "resumed"
    restores = [
        event["payload"]
        for event in events_of(store, run_id, "STATE_CHANGED")
        if event["payload"].get("from") == "INTERRUPTED"
    ]
    assert restores == [{"from": "INTERRUPTED", "to": "OBSERVING"}]


@pytest.mark.asyncio
async def test_resume_injects_human_input(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-human"
    cfg = config_dict()
    store.append_event(
        run_id,
        "RUN_CREATED",
        {"task": {"goal": "base"}, "config": cfg, "status": "INIT"},
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
    )

    llm = CapturingLLM()
    runtime = make_runtime(store, llm, FakeTools())
    result = await runtime.resume(run_id, human_input="also check the logs")

    assert result.status == RunState.COMPLETED
    assert llm.messages is not None
    assert llm.messages[-1] == {"role": "user", "content": "also check the logs"}
    snapshot = store.load_latest_snapshot(run_id)
    assert [message["role"] for message in snapshot["messages"]] == [
        "user",
        "user",
    ]


@pytest.mark.asyncio
async def test_gapped_event_stream_is_corrupt(tmp_path) -> None:
    store = GappedStateStore(tmp_path / "state.db")
    try:
        run_id = "run-gap"
        store.append_event(
            run_id, "RUN_CREATED", {"task": {"goal": "gap"}, "status": "INIT"}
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
                "usage": {"total_tokens": 1},
                "content": "done",
                "tool_calls": [],
                "model": "",
            },
        )
        events_before = SQLiteStateStore.load_events(store, run_id)
        assert [event["seq"] for event in events_before] == [1, 2, 3, 4]

        # Hide seq 3 entirely; the stream is physically non-contiguous.
        store.hidden_seq = 3
        runtime = make_runtime(store, ScriptedLLM([]), FakeTools())
        with pytest.raises(HarnessError) as exc_info:
            await runtime.resume(run_id)

        assert exc_info.value.code == "state_store_corrupt"
        assert SQLiteStateStore.load_events(store, run_id) == events_before
    finally:
        store.close()


@pytest.mark.asyncio
async def test_resume_snapshot_head_beats_older_checkpoint(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-head"
    cfg = config_dict()
    task = {"goal": "head"}
    store.append_event(
        run_id,
        "RUN_CREATED",
        {"task": task, "config": cfg, "status": "INIT"},
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
    )
    # This checkpoint is older than the snapshot and must not move the head.
    store.append_event(
        run_id,
        "CHECKPOINT_CREATED",
        {
            "step_id": "s-old",
            "tool": "notify",
            "workspace_commit": "old-head",
        },
    )
    store.append_event(
        run_id,
        "STATE_CHANGED",
        {"from": "PLANNING", "to": "EXECUTING_TOOL"},
    )
    store.save_snapshot(
        run_id,
        4,
        {
            "state": "EXECUTING_TOOL",
            "status": "EXECUTING_TOOL",
            "messages": [{"role": "user", "content": "head"}],
            "tool_calls": 0,
            "tokens": 0,
            "config": cfg,
            "task": task,
            "step": 0,
            "workspace_id": run_id,
            "workspace_commit": "snap-new",
            "step_ids": ["s-old"],
        },
        "snap-new",
    )

    runtime = make_runtime(
        store,
        ScriptedLLM([LLMResponse(content="done")]),
        FakeTools(),
        workspace=FakeWorkspace(),
    )
    result = await runtime.resume(run_id)

    assert result.status == RunState.COMPLETED
    assert store.load_latest_snapshot(run_id)["workspace_commit"] == "snap-new"


@pytest.mark.asyncio
async def test_resume_parses_string_tool_arguments(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-string-args"
    cfg = config_dict()
    store.append_event(
        run_id,
        "RUN_CREATED",
        {"task": {"goal": "args"}, "config": cfg, "status": "INIT"},
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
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
            "usage": {"total_tokens": 1},
            "content": None,
            "tool_calls": [
                {
                    "id": "s1",
                    "name": "notify",
                    "arguments": json.dumps({"n": 1}),
                }
            ],
            "model": "",
        },
    )
    store.append_event(
        run_id,
        "TOOL_REQUEST",
        {"step_id": "s1", "name": "notify", "arguments": {"n": 1}},
    )
    store.append_event(
        run_id,
        "TOOL_RESULT",
        {
            "step_id": "s1",
            "name": "notify",
            "ok": True,
            "result": {"notified": 1},
            "error_code": None,
        },
    )

    runtime = make_runtime(
        store, ScriptedLLM([LLMResponse(content="done")]), FakeTools()
    )
    result = await runtime.resume(run_id)

    assert result.status == RunState.COMPLETED
    snapshot = store.load_latest_snapshot(run_id)
    assistant = next(
        message for message in snapshot["messages"] if message["role"] == "assistant"
    )
    arguments = assistant["tool_calls"][0]["function"]["arguments"]
    decoded = json.loads(arguments)
    assert isinstance(decoded, dict)
    assert decoded == {"n": 1}


@pytest.mark.asyncio
async def test_resume_synthesizes_interrupted_tool_result(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-interrupted"
    cfg = config_dict()
    store.append_event(
        run_id,
        "RUN_CREATED",
        {"task": {"goal": "interrupted"}, "config": cfg, "status": "INIT"},
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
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
            "usage": {"total_tokens": 1},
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

    tools = FakeTools()
    llm = CapturingLLM()
    runtime = make_runtime(store, llm, tools)
    result = await runtime.resume(run_id)

    assert result.status == RunState.COMPLETED
    assert tools.executions == []  # never re-executed
    interrupted = events_of(store, run_id, "TOOL_RESULT")
    assert len(interrupted) == 1
    payload = interrupted[0]["payload"]
    assert payload["step_id"] == "s1"
    assert payload["ok"] is False
    assert payload["error_code"] == "interrupted"
    assert payload["result"] is None
    assert "data" not in payload

    snapshot = store.load_latest_snapshot(run_id)
    assert snapshot["tool_calls"] == 1
    assert snapshot["step_ids"] == ["s1"]
    assert [message["role"] for message in snapshot["messages"]] == [
        "user",
        "assistant",
        "tool",
    ]
    assert_valid_tool_history(snapshot["messages"])
    tool_message = snapshot["messages"][-1]
    assert tool_message["tool_call_id"] == "s1"
    assert tool_message["content"] == "interrupted"
    assert llm.messages is not None
    assert llm.messages[-1] == {
        "role": "tool",
        "tool_call_id": "s1",
        "content": "interrupted",
    }


@pytest.mark.asyncio
async def test_stale_tool_result_is_not_reconstructed(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-stale"
    cfg = config_dict()
    store.append_event(
        run_id,
        "RUN_CREATED",
        {"task": {"goal": "stale"}, "config": cfg, "status": "INIT"},
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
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
            "usage": {"total_tokens": 1},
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
            "result": {"late": True},
            "error_code": None,
            "stale": True,
        },
    )

    runtime = make_runtime(
        store, ScriptedLLM([LLMResponse(content="done")]), FakeTools()
    )
    result = await runtime.resume(run_id)

    assert result.status == RunState.COMPLETED
    # The stale result is not counted; the synthesized interrupted result is.
    assert result.tool_calls == 1
    snapshot = store.load_latest_snapshot(run_id)
    assert snapshot["tool_calls"] == 1
    assert [message["role"] for message in snapshot["messages"]] == [
        "user",
        "assistant",
        "tool",
    ]
    assert_valid_tool_history(snapshot["messages"])
    assert snapshot["messages"][-1]["tool_call_id"] == "s1"
    assert snapshot["messages"][-1]["content"] == "interrupted"
    assert all(
        "late" not in str(message.get("content"))
        for message in snapshot["messages"]
    )
    interrupted = [
        event["payload"]
        for event in events_of(store, run_id, "TOOL_RESULT")
        if not event["payload"].get("stale")
    ]
    assert len(interrupted) == 1
    assert interrupted[0]["ok"] is False
    assert interrupted[0]["error_code"] == "interrupted"
    assert "data" not in interrupted[0]


@pytest.mark.asyncio
async def test_resume_cancel_without_finish_is_cancelled(
    store: SQLiteStateStore,
) -> None:
    run_id = "run-cancel"
    store.append_event(
        run_id,
        "RUN_CREATED",
        {"task": {"goal": "cancel"}, "status": "INIT"},
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
    )
    store.append_event(
        run_id, "CANCEL", {"reason": "user stopped the run"}
    )
    events_before = store.load_events(run_id)

    runtime = make_runtime(store, ScriptedLLM([]), FakeTools())
    result = await runtime.resume(run_id)

    assert result.status == RunState.FAILED
    assert result.error_code == "cancelled"
    assert store.load_events(run_id) == events_before


@pytest.mark.asyncio
async def test_tool_error_detail_preserved_live_and_replayed(
    store: SQLiteStateStore,
) -> None:
    tools = ErrorResultTools()
    first = make_runtime(
        store,
        ScriptedLLM(
            [
                LLMResponse(tool_calls=[tool_call("s1")]),
                LLMResponse(content="done"),
            ]
        ),
        tools,
    )
    live = await first.start({"goal": "error detail"}, run_id="run-error-live")
    assert live.status == RunState.COMPLETED
    live_result = events_of(store, "run-error-live", "TOOL_RESULT")[0]["payload"]
    assert live_result["error"] == {"message": "boom"}
    live_snapshot = store.load_latest_snapshot("run-error-live")
    live_tool_message = next(
        message
        for message in live_snapshot["messages"]
        if message["role"] == "tool"
    )
    assert live_tool_message["content"] == '{"message":"boom"}'

    run_id = "run-error-replay"
    cfg = config_dict()
    store.append_event(
        run_id,
        "RUN_CREATED",
        {"task": {"goal": "error"}, "config": cfg, "status": "INIT"},
    )
    store.append_event(
        run_id, "STATE_CHANGED", {"from": "INIT", "to": "PLANNING"}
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
            "usage": {"total_tokens": 1},
            "content": None,
            "tool_calls": [tool_call("s1")],
            "model": "",
        },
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
            "ok": False,
            "result": None,
            "error": {"message": "boom"},
            "error_code": "tool_failed",
        },
    )

    runtime = make_runtime(
        store, ScriptedLLM([LLMResponse(content="done")]), FakeTools()
    )
    result = await runtime.resume(run_id)

    assert result.status == RunState.COMPLETED
    snapshot = store.load_latest_snapshot(run_id)
    tool_message = next(
        message for message in snapshot["messages"] if message["role"] == "tool"
    )
    assert tool_message["content"] == '{"message":"boom"}'


