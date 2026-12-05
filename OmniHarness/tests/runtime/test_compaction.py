"""Context compaction (spec §8.6, §8.8).

The compactor is exercised through its public ``compact`` seam only.  The
summarizer is a ``ScriptedLLM`` boundary fake; the runtime integration uses the
real ``HarnessRuntime``, a real ``SQLiteStateStore`` and boundary tool/LLM
fakes.  Raw logs are written under a real ``tmp_path`` directory.  There are no
sleeps and no mocks of the compactor itself.
"""

from __future__ import annotations

from pathlib import Path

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
    assert all("ONLY-EXISTING-CONTENT" not in str(m.get("content")) for m in result.messages if m["role"] == "tool")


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
    )

    result = await runtime.start({"goal": "g"}, run_id="r")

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
