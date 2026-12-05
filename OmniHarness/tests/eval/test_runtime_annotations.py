"""Runtime -> trace annotation seam (P4 Task 3, slice A).

The real runtime and the real recorder/SQLite store are used; only the tool
registry and the LLM are boundary fakes.  The assertions are on the persisted
JSONL, i.e. exactly what a later replay reads.
"""

from __future__ import annotations

import json
from pathlib import Path

from eval.recorder import TraceRecorder
from runtime.engine import HarnessRuntime
from runtime.models import LLMResponse, RunState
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
