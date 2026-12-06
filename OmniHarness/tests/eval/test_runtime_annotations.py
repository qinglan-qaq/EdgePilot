"""Runtime -> trace annotation seam (P4 Task 3, slice A).

The real runtime and the real recorder/SQLite store are used; only the tool
registry and the LLM are boundary fakes.  The assertions are on the persisted
JSONL, i.e. exactly what a later replay reads.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from eval.recorder import TraceRecorder
from runtime.barge_in import InterruptMode, InterruptRequest
from runtime.engine import HarnessRuntime
from runtime.models import HarnessError, LLMResponse, RunState
from runtime.state_store import SQLiteStateStore
from tests.runtime.support import FakeTools, FakeWorkspace, ScriptedLLM


def _read_spans(root: Path, trace_id: str) -> list[dict]:
    text = (root / trace_id / "spans.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


async def test_runtime_annotates_tool_and_llm_spans(tmp_path: Path) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-annot", "ws-annot", "base")
    store = SQLiteStateStore(tmp_path / "state.db")
    workspace = FakeWorkspace()
    try:
        runtime = HarnessRuntime(
            store=store,
            llm=ScriptedLLM(
                [
                    LLMResponse(
                        tool_calls=[
                            {
                                "id": "c0",
                                "name": "echo",
                                "arguments": {"text": "hello"},
                            }
                        ],
                        usage={"total_tokens": 3},
                        model="fixture-model",
                    ),
                    LLMResponse(
                        content="done",
                        usage={"total_tokens": 5},
                        model="fixture-model",
                    ),
                ]
            ),
            tools=FakeTools(),
            workspace=workspace,
            sandbox=object(),
            tracer=recorder,
        )

        result = await runtime.start(
            {"goal": "annotate one tool step"},
            run_id="run-annot",
            trace_id=trace_id,
        )
        await recorder.close(
            trace_id, "COMPLETED", workspace.current_head()
        )
    finally:
        store.close()

    assert result.status == RunState.COMPLETED
    spans = _read_spans(tmp_path, trace_id)
    tool_span = next(span for span in spans if span["type"] == "TOOL_EXEC")
    llm_span = next(
        span
        for span in spans
        if span["type"] == "LLM_CALL"
        and (span["output"] or {}).get("content") == "done"
    )

    assert tool_span["output"]["ok"] is True
    assert tool_span["output"]["data"]["args"] == {"text": "hello"}
    assert tool_span["attributes"]["step_id"] == "c0"
    assert tool_span["attributes"]["tool_call_seq"] == 1
    assert tool_span["attributes"]["args_hash"] == (
        "cbbbdcd27692344de5dbab3abcaba413fb0f45307267de7081401576df1cb176"
    )
    assert tool_span["workspace_commit_before"] == "base-commit"
    assert tool_span["workspace_commit_after"] == "base-commit"

    assert llm_span["output"]["content"] == "done"
    assert llm_span["output"]["model"] == "fixture-model"
    assert llm_span["output"]["usage"] == {"total_tokens": 5}
    assert llm_span["output"]["tool_calls"] == []
    assert llm_span["token_usage"] == {"total_tokens": 5}


class _RaisingTools(FakeTools):
    async def execute(self, name: str, args: dict, ctx) -> None:
        self.executions.append(name)
        raise HarnessError("tool_boom", "exploded while running tool")


class _BlockingOnceTools(FakeTools):
    def __init__(self) -> None:
        super().__init__()
        self.blocked = asyncio.Event()
        self.calls = 0

    async def execute(self, name: str, args: dict, ctx):
        self.calls += 1
        if self.calls == 1:
            self.blocked.set()
            await asyncio.Event().wait()
        return await super().execute(name, args, ctx)


class _BlockingSecondLLM:
    def __init__(self) -> None:
        self.calls = 0
        self.blocked = asyncio.Event()

    async def complete(self, messages, tools, *, run_id: str, step_id: str):
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(
                tool_calls=[
                    {"id": "t1", "name": "echo", "arguments": {"n": 1}}
                ],
                usage={"total_tokens": 2},
            )
        self.blocked.set()
        await asyncio.Event().wait()


async def test_failed_tool_span_has_error_marker_without_seq(
    tmp_path: Path,
) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-fail", "ws-fail", "base")
    store = SQLiteStateStore(tmp_path / "state.db")
    workspace = FakeWorkspace()
    try:
        runtime = HarnessRuntime(
            store=store,
            llm=ScriptedLLM(
                [
                    LLMResponse(
                        tool_calls=[
                            {
                                "id": "t1",
                                "name": "echo",
                                "arguments": {"text": "hello"},
                            }
                        ]
                    )
                ]
            ),
            tools=_RaisingTools(),
            workspace=workspace,
            sandbox=object(),
            tracer=recorder,
        )
        result = await runtime.start(
            {"goal": "failing tool"},
            run_id="run-fail",
            trace_id=trace_id,
        )
        await recorder.close(
            trace_id, "FAILED", workspace.current_head()
        )
    finally:
        store.close()

    assert result.status == RunState.FAILED
    assert result.error_code == "tool_boom"
    tool_span = next(
        span
        for span in _read_spans(tmp_path, trace_id)
        if span["type"] == "TOOL_EXEC"
    )
    assert tool_span["status"] == "error"
    assert tool_span["output"]["ok"] is False
    assert tool_span["output"]["error_code"] == "tool_execution_failed"
    assert "exploded" in tool_span["output"]["error"]
    assert tool_span["attributes"]["step_id"] == "t1"
    assert tool_span["attributes"]["args_hash"] == (
        "cbbbdcd27692344de5dbab3abcaba413fb0f45307267de7081401576df1cb176"
    )
    assert "tool_call_seq" not in tool_span["attributes"]
    assert tool_span["workspace_commit_before"] == "base-commit"
    assert tool_span["workspace_commit_after"] == "base-commit"


async def test_interrupted_tool_has_no_seq_and_next_success_is_one(
    tmp_path: Path,
) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-int", "ws-int", "base")
    store = SQLiteStateStore(tmp_path / "state.db")
    workspace = FakeWorkspace()
    tools = _BlockingOnceTools()
    try:
        runtime = HarnessRuntime(
            store=store,
            llm=ScriptedLLM(
                [
                    LLMResponse(
                        tool_calls=[
                            {
                                "id": "t1",
                                "name": "echo",
                                "arguments": {"n": 1},
                            }
                        ]
                    ),
                    LLMResponse(
                        tool_calls=[
                            {
                                "id": "t2",
                                "name": "echo",
                                "arguments": {"n": 2},
                            }
                        ]
                    ),
                    LLMResponse(content="done"),
                ]
            ),
            tools=tools,
            workspace=workspace,
            sandbox=object(),
            tracer=recorder,
        )
        task = asyncio.create_task(
            runtime.start(
                {"goal": "interrupt one tool"},
                run_id="run-int",
                trace_id=trace_id,
            )
        )
        await asyncio.wait_for(tools.blocked.wait(), timeout=10)
        await runtime.interrupt(
            "run-int",
            InterruptRequest(
                instruction="stop here",
                mode=InterruptMode.APPEND_CONSTRAINT,
            ),
        )
        result = await asyncio.wait_for(task, timeout=30)
        await recorder.close(
            trace_id, "COMPLETED", workspace.current_head()
        )
    finally:
        store.close()

    assert result.status == RunState.COMPLETED
    assert result.tool_calls == 1
    spans = _read_spans(tmp_path, trace_id)
    interrupted = [
        span
        for span in spans
        if span["type"] == "TOOL_EXEC" and span["status"] == "cancelled"
    ]
    successful = [
        span
        for span in spans
        if span["type"] == "TOOL_EXEC" and span["status"] == "ok"
    ]
    assert len(interrupted) == 1
    assert interrupted[0]["output"] == {
        "interrupted": True,
        "error_code": "interrupted",
    }
    assert interrupted[0]["attributes"]["step_id"] == "t1"
    assert "tool_call_seq" not in interrupted[0]["attributes"]
    assert len(successful) == 1
    assert successful[0]["attributes"]["step_id"] == "t2"
    assert successful[0]["attributes"]["tool_call_seq"] == 1


async def test_resume_assigns_next_tool_ordinal(tmp_path: Path) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace(
        "run-resume", "ws-resume", "base"
    )
    store = SQLiteStateStore(tmp_path / "state.db")
    workspace = FakeWorkspace()
    first_llm = _BlockingSecondLLM()
    try:
        first = HarnessRuntime(
            store=store,
            llm=first_llm,
            tools=FakeTools(),
            workspace=workspace,
            sandbox=object(),
            tracer=recorder,
        )
        task = asyncio.create_task(
            first.start(
                {"goal": "resume ordinals"},
                run_id="run-resume",
                trace_id=trace_id,
            )
        )
        await asyncio.wait_for(first_llm.blocked.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        second = HarnessRuntime(
            store=store,
            llm=ScriptedLLM(
                [
                    LLMResponse(
                        tool_calls=[
                            {
                                "id": "t2",
                                "name": "echo",
                                "arguments": {"n": 2},
                            }
                        ]
                    ),
                    LLMResponse(content="done"),
                ]
            ),
            tools=FakeTools(),
            workspace=workspace,
            sandbox=object(),
            tracer=recorder,
        )
        result = await asyncio.wait_for(
            second.resume("run-resume"), timeout=30
        )
        await recorder.close(
            trace_id, "COMPLETED", workspace.current_head()
        )
    finally:
        store.close()

    assert result.status == RunState.COMPLETED
    spans = _read_spans(tmp_path, trace_id)
    successful = [
        span
        for span in spans
        if span["type"] == "TOOL_EXEC" and span["status"] == "ok"
    ]
    assert [
        span["attributes"]["tool_call_seq"] for span in successful
    ] == [1, 2]
    assert [
        span["attributes"]["step_id"] for span in successful
    ] == ["t1", "t2"]
    seqs = [span["attributes"]["tool_call_seq"] for span in successful]
    assert len(seqs) == len(set(seqs))


async def test_empty_llm_usage_records_none_token_usage(
    tmp_path: Path,
) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-usage", "ws-usage", "base")
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        runtime = HarnessRuntime(
            store=store,
            llm=ScriptedLLM([LLMResponse(content="done")]),
            tools=FakeTools(),
            workspace=FakeWorkspace(),
            sandbox=object(),
            tracer=recorder,
        )
        await runtime.start(
            {"goal": "no usage"},
            run_id="run-usage",
            trace_id=trace_id,
        )
        await recorder.close(trace_id, "COMPLETED", "base-commit")
    finally:
        store.close()

    llm_span = next(
        span
        for span in _read_spans(tmp_path, trace_id)
        if span["type"] == "LLM_CALL"
    )
    assert llm_span["token_usage"] is None
    assert llm_span["output"]["usage"] == {}


async def test_tool_span_parent_is_the_tool_call_llm_span(
    tmp_path: Path,
) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace(
        "run-parent", "ws-parent", "base"
    )
    store = SQLiteStateStore(tmp_path / "state.db")
    workspace = FakeWorkspace()
    try:
        runtime = HarnessRuntime(
            store=store,
            llm=ScriptedLLM(
                [
                    LLMResponse(
                        tool_calls=[
                            {
                                "id": "c0",
                                "name": "echo",
                                "arguments": {"text": "hello"},
                            }
                        ]
                    ),
                    LLMResponse(content="done"),
                ]
            ),
            tools=FakeTools(),
            workspace=workspace,
            sandbox=object(),
            tracer=recorder,
        )
        result = await runtime.start(
            {"goal": "causal parent"},
            run_id="run-parent",
            trace_id=trace_id,
        )
        await recorder.close(
            trace_id, "COMPLETED", workspace.current_head()
        )
    finally:
        store.close()

    assert result.status == RunState.COMPLETED
    spans = _read_spans(tmp_path, trace_id)
    llm_spans = [span for span in spans if span["type"] == "LLM_CALL"]
    tool_call_llm = next(
        span
        for span in llm_spans
        if (span.get("output") or {}).get("tool_calls")
    )
    final_llm = next(
        span
        for span in llm_spans
        if (span.get("output") or {}).get("content") == "done"
        and not (span.get("output") or {}).get("tool_calls")
    )
    tool_spans = [span for span in spans if span["type"] == "TOOL_EXEC"]

    assert tool_spans
    assert all(
        span["parent_span_id"] is not None for span in tool_spans
    )
    assert all(
        span["parent_span_id"] == tool_call_llm["span_id"]
        for span in tool_spans
    )
    assert tool_spans[0]["parent_span_id"] != final_llm["span_id"]


async def test_llm_span_records_context_size_and_pre_compaction_messages(
    tmp_path: Path,
) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace(
        "run-context", "ws-context", "base"
    )
    store = SQLiteStateStore(tmp_path / "state.db")
    goal = "measure the context window"
    try:
        runtime = HarnessRuntime(
            store=store,
            llm=ScriptedLLM([LLMResponse(content="done")]),
            tools=FakeTools(),
            workspace=FakeWorkspace(),
            sandbox=object(),
            tracer=recorder,
        )
        await runtime.start(
            {"goal": goal},
            run_id="run-context",
            trace_id=trace_id,
        )
        await recorder.close(trace_id, "COMPLETED", "base-commit")
    finally:
        store.close()

    llm_span = next(
        span
        for span in _read_spans(tmp_path, trace_id)
        if span["type"] == "LLM_CALL"
    )
    assert llm_span["context_tokens_before"] is not None
    assert llm_span["context_tokens_after"] is not None
    assert llm_span["context_tokens_before"] > 0
    assert llm_span["context_tokens_after"] > 0
    assert {"role": "user", "content": goal} in llm_span["input"]["messages"]


async def test_llm_span_uses_compactor_reported_token_counts(
    tmp_path: Path,
) -> None:
    class _TokenCompactor:
        async def compact(self, run_id: str, messages: list[dict]):
            return SimpleNamespace(
                tokens_before=100,
                tokens_after=40,
                dropped_span_ids=["old-span"],
                summary_span_ids=["summary-span"],
                messages=list(messages),
            )

    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace(
        "run-compact", "ws-compact", "base"
    )
    store = SQLiteStateStore(tmp_path / "state.db")
    goal = "compact the context"
    try:
        runtime = HarnessRuntime(
            store=store,
            llm=ScriptedLLM([LLMResponse(content="done")]),
            tools=FakeTools(),
            workspace=FakeWorkspace(),
            sandbox=object(),
            compactor=_TokenCompactor(),
            tracer=recorder,
        )
        await runtime.start(
            {"goal": goal},
            run_id="run-compact",
            trace_id=trace_id,
        )
        await recorder.close(trace_id, "COMPLETED", "base-commit")
    finally:
        store.close()

    llm_span = next(
        span
        for span in _read_spans(tmp_path, trace_id)
        if span["type"] == "LLM_CALL"
    )
    assert llm_span["context_tokens_before"] == 100
    assert llm_span["context_tokens_after"] == 40
    assert {"role": "user", "content": goal} in llm_span["input"]["messages"]
