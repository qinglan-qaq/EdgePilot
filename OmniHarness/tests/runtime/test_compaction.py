"""Context compaction (spec §8.6, §8.8).

The compactor is exercised through its public ``compact`` seam only.  The
summarizer is a ``ScriptedLLM`` boundary fake; the runtime integration uses the
real ``HarnessRuntime``, a real ``SQLiteStateStore`` and boundary tool/LLM
fakes.  Raw logs are written under a real ``tmp_path`` directory.  There are no
sleeps and no mocks of the compactor itself.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from runtime.engine import HarnessRuntime
from runtime.governance import CompactResult, ContextCompactor
from runtime.models import LLMResponse, RunState, ToolResult, ToolSpec
from runtime.state_store import SQLiteStateStore
from tests.runtime.support import FakeTools, FakeWorkspace, ScriptedLLM

HEAD = "HEAD-" + ("a" * 3000)
MIDDLE = "b" * 3000
TAIL = ("c" * 3000) + "-TAIL"
LONG_OUTPUT = HEAD + MIDDLE + TAIL
TRUNCATED_BYTES = len(LONG_OUTPUT.encode("utf-8")) - 4096


def _long_middle_messages() -> list[dict]:
    """A conversation with a long tool output in a middle turn.

    The current tool-call turn is deliberately older than ``keep_last_turns``
    when ``keep_last_turns`` is one: a trailing assistant text turn is newer,
    so retention must include the current call independently of the turn
    window.
    """
    return [
        {"role": "system", "content": "sys", "span_id": "s-sys"},
        {"role": "user", "content": "task", "span_id": "s-user"},
        {
            "role": "assistant",
            "content": None,
            "span_id": "s-old-assistant",
            "tool_calls": [
                {
                    "id": "old",
                    "type": "function",
                    "function": {"name": "dump", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "old",
            "span_id": "s-old",
            "content": LONG_OUTPUT,
        },
        {"role": "assistant", "content": "thinking", "span_id": "s-working"},
        {
            "role": "assistant",
            "content": None,
            "span_id": "s-current-assistant",
            "tool_calls": [
                {
                    "id": "new",
                    "type": "function",
                    "function": {"name": "dump", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "new",
            "span_id": "s-new",
            "content": "ok",
        },
    ]


class RecordingSummarizer(ScriptedLLM):
    """Scripted LLM boundary fake that records every summarizer call."""

    def __init__(self, responses: list[LLMResponse]) -> None:
        super().__init__(responses)
        self.calls = 0
        self.seen: list[list[dict]] = []

    async def complete(
        self, messages, tools, *, run_id: str, step_id: str
    ) -> LLMResponse:
        self.calls += 1
        self.seen.append(list(messages))
        return await super().complete(
            messages, tools, run_id=run_id, step_id=step_id
        )


class BigOutputTools(FakeTools):
    """Tool boundary fake returning a deterministic large output."""

    def __init__(self, size: int) -> None:
        super().__init__(specs=[ToolSpec(name="dump", idempotent=True)])
        self.size = size

    async def execute(self, name: str, args: dict, ctx) -> ToolResult:
        self.executions.append(name)
        return ToolResult(ok=True, data="d" * self.size)


class RecordingTracer:
    """TracePort boundary fake recording spans and explicit events."""

    def __init__(self) -> None:
        self.spans: list[dict] = []
        self.events: list[dict] = []

    @asynccontextmanager
    async def span(
        self,
        trace_id: str,
        type: str,
        name: str,
        *,
        parent_span_id: str | None = None,
        input: dict | None = None,
    ):
        self.spans.append(
            {
                "trace_id": trace_id,
                "type": type,
                "name": name,
                "parent_span_id": parent_span_id,
                "input": deepcopy(input),
            }
        )
        yield SimpleNamespace(trace_id=trace_id, name=name)

    async def record_event(
        self, trace_id: str, event_type: str, payload: dict
    ) -> None:
        self.events.append(
            {
                "trace_id": trace_id,
                "type": event_type,
                "payload": deepcopy(payload),
            }
        )


async def _run_big_output_scenario(tmp_path, *, tracer=None):
    store = SQLiteStateStore(tmp_path / "state.db")
    responses = [
        LLMResponse(
            tool_calls=[
                {
                    "id": f"c{index}",
                    "name": "dump",
                    "arguments": {},
                }
            ],
            usage={"total_tokens": 1},
        )
        for index in range(4)
    ] + [LLMResponse(content="done", usage={"total_tokens": 1})]
    log_dir = tmp_path / "logs"
    compactor = ContextCompactor(
        log_dir=log_dir,
        context_window_tokens=2000,
        watermark=0.75,
        keep_last_turns=2,
    )
    runtime = HarnessRuntime(
        store,
        ScriptedLLM(responses),
        BigOutputTools(5000),
        FakeWorkspace(),
        sandbox=None,
        compactor=compactor,
        tracer=tracer,
    )
    result = await runtime.start({"goal": "g"}, run_id="r")
    return result, store, log_dir


@pytest.mark.asyncio
async def test_compaction_keeps_system_and_recent_turns(tmp_path) -> None:
    compactor = ContextCompactor(
        log_dir=tmp_path,
        context_window_tokens=100,
        watermark=0.5,
        keep_last_turns=2,
    )
    messages = [{"role": "system", "content": "sys"}] + [
        {"role": "tool", "content": "x" * 80} for _ in range(10)
    ]

    result = await compactor.compact("r", messages)

    assert result.tokens_after < result.tokens_before
    assert result.messages[0]["role"] == "system"
    assert [m["content"] for m in result.messages if m["role"] == "tool"] == [
        "x" * 80,
        "x" * 80,
    ]
    assert any(p.name.endswith(".log") for p in tmp_path.rglob("*.log"))


@pytest.mark.asyncio
async def test_under_watermark_is_an_identity_no_op(tmp_path) -> None:
    compactor = ContextCompactor(
        log_dir=tmp_path,
        context_window_tokens=1000,
        watermark=0.9,
        keep_last_turns=6,
    )
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "small task"},
        {"role": "assistant", "content": "done"},
    ]
    expected = sum(len(m["content"]) for m in messages) // 4

    result = await compactor.compact("r", messages)

    assert result.messages is messages
    assert result.tokens_before == expected
    assert result.tokens_after == expected
    assert result.dropped_span_ids == []
    assert result.summary_span_ids == []
    assert not list(tmp_path.rglob("*.log"))


@pytest.mark.asyncio
async def test_deterministic_truncation_writes_raw_log_at_documented_path(
    tmp_path,
) -> None:
    compactor = ContextCompactor(
        log_dir=tmp_path,
        context_window_tokens=1000,
        watermark=0.1,
        keep_last_turns=1,
    )

    result = await compactor.compact("run-1", _long_middle_messages())

    summary = "\n".join(
        str(m.get("content"))
        for m in result.messages
        if m.get("role") == "system"
    )
    assert result.tokens_after < result.tokens_before
    assert LONG_OUTPUT[:2048] in summary
    assert LONG_OUTPUT[-2048:] in summary
    assert f"...[truncated {TRUNCATED_BYTES} bytes]" in summary
    assert "[user s-user]\ntask" in summary

    log_path = tmp_path / "run-1" / "old-s-old.log"
    assert log_path.exists()
    assert log_path.read_text(encoding="utf-8") == LONG_OUTPUT
    assert f"{log_path}:1" in summary

    # The current tool-call turn survives even though it is older than the
    # single most recent turn.
    retained = {m.get("span_id") for m in result.messages}
    assert "s-current-assistant" in retained
    assert "s-new" in retained
    assert "s-old" not in retained

    # Deterministic IDs: the long middle output was summarized, every other
    # middle message was dropped.
    assert result.summary_span_ids == ["s-old"]
    assert set(result.dropped_span_ids) == {
        "s-user",
        "s-old-assistant",
        "s-working",
    }
    assert [m.get("tool_call_id") for m in result.messages if m["role"] == "tool"] == [
        "new"
    ]

    # Recompaction of identical input is byte-for-byte deterministic.
    again = await compactor.compact("run-1", _long_middle_messages())
    assert again.tokens_before == result.tokens_before
    assert again.tokens_after == result.tokens_after
    assert again.dropped_span_ids == result.dropped_span_ids
    assert again.summary_span_ids == result.summary_span_ids
    assert again.messages == result.messages


@pytest.mark.asyncio
async def test_summarizer_is_used_only_above_watermark_without_new_results(
    tmp_path,
) -> None:
    summarizer = RecordingSummarizer(
        [LLMResponse(content="ONLY-EXISTING-CONTENT")]
    )
    below = ContextCompactor(
        log_dir=tmp_path / "below",
        context_window_tokens=1000,
        watermark=0.9,
        keep_last_turns=1,
        summarizer=summarizer,
    )
    small = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "tiny"},
    ]

    below_result = await below.compact("run-below", small)

    assert below_result.messages is small
    assert summarizer.calls == 0
    assert not list((tmp_path / "below").rglob("*.log"))

    above = ContextCompactor(
        log_dir=tmp_path / "above",
        context_window_tokens=1000,
        watermark=0.1,
        keep_last_turns=1,
        summarizer=summarizer,
    )
    result = await above.compact("run-above", _long_middle_messages())

    assert summarizer.calls == 1
    assert HEAD[:64] in summarizer.seen[0][1]["content"]

    summary_text = "\n".join(
        str(m.get("content"))
        for m in result.messages
        if m.get("role") == "system"
    )
    assert "ONLY-EXISTING-CONTENT" in summary_text
    assert f"{tmp_path / 'above' / 'run-above' / 'old-s-old.log'}:1" in summary_text
    # Compression never invents a tool result: the only role=tool message is
    # the retained original current result.
    assert [m.get("tool_call_id") for m in result.messages if m["role"] == "tool"] == [
        "new"
    ]
    assert all(
        "ONLY-EXISTING-CONTENT" not in str(m.get("content"))
        for m in result.messages
        if m["role"] == "tool"
    )


@pytest.mark.asyncio
async def test_retained_turns_exceeding_watermark_returns_identity_no_op(
    tmp_path,
) -> None:
    compactor = ContextCompactor(
        log_dir=tmp_path,
        context_window_tokens=100,
        watermark=0.5,
        keep_last_turns=1,
    )
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "goal"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "new",
                    "type": "function",
                    "function": {"name": "dump", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "new", "content": "x" * 400},
    ]

    result = await compactor.compact("r", messages)

    assert result.messages is messages
    assert result.tokens_before == result.tokens_after
    assert result.dropped_span_ids == []
    assert result.summary_span_ids == []


@pytest.mark.asyncio
async def test_deterministic_fallback_preserves_middle_user_goal(
    tmp_path,
) -> None:
    goal = "OBJECTIVE: keep this exact instruction\nand this second line"
    messages = _long_middle_messages()
    messages[1]["content"] = goal
    compactor = ContextCompactor(
        log_dir=tmp_path,
        context_window_tokens=1000,
        watermark=0.1,
        keep_last_turns=1,
    )

    result = await compactor.compact("run-goal", messages)

    summary = "\n".join(
        str(m.get("content"))
        for m in result.messages
        if m.get("role") == "system"
    )
    assert goal in summary
    assert result.tokens_after < result.tokens_before
    assert "s-user" in result.dropped_span_ids


@pytest.mark.asyncio
async def test_raw_log_is_byte_verbatim_for_crlf_output(tmp_path) -> None:
    content = "row-1,ok\r\nrow-2,ok\r\n" * 800
    messages = _long_middle_messages()
    messages[3]["content"] = content
    compactor = ContextCompactor(
        log_dir=tmp_path,
        context_window_tokens=1000,
        watermark=0.1,
        keep_last_turns=1,
    )

    result = await compactor.compact("crlf", messages)

    log_path = tmp_path / "crlf" / "old-s-old.log"
    assert result.tokens_after < result.tokens_before
    assert log_path.read_bytes() == content.encode("utf-8")
    assert b"\r\n" in log_path.read_bytes()


@pytest.mark.asyncio
async def test_truncation_marker_counts_actual_unicode_bytes(tmp_path) -> None:
    content = "\u20ac" * 2000  # 6000 UTF-8 bytes; 2048-byte cuts split chars
    messages = _long_middle_messages()
    messages[3]["content"] = content
    compactor = ContextCompactor(
        log_dir=tmp_path,
        context_window_tokens=1000,
        watermark=0.1,
        keep_last_turns=1,
    )

    result = await compactor.compact("unicode", messages)

    summary = "\n".join(
        str(m.get("content"))
        for m in result.messages
        if m.get("role") == "system"
    )
    # 2048-byte head and tail each lose two boundary bytes of a 3-byte char:
    # 6000 - 2046 - 2046 = 1908 actual discarded bytes.
    assert "...[truncated 1908 bytes]" in summary
    assert "\ufffd" not in summary


@pytest.mark.asyncio
async def test_unsafe_ids_cannot_escape_log_dir(tmp_path) -> None:
    content = "z" * 5000
    messages = _long_middle_messages()
    messages[3]["content"] = content
    messages[3]["tool_call_id"] = "../step:1"
    messages[3]["span_id"] = "..\\evil/span"
    compactor = ContextCompactor(
        log_dir=tmp_path,
        context_window_tokens=1000,
        watermark=0.1,
        keep_last_turns=1,
    )

    result = await compactor.compact("../run:1", messages)

    logs = list(tmp_path.rglob("*.log"))
    assert result.tokens_after < result.tokens_before
    assert logs
    root = tmp_path.resolve()
    for log_path in logs:
        assert log_path.resolve().is_relative_to(root)
    safe_log = tmp_path / "run_1" / "step_1-evil_span.log"
    assert safe_log.exists()
    assert safe_log.read_bytes() == content.encode("utf-8")


@pytest.mark.asyncio
async def test_log_name_collisions_loop_to_unused_files(tmp_path) -> None:
    first = "a" * 5000
    second = "b" * 5000
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "goal"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "dup",
                    "type": "function",
                    "function": {"name": "dump", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "dup",
            "span_id": "dup",
            "content": first,
        },
        {
            "role": "tool",
            "tool_call_id": "dup",
            "span_id": "dup",
            "content": second,
        },
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "new",
                    "type": "function",
                    "function": {"name": "dump", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "new", "content": "ok"},
    ]
    compactor = ContextCompactor(
        log_dir=tmp_path,
        context_window_tokens=1000,
        watermark=0.1,
        keep_last_turns=1,
    )

    result = await compactor.compact("collide", messages)

    logs = list((tmp_path / "collide").glob("*.log"))
    assert result.tokens_after < result.tokens_before
    assert len(logs) == 2
    assert {log.read_bytes() for log in logs} == {
        first.encode("utf-8"),
        second.encode("utf-8"),
    }


def test_compact_result_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        CompactResult(
            tokens_before=1,
            tokens_after=0,
            messages=[],
            unexpected=True,
        )


@pytest.mark.asyncio
async def test_runtime_persists_compaction_span_ids_matching_summaries(
    tmp_path,
) -> None:
    result, store, log_dir = await _run_big_output_scenario(tmp_path)

    assert result.status == RunState.COMPLETED
    events = store.load_events("r")
    compacted = [
        event["payload"]
        for event in events
        if event["type"] == "CONTEXT_COMPACTED"
    ]
    assert compacted
    last = compacted[-1]
    assert last["tokens_after"] < last["tokens_before"]
    assert last["dropped_span_ids"]
    assert last["summary_span_ids"]

    snapshot = store.load_latest_snapshot("r")
    messages = snapshot["messages"]
    summary_text = "\n".join(
        str(message.get("content"))
        for message in messages
        if message.get("role") == "system"
    )
    assert f"...[truncated {5000 - 4096} bytes]" in summary_text
    for span_id in last["summary_span_ids"]:
        assert f"tool output {span_id};" in summary_text
        raw = log_dir / "r" / f"{span_id}-{span_id}.log"
        assert raw.exists()
        assert raw.read_text(encoding="utf-8") == "d" * 5000

    assert [
        message.get("tool_call_id")
        for message in messages
        if message.get("role") == "tool"
    ] == ["c2", "c3"]


@pytest.mark.asyncio
async def test_runtime_traces_compaction_result(tmp_path) -> None:
    tracer = RecordingTracer()
    result, store, _ = await _run_big_output_scenario(
        tmp_path, tracer=tracer
    )

    persisted = [
        event["payload"]
        for event in store.load_events("r")
        if event["type"] == "CONTEXT_COMPACTED"
    ]
    traced = [
        event
        for event in tracer.events
        if event["type"] == "CONTEXT_COMPACTED"
    ]
    assert persisted and traced
    assert traced[-1]["trace_id"] == result.trace_id
    assert traced[-1]["payload"] == persisted[-1]

    spans = [
        span
        for span in tracer.spans
        if span["type"] == "context" and span["name"] == "compact"
    ]
    assert spans
    assert spans[-1]["input"] == persisted[-1]


@pytest.mark.asyncio
async def test_runtime_does_not_emit_noop_compaction(tmp_path) -> None:
    store = SQLiteStateStore(tmp_path / "state.db")
    tracer = RecordingTracer()
    compactor = ContextCompactor(
        log_dir=tmp_path / "logs",
        context_window_tokens=100_000,
        watermark=0.75,
        keep_last_turns=6,
    )
    runtime = HarnessRuntime(
        store,
        ScriptedLLM([LLMResponse(content="done", usage={"total_tokens": 1})]),
        FakeTools(),
        FakeWorkspace(),
        sandbox=None,
        compactor=compactor,
        tracer=tracer,
    )

    result = await runtime.start({"goal": "g"}, run_id="r")

    assert result.status == RunState.COMPLETED
    assert not [
        event
        for event in store.load_events("r")
        if event["type"] == "CONTEXT_COMPACTED"
    ]
    assert not [
        event
        for event in tracer.events
        if event["type"] == "CONTEXT_COMPACTED"
    ]
    assert not [
        span
        for span in tracer.spans
        if span["type"] == "context" and span["name"] == "compact"
    ]
