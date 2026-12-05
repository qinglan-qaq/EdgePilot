from __future__ import annotations

import asyncio
import json
import logging
import threading
from copy import deepcopy
from pathlib import Path

import pytest
from pydantic import ValidationError

from eval.recorder import TraceRecorder, TraceRecorderError, redact
from runtime.engine import HarnessRuntime
from runtime.models import LLMResponse, RunState
from runtime.state_store import SQLiteStateStore
from tests.runtime.support import FakeTools, ScriptedLLM


class _EventFlushStream:
    """File wrapper that exposes an event whenever the writer flushes."""

    def __init__(self, raw, flushed: asyncio.Event) -> None:
        self._raw = raw
        self.flushed = flushed

    def write(self, data: str) -> int:
        return self._raw.write(data)

    def flush(self) -> None:
        self._raw.flush()
        self.flushed.set()

    def close(self) -> None:
        self._raw.close()


class _FailingFlushStream:
    """File wrapper that fails at the flush boundary."""

    def __init__(self, raw) -> None:
        self._raw = raw

    def write(self, data: str) -> int:
        return self._raw.write(data)

    def flush(self) -> None:
        raise OSError("injected flush failure")

    def close(self) -> None:
        self._raw.close()


class _CancellingFlushStream:
    """File wrapper that cancels the close task from the writer's flush."""

    def __init__(self, raw, close_task_holder: dict) -> None:
        self._raw = raw
        self._close_task_holder = close_task_holder

    def write(self, data: str) -> int:
        return self._raw.write(data)

    def flush(self) -> None:
        self._raw.flush()
        task = self._close_task_holder.get("task")
        if task is not None and not task.done():
            task.cancel()

    def close(self) -> None:
        self._raw.close()


def _read_spans(root: Path, trace_id: str) -> list[dict]:
    text = (root / trace_id / "spans.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _read_manifest(root: Path, trace_id: str) -> dict:
    return json.loads((root / trace_id / "manifest.json").read_text(encoding="utf-8"))


async def test_records_span_tree_with_commits(tmp_path: Path) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-1", "ws1", "base")

    initial = _read_manifest(tmp_path, trace_id)
    assert initial["trace_id"] == trace_id
    assert initial["run_id"] == "run-1"
    assert initial["workspace_id"] == "ws1"
    assert initial["initial_commit"] == "base"
    assert initial["final_commit"] is None
    assert initial["status"] == "RUNNING"
    assert initial["end_time"] is None
    assert (tmp_path / trace_id / "artifacts").is_dir()

    async with recorder.span(
        trace_id, "LLM_CALL", "plan", input={"step": 1}
    ) as parent:
        parent.token_usage = {"prompt_tokens": 10, "completion_tokens": 4}
        parent.context_tokens_before = 100
        parent.context_tokens_after = 80
        parent.attributes["phase"] = "plan"
        async with recorder.span(
            trace_id,
            "TOOL_EXEC",
            "echo",
            parent_span_id=parent.span_id,
            input={"x": 1},
        ) as child:
            child.output = {"ok": True}
            child.workspace_commit_before = "base"
            child.workspace_commit_after = "after"

    await recorder.close(trace_id, "COMPLETED", "after")

    spans = _read_spans(tmp_path, trace_id)
    assert len(spans) == 2
    child_record = next(span for span in spans if span["name"] == "echo")
    parent_record = next(span for span in spans if span["name"] == "plan")

    assert child_record["type"] == "TOOL_EXEC"
    assert child_record["status"] == "ok"
    assert child_record["input"] == {"x": 1}
    assert child_record["output"] == {"ok": True}
    assert child_record["workspace_commit_before"] == "base"
    assert child_record["workspace_commit_after"] == "after"
    assert child_record["parent_span_id"] == parent_record["span_id"]

    assert parent_record["type"] == "LLM_CALL"
    assert parent_record["parent_span_id"] is None
    assert parent_record["token_usage"] == {
        "prompt_tokens": 10,
        "completion_tokens": 4,
    }
    assert parent_record["context_tokens_before"] == 100
    assert parent_record["context_tokens_after"] == 80
    assert parent_record["attributes"] == {"phase": "plan"}
    assert parent_record["duration_ms"] >= 0

    manifest = _read_manifest(tmp_path, trace_id)
    assert manifest["status"] == "COMPLETED"
    assert manifest["final_commit"] == "after"
    assert manifest["end_time"] is not None


async def test_concurrent_traces_write_only_their_own_files(
    tmp_path: Path,
) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_a = await recorder.start_trace("run-a", "ws", "base")
    trace_b = await recorder.start_trace("run-b", "ws", "base")
    barrier = asyncio.Barrier(2)

    async def run_trace(trace_id: str, tag: str) -> None:
        for index in range(3):
            async with recorder.span(
                trace_id, "TOOL_EXEC", f"{tag}-{index}", input={"tag": tag}
            ) as span:
                span.output = {"index": index}
                # Hold both traces open at the same time so a shared queue or
                # writer would cross the trace boundary.
                await barrier.wait()

    await asyncio.gather(
        run_trace(trace_a, "a"),
        run_trace(trace_b, "b"),
    )
    await asyncio.gather(
        recorder.close(trace_a, "COMPLETED", "after-a"),
        recorder.close(trace_b, "COMPLETED", "after-b"),
    )

    spans_a = _read_spans(tmp_path, trace_a)
    spans_b = _read_spans(tmp_path, trace_b)
    assert {span["trace_id"] for span in spans_a} == {trace_a}
    assert {span["trace_id"] for span in spans_b} == {trace_b}
    assert [span["name"] for span in spans_a] == ["a-0", "a-1", "a-2"]
    assert [span["name"] for span in spans_b] == ["b-0", "b-1", "b-2"]
    assert _read_manifest(tmp_path, trace_a)["final_commit"] == "after-a"
    assert _read_manifest(tmp_path, trace_b)["final_commit"] == "after-b"


async def test_record_event_appears_as_typed_span(tmp_path: Path) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-1", "ws", "base")

    await recorder.record_event(
        trace_id, "CONTEXT_COMPACTED", {"before": 10, "after": 6}
    )
    await recorder.close(trace_id, "COMPLETED", "base")

    spans = _read_spans(tmp_path, trace_id)
    assert len(spans) == 1
    event = spans[0]
    assert event["type"] == "STATE_TRANSITION"
    assert event["name"] == "CONTEXT_COMPACTED"
    assert event["input"] == {
        "event_type": "CONTEXT_COMPACTED",
        "payload": {"before": 10, "after": 6},
    }
    assert event["attributes"]["event_type"] == "CONTEXT_COMPACTED"
    assert event["status"] == "ok"
    assert event["duration_ms"] >= 0


async def test_close_flushes_all_spans_before_manifest(tmp_path: Path) -> None:
    # A very long interval means only flush()/close() can persist the buffer.
    recorder = TraceRecorder(tmp_path, batch_size=100, flush_interval_ms=60_000)
    trace_id = await recorder.start_trace("run-1", "ws", "base")

    for index in range(5):
        async with recorder.span(trace_id, "STATE_TRANSITION", f"s{index}"):
            pass

    await recorder.flush()
    before_close = _read_spans(tmp_path, trace_id)
    assert [span["name"] for span in before_close] == [f"s{i}" for i in range(5)]

    for index in range(5, 25):
        async with recorder.span(trace_id, "STATE_TRANSITION", f"s{index}"):
            pass

    await recorder.close(trace_id, "COMPLETED", "base")

    after_close = _read_spans(tmp_path, trace_id)
    assert [span["name"] for span in after_close] == [f"s{i}" for i in range(25)]
    assert _read_manifest(tmp_path, trace_id)["status"] == "COMPLETED"


async def test_exception_in_span_marks_error_and_reraises(tmp_path: Path) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-1", "ws", "base")

    with pytest.raises(RuntimeError, match="boom"):
        async with recorder.span(trace_id, "TOOL_EXEC", "explode") as span:
            span.output = {"partial": True}
            raise RuntimeError("boom")

    await recorder.close(trace_id, "FAILED", None)

    spans = _read_spans(tmp_path, trace_id)
    assert len(spans) == 1
    assert spans[0]["status"] == "error"
    assert spans[0]["output"] == {"partial": True}
    assert _read_manifest(tmp_path, trace_id)["status"] == "FAILED"


async def test_cancelled_span_marks_cancelled_and_reraises(tmp_path: Path) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-1", "ws", "base")

    with pytest.raises(asyncio.CancelledError):
        async with recorder.span(trace_id, "INTERRUPT", "cancel"):
            raise asyncio.CancelledError()

    await recorder.close(trace_id, "FAILED", None)
    spans = _read_spans(tmp_path, trace_id)
    assert spans[0]["status"] == "cancelled"


async def test_nested_spans_preserve_parent_ids(tmp_path: Path) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-1", "ws", "base")

    async with recorder.span(trace_id, "STATE_TRANSITION", "outer") as outer:
        async with recorder.span(
            trace_id,
            "LLM_CALL",
            "middle",
            parent_span_id=outer.span_id,
        ) as middle:
            async with recorder.span(
                trace_id,
                "TOOL_EXEC",
                "inner",
                parent_span_id=middle.span_id,
            ):
                pass

    await recorder.close(trace_id, "COMPLETED", "base")

    by_name = {span["name"]: span for span in _read_spans(tmp_path, trace_id)}
    assert by_name["outer"]["parent_span_id"] is None
    assert by_name["middle"]["parent_span_id"] == by_name["outer"]["span_id"]
    assert by_name["inner"]["parent_span_id"] == by_name["middle"]["span_id"]


async def test_line_order_is_deterministic_per_trace(tmp_path: Path) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-1", "ws", "base")

    for name in ("first", "second", "third"):
        async with recorder.span(trace_id, "SYNC_EVENT", name):
            pass
    async with recorder.span(trace_id, "STATE_TRANSITION", "outer") as outer:
        async with recorder.span(
            trace_id,
            "TOOL_EXEC",
            "inner",
            parent_span_id=outer.span_id,
        ):
            pass

    await recorder.close(trace_id, "COMPLETED", "base")

    names = [span["name"] for span in _read_spans(tmp_path, trace_id)]
    # Spans are emitted when they end: sequential spans keep their order and
    # nested spans follow post-order.
    assert names == ["first", "second", "third", "inner", "outer"]


async def test_p3_lowercase_span_types_are_canonicalized(tmp_path: Path) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-1", "ws", "base")

    aliases = [
        ("llm", "LLM_CALL"),
        ("llm_call", "LLM_CALL"),
        ("tool", "TOOL_EXEC"),
        ("tool_exec", "TOOL_EXEC"),
        ("state", "STATE_TRANSITION"),
        ("state_transition", "STATE_TRANSITION"),
        ("context", "STATE_TRANSITION"),
        ("compaction", "STATE_TRANSITION"),
        ("sync", "SYNC_EVENT"),
        ("sync_event", "SYNC_EVENT"),
        ("interrupt", "INTERRUPT"),
        ("merge", "MERGE_VERIFY"),
        ("merge_verify", "MERGE_VERIFY"),
    ]
    for alias, _ in aliases:
        async with recorder.span(trace_id, alias, f"span-{alias}"):
            pass
    await recorder.close(trace_id, "COMPLETED", "base")

    types = [span["type"] for span in _read_spans(tmp_path, trace_id)]
    assert types == [canonical for _, canonical in aliases]


async def test_unknown_span_type_rejects_span(tmp_path: Path) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-1", "ws", "base")

    with pytest.raises(ValidationError):
        async with recorder.span(trace_id, "NOT_A_SPAN_TYPE", "bad"):
            pass

    await recorder.close(trace_id, "COMPLETED", "base")
    assert _read_spans(tmp_path, trace_id) == []


async def test_unknown_trace_id_raises_on_every_entrypoint(
    tmp_path: Path,
) -> None:
    recorder = TraceRecorder(tmp_path)

    with pytest.raises(KeyError):
        async with recorder.span("missing", "TOOL_EXEC", "echo"):
            pass
    with pytest.raises(KeyError):
        await recorder.record_event("missing", "EVENT", {})
    with pytest.raises(KeyError):
        await recorder.close("missing", "COMPLETED", None)


async def test_payloads_are_deep_copied_at_enqueue(tmp_path: Path) -> None:
    recorder = TraceRecorder(tmp_path, flush_interval_ms=60_000)
    trace_id = await recorder.start_trace("run-1", "ws", "base")

    span_input = {"x": 1}
    span_output = {"ok": True}
    span_tokens = {"prompt_tokens": 1}
    span_attributes = {"phase": "plan"}
    async with recorder.span(
        trace_id, "SYNC_EVENT", "echo", input=span_input
    ) as span:
        span.output = span_output
        span.token_usage = span_tokens
        span.attributes = span_attributes

    span_input["x"] = 99
    span_output["ok"] = False
    span_tokens["prompt_tokens"] = 99
    span_attributes["phase"] = "mutated"

    await recorder.close(trace_id, "COMPLETED", "base")
    record = _read_spans(tmp_path, trace_id)[0]
    assert record["input"] == {"x": 1}
    assert record["output"] == {"ok": True}
    assert record["token_usage"] == {"prompt_tokens": 1}
    assert record["attributes"] == {"phase": "plan"}


async def test_batch_size_triggers_flush(tmp_path: Path) -> None:
    flushed = asyncio.Event()

    def file_factory(path: Path) -> _EventFlushStream:
        return _EventFlushStream(
            path.open("a", encoding="utf-8"), flushed
        )

    recorder = TraceRecorder(
        tmp_path,
        batch_size=2,
        flush_interval_ms=60_000,
        file_factory=file_factory,
    )
    trace_id = await recorder.start_trace("run-1", "ws", "base")

    async with recorder.span(trace_id, "STATE_TRANSITION", "one"):
        pass
    async with recorder.span(trace_id, "STATE_TRANSITION", "two"):
        pass

    # The batch boundary, not close/flush()/the interval, must persist data.
    await asyncio.wait_for(flushed.wait(), timeout=2)
    assert [span["name"] for span in _read_spans(tmp_path, trace_id)] == [
        "one",
        "two",
    ]
    await recorder.close(trace_id, "COMPLETED", "base")


async def test_flush_interval_triggers_flush(tmp_path: Path) -> None:
    flushed = asyncio.Event()

    def file_factory(path: Path) -> _EventFlushStream:
        return _EventFlushStream(
            path.open("a", encoding="utf-8"), flushed
        )

    recorder = TraceRecorder(
        tmp_path,
        batch_size=100,
        flush_interval_ms=50,
        file_factory=file_factory,
    )
    trace_id = await recorder.start_trace("run-1", "ws", "base")

    async with recorder.span(trace_id, "STATE_TRANSITION", "one"):
        pass

    await asyncio.wait_for(flushed.wait(), timeout=2)
    assert [span["name"] for span in _read_spans(tmp_path, trace_id)] == ["one"]
    await recorder.close(trace_id, "COMPLETED", "base")


async def test_concurrent_duplicate_close_finalizes_once(tmp_path: Path) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-1", "ws", "base")
    async with recorder.span(trace_id, "TOOL_EXEC", "echo"):
        pass

    await asyncio.gather(
        recorder.close(trace_id, "COMPLETED", "after"),
        recorder.close(trace_id, "COMPLETED", "after"),
    )

    manifest = _read_manifest(tmp_path, trace_id)
    assert manifest["status"] == "COMPLETED"
    assert manifest["final_commit"] == "after"
    assert manifest["end_time"] is not None
    # A later caller observes the same already-finalized trace.
    await recorder.close(trace_id, "COMPLETED", "after")
    assert _read_manifest(tmp_path, trace_id) == manifest


async def test_write_failure_surfaces_typed_error_without_hanging(
    tmp_path: Path,
) -> None:
    def file_factory(path: Path) -> _FailingFlushStream:
        return _FailingFlushStream(path.open("a", encoding="utf-8"))

    recorder = TraceRecorder(
        tmp_path,
        flush_interval_ms=60_000,
        file_factory=file_factory,
    )
    trace_id = await recorder.start_trace("run-1", "ws", "base")
    async with recorder.span(trace_id, "TOOL_EXEC", "echo"):
        pass

    # The barrier path must also fail closed rather than leave flush waiting.
    with pytest.raises(TraceRecorderError):
        await asyncio.wait_for(recorder.flush(), timeout=2)

    with pytest.raises(TraceRecorderError):
        await asyncio.wait_for(
            recorder.close(trace_id, "COMPLETED", "base"), timeout=2
        )

    # The manifest is still finalized, and a duplicate close does not hang.
    manifest = _read_manifest(tmp_path, trace_id)
    assert manifest["status"] == "COMPLETED"
    assert manifest["dropped_spans"] >= 1
    with pytest.raises(TraceRecorderError):
        await asyncio.wait_for(
            recorder.close(trace_id, "COMPLETED", "base"), timeout=2
        )


async def test_close_flush_failure_accounts_for_every_buffered_span(
    tmp_path: Path,
) -> None:
    def file_factory(path: Path) -> _FailingFlushStream:
        return _FailingFlushStream(path.open("a", encoding="utf-8"))

    recorder = TraceRecorder(
        tmp_path,
        batch_size=2,
        flush_interval_ms=60_000,
        file_factory=file_factory,
    )
    trace_id = await recorder.start_trace("run-1", "ws", "base")
    async with recorder.span(trace_id, "TOOL_EXEC", "one"):
        pass
    async with recorder.span(trace_id, "TOOL_EXEC", "two"):
        pass

    with pytest.raises(TraceRecorderError):
        await asyncio.wait_for(
            recorder.close(trace_id, "COMPLETED", "base"), timeout=2
        )

    # Both buffered spans failed at the durability boundary; the manifest must
    # not pretend the trace was fully flushed.
    manifest = _read_manifest(tmp_path, trace_id)
    assert manifest["status"] == "COMPLETED"
    assert manifest["dropped_spans"] == 2


async def test_writer_open_failure_counts_late_spans_as_dropped(
    tmp_path: Path,
) -> None:
    open_failed = asyncio.Event()

    def file_factory(path: Path):
        open_failed.set()
        raise OSError("injected open failure")

    recorder = TraceRecorder(
        tmp_path,
        flush_interval_ms=60_000,
        file_factory=file_factory,
    )
    trace_id = await recorder.start_trace("run-1", "ws", "base")
    await asyncio.wait_for(open_failed.wait(), timeout=2)

    # Wait until the writer has actually stopped before enqueueing a span.
    with pytest.raises(TraceRecorderError):
        await asyncio.wait_for(recorder.flush(), timeout=2)

    async with recorder.span(trace_id, "TOOL_EXEC", "late"):
        pass

    with pytest.raises(TraceRecorderError, match="dropped") as excinfo:
        await asyncio.wait_for(
            recorder.close(trace_id, "COMPLETED", "base"), timeout=2
        )
    assert "1 spans dropped" in str(excinfo.value)
    assert _read_manifest(tmp_path, trace_id)["end_time"] is not None


async def test_caller_cancellation_finalizes_as_cancelled_and_reraises(
    tmp_path: Path,
) -> None:
    close_task_holder: dict = {}

    def file_factory(path: Path) -> _CancellingFlushStream:
        return _CancellingFlushStream(
            path.open("a", encoding="utf-8"), close_task_holder
        )

    recorder = TraceRecorder(
        tmp_path,
        batch_size=100,
        flush_interval_ms=60_000,
        file_factory=file_factory,
    )
    trace_id = await recorder.start_trace("run-1", "ws", "base")
    async with recorder.span(trace_id, "TOOL_EXEC", "echo"):
        pass

    close_task = asyncio.create_task(
        recorder.close(trace_id, "COMPLETED", "after")
    )
    close_task_holder["task"] = close_task

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(close_task, timeout=2)

    manifest = _read_manifest(tmp_path, trace_id)
    assert manifest["status"] == "CANCELLED"
    assert manifest["final_commit"] is None
    assert manifest["end_time"] is not None


# -- Task 2: redaction, backpressure and recorder fault isolation -------------


def test_redact_matches_sensitive_key_segments_case_insensitively() -> None:
    source = {
        "api_key": "a",
        "x-api-key": "b",
        "access_token": "c",
        "Authorization": "d",
        "client_secret": "e",
        "password": "f",
        "cookie": "g",
        "max_tokens": 1,
        "prompt_tokens": 2,
        "nested": ({"token": "h"},),
    }

    result = redact(source)

    assert result == {
        "api_key": "[REDACTED]",
        "x-api-key": "[REDACTED]",
        "access_token": "[REDACTED]",
        "Authorization": "[REDACTED]",
        "client_secret": "[REDACTED]",
        "password": "[REDACTED]",
        "cookie": "[REDACTED]",
        "max_tokens": 1,
        "prompt_tokens": 2,
        "nested": [{"token": "[REDACTED]"}],
    }


def test_redact_does_not_mutate_the_caller_object() -> None:
    source = {
        "api_key": "sk-live-1",
        "nested": {"status": "Bearer abc"},
        "items": [{"password": "hunter2"}],
    }
    before = deepcopy(source)

    redacted = redact(source)

    assert source == before
    assert redacted["api_key"] == "[REDACTED]"
    assert redacted["nested"]["status"] == "[REDACTED]"
    assert redacted["items"] == [{"password": "[REDACTED]"}]


def test_redact_redacts_exact_token_values() -> None:
    assert redact({"a": "sk-123", "b": "Bearer abc"}) == {
        "a": "[REDACTED]",
        "b": "[REDACTED]",
    }


async def test_redacts_secrets_in_span_input(tmp_path: Path) -> None:
    recorder = TraceRecorder(tmp_path, artifact_threshold_bytes=64)
    trace_id = await recorder.start_trace("run-1", "ws", "base")
    secret = "sk-live-SUPERSECRET0123456789"
    bearer = "Bearer bearer-SECRET-token"
    large = (
        f'context {secret} then {bearer} password=hunter2 '
        f'{{"api_key": "plainsecret"}} x_api_key=ARTIFACT_ALPHA '
        f"myapikey=ARTIFACT_BRAVO tokenValue=ARTIFACT_CHARLIE "
        f"secretValue=ARTIFACT_DELTA refreshToken=ARTIFACT_ECHO "
        f"idToken=ARTIFACT_FOXTROT authorizationHeader=ARTIFACT_GOLF "
        f"cookies=ARTIFACT_COOKIE secrets=ARTIFACT_SECRET "
        f"passwords=ARTIFACT_PASSWORD passwd=ARTIFACT_PASSWD "
        f"pwd=ARTIFACT_PWD max_tokens=100 " + "z" * 200
    )

    async with recorder.span(
        trace_id,
        "LLM_CALL",
        "plan",
        input={
            "api_key": secret,
            "nested": {"Authorization": bearer},
            "cookies": "cookie-plaintext",
            "secrets": "secret-plaintext",
            "passwords": "password-plaintext",
            "passwd": "passwd-plaintext",
            "pwd": "pwd-plaintext",
            "large": large,
            "prompt_tokens": 12,
            "max_tokens": 34,
        },
    ):
        pass
    await recorder.close(trace_id, "COMPLETED", "base")

    spans = _read_spans(tmp_path, trace_id)
    payload = spans[0]["input"]
    assert payload["api_key"] == "[REDACTED]"
    assert payload["nested"]["Authorization"] == "[REDACTED]"
    for key in ("cookies", "secrets", "passwords", "passwd", "pwd"):
        assert payload[key] == "[REDACTED]"
    assert payload["prompt_tokens"] == 12
    assert payload["max_tokens"] == 34
    marker = payload["large"]
    assert marker["artifact"].startswith("artifacts/")
    assert marker["bytes"] == len(large.encode("utf-8"))

    artifact_text = (
        tmp_path / trace_id / marker["artifact"]
    ).read_text(encoding="utf-8")
    raw_jsonl = (tmp_path / trace_id / "spans.jsonl").read_text(
        encoding="utf-8"
    )
    assert secret not in raw_jsonl
    assert bearer not in raw_jsonl
    for value in (
        "cookie-plaintext",
        "secret-plaintext",
        "password-plaintext",
        "passwd-plaintext",
        "pwd-plaintext",
    ):
        assert value not in raw_jsonl
    assert "sk-" not in artifact_text.lower()
    assert "bearer" not in artifact_text.lower()
    assert "hunter2" not in artifact_text
    assert "plainsecret" not in artifact_text
    for value in (
        "ARTIFACT_ALPHA",
        "ARTIFACT_BRAVO",
        "ARTIFACT_CHARLIE",
        "ARTIFACT_DELTA",
        "ARTIFACT_ECHO",
        "ARTIFACT_FOXTROT",
        "ARTIFACT_GOLF",
        "ARTIFACT_COOKIE",
        "ARTIFACT_SECRET",
        "ARTIFACT_PASSWORD",
        "ARTIFACT_PASSWD",
        "ARTIFACT_PWD",
    ):
        assert value not in artifact_text
    assert "max_tokens=100" in artifact_text


async def test_record_event_payload_is_redacted(tmp_path: Path) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-1", "ws", "base")

    await recorder.record_event(
        trace_id,
        "SYNC_EVENT",
        {
            "access_token": "sk-live-event-secret",
            "Authorization": "Bearer event-secret",
            "count": 2,
        },
    )
    await recorder.close(trace_id, "COMPLETED", "base")

    payload = _read_spans(tmp_path, trace_id)[0]["input"]["payload"]
    assert payload == {
        "access_token": "[REDACTED]",
        "Authorization": "[REDACTED]",
        "count": 2,
    }


async def test_backpressure_strips_large_attributes(tmp_path: Path) -> None:
    recorder = TraceRecorder(
        tmp_path,
        flush_interval_ms=60_000,
        max_pending_bytes=2048,
    )
    trace_id = await recorder.start_trace("run-1", "ws", "base")
    large = "x" * 8192

    async with recorder.span(trace_id, "TOOL_EXEC", "big") as span:
        span.attributes = {"phase": "tool", "blob": large}

    await recorder.close(trace_id, "COMPLETED", "base")

    spans = _read_spans(tmp_path, trace_id)
    assert len(spans) == 1
    attributes = spans[0]["attributes"]
    assert attributes["trace_backpressure"] is True
    assert "blob" not in attributes
    assert attributes["phase"] == "tool"
    raw_jsonl = (tmp_path / trace_id / "spans.jsonl").read_text(
        encoding="utf-8"
    )
    assert large not in raw_jsonl


async def test_artifact_write_failure_keeps_a_redacted_marker(
    tmp_path: Path,
) -> None:
    recorder = TraceRecorder(tmp_path, artifact_threshold_bytes=32)
    trace_id = await recorder.start_trace("run-1", "ws", "base")
    artifacts_dir = tmp_path / trace_id / "artifacts"
    artifacts_dir.rmdir()
    artifacts_dir.write_text("not a directory", encoding="utf-8")
    large = "prefix sk-live-FAILSECRET " + "q" * 100

    async with recorder.span(
        trace_id, "TOOL_EXEC", "big", input={"large": large}
    ):
        pass
    await recorder.close(trace_id, "COMPLETED", "base")

    raw_jsonl = (tmp_path / trace_id / "spans.jsonl").read_text(
        encoding="utf-8"
    )
    assert "sk-live-FAILSECRET" not in raw_jsonl
    marker = _read_spans(tmp_path, trace_id)[0]["input"]["large"]
    assert marker["artifact"] is None
    assert marker["bytes"] == len(large.encode("utf-8"))


async def test_safe_record_swallows_action_errors(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    recorder = TraceRecorder(tmp_path)

    async def explode() -> None:
        raise RuntimeError("injected recorder failure")

    with caplog.at_level(logging.WARNING):
        result = await recorder.safe_record(explode, trace_id="trace-1")

    assert result is None
    assert "trace_recorder_error" in caplog.text


async def test_safe_record_propagates_cancellation(tmp_path: Path) -> None:
    recorder = TraceRecorder(tmp_path)

    async def cancel() -> None:
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await recorder.safe_record(cancel)


async def test_recorder_failure_does_not_block_runtime(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    def file_factory(path: Path):
        raise OSError("injected open failure")

    recorder = TraceRecorder(
        tmp_path,
        flush_interval_ms=60_000,
        file_factory=file_factory,
    )
    trace_id = await recorder.start_trace("run-1", "ws", "base")
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        runtime = HarnessRuntime(
            store=store,
            llm=ScriptedLLM(
                [
                    LLMResponse(
                        tool_calls=[
                            {"id": "c0", "name": "echo", "arguments": {}}
                        ]
                    ),
                    LLMResponse(content="done"),
                ]
            ),
            tools=FakeTools(),
            workspace=object(),
            sandbox=object(),
            tracer=recorder,
        )

        with caplog.at_level(logging.WARNING):
            result = await runtime.start(
                {"goal": "one recorded step"},
                run_id="run-1",
                trace_id=trace_id,
            )
            try:
                await recorder.close(trace_id, "COMPLETED", None)
            except TraceRecorderError:
                pass

        assert result.status == RunState.COMPLETED
        assert "trace_recorder_error" in caplog.text
    finally:
        store.close()


# -- Review fix wave: camelCase keys, async artifacts, drops, flush ----------


def test_redact_camel_case_and_plural_sensitive_keys() -> None:
    source = {
        "accessToken": "a",
        "refreshToken": "b",
        "idToken": "c",
        "clientSecret": "d",
        "apiSecret": "e",
        "userPassword": "f",
        "sessionCookie": "g",
        "tokenValue": "h",
        "tokens": "i",
        "accessTokens": "j",
        "cookies": "k",
        "secrets": "l",
        "passwords": "m",
        "passwd": "n",
        "pwd": "o",
        "authorization_headers": "p",
        "max_tokens": 1,
        "prompt_tokens": 2,
        "completion_tokens": 3,
        "total_tokens": 4,
        "token_usage": 5,
    }

    result = redact(source)

    for key in (
        "accessToken",
        "refreshToken",
        "idToken",
        "clientSecret",
        "apiSecret",
        "userPassword",
        "sessionCookie",
        "tokenValue",
        "tokens",
        "accessTokens",
        "cookies",
        "secrets",
        "passwords",
        "passwd",
        "pwd",
        "authorization_headers",
    ):
        assert result[key] == "[REDACTED]"
    for key in (
        "max_tokens",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "token_usage",
    ):
        assert result[key] == source[key]


def test_redacts_embedded_identifier_key_values() -> None:
    text = (
        "x_api_key=ALPHA myapikey=BRAVO tokenValue=CHARLIE "
        "secretValue=DELTA refreshToken=ECHO idToken=FOXTROT "
        "authorizationHeader=GOLF accessToken=HOTEL clientSecret=INDIA "
        "cookies=COOKIE secrets=SECRET passwords=PASSWORD "
        "passwd=PASSWD pwd=PWD "
        'api_key="quoted secret" max_tokens=100'
    )

    result = redact(text)

    for value in (
        "ALPHA",
        "BRAVO",
        "CHARLIE",
        "DELTA",
        "ECHO",
        "FOXTROT",
        "GOLF",
        "HOTEL",
        "INDIA",
        "COOKIE",
        "SECRET",
        "PASSWORD",
        "PASSWD",
        "PWD",
        "quoted secret",
    ):
        assert value not in result
    assert "max_tokens=100" in result
    assert 'api_key="[REDACTED]"' in result


async def test_span_attributes_are_redacted_and_artifacted(
    tmp_path: Path,
) -> None:
    recorder = TraceRecorder(tmp_path, artifact_threshold_bytes=64)
    trace_id = await recorder.start_trace("run-1", "ws", "base")
    secret = "sk-live-ATTRSECRET"
    large = f"attributes {secret} " + "a" * 300

    async with recorder.span(trace_id, "TOOL_EXEC", "attrs") as span:
        span.attributes = {
            "api_key": secret,
            "large": large,
            "phase": "tool",
        }

    await recorder.close(trace_id, "COMPLETED", "base")

    attributes = _read_spans(tmp_path, trace_id)[0]["attributes"]
    assert attributes["api_key"] == "[REDACTED]"
    assert attributes["phase"] == "tool"
    marker = attributes["large"]
    assert marker["artifact"].startswith("artifacts/")
    artifact_text = (
        tmp_path / trace_id / marker["artifact"]
    ).read_text(encoding="utf-8")
    assert secret not in artifact_text


async def test_large_artifact_processing_does_not_block_event_loop(
    tmp_path: Path,
) -> None:
    recorder = TraceRecorder(tmp_path, artifact_threshold_bytes=32)
    trace_id = await recorder.start_trace("run-1", "ws", "base")
    span_exited = [False]
    observed: list[bool] = []

    async def ticker() -> None:
        observed.append(span_exited[0])

    async def run_span() -> None:
        async with recorder.span(
            trace_id,
            "TOOL_EXEC",
            "big",
            input={"large": "x" * 200_000},
        ):
            ticker_task = asyncio.create_task(ticker())
        span_exited[0] = True
        await ticker_task

    await run_span()
    await recorder.close(trace_id, "COMPLETED", "base")

    # The ticker must have run while the span was still finishing its
    # artifact write, not only after the context manager returned.
    assert observed == [False]


async def test_pending_budget_drop_fails_close_and_reports_manifest(
    tmp_path: Path,
) -> None:
    recorder = TraceRecorder(tmp_path, max_pending_bytes=10)
    trace_id = await recorder.start_trace("run-1", "ws", "base")

    async with recorder.span(trace_id, "TOOL_EXEC", "dropped"):
        pass

    with pytest.raises(TraceRecorderError, match="dropped"):
        await recorder.close(trace_id, "COMPLETED", "base")

    manifest = _read_manifest(tmp_path, trace_id)
    assert manifest["dropped_spans"] == 1


async def test_serialization_drop_fails_close_and_reports_manifest(
    tmp_path: Path,
) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-1", "ws", "base")

    async with recorder.span(
        trace_id, "TOOL_EXEC", "unserializable", input={"obj": object()}
    ):
        pass

    with pytest.raises(TraceRecorderError, match="dropped"):
        await recorder.close(trace_id, "COMPLETED", "base")

    manifest = _read_manifest(tmp_path, trace_id)
    assert manifest["dropped_spans"] == 1


async def test_backpressure_guards_non_dict_attributes(
    tmp_path: Path,
) -> None:
    recorder = TraceRecorder(tmp_path, max_pending_bytes=10)
    trace_id = await recorder.start_trace("run-1", "ws", "base")

    async with recorder.span(trace_id, "TOOL_EXEC", "attrs") as span:
        span.attributes = ["not-a-dict"]  # type: ignore[assignment]

    with pytest.raises(TraceRecorderError):
        await recorder.close(trace_id, "COMPLETED", "base")


async def test_transient_flush_failure_does_not_duplicate_spans(
    tmp_path: Path,
) -> None:
    class _TransientFlushStream:
        def __init__(self, raw) -> None:
            self._raw = raw
            self._fail_next = True

        def write(self, data: str) -> int:
            return self._raw.write(data)

        def flush(self) -> None:
            if self._fail_next:
                self._fail_next = False
                raise OSError("injected transient flush failure")
            self._raw.flush()

        def close(self) -> None:
            self._raw.close()

    def file_factory(path: Path) -> _TransientFlushStream:
        return _TransientFlushStream(path.open("a", encoding="utf-8"))

    recorder = TraceRecorder(
        tmp_path,
        batch_size=1,
        flush_interval_ms=60_000,
        file_factory=file_factory,
    )
    trace_id = await recorder.start_trace("run-1", "ws", "base")

    async with recorder.span(trace_id, "STATE_TRANSITION", "one"):
        pass
    with pytest.raises(TraceRecorderError):
        await asyncio.wait_for(recorder.flush(), timeout=2)

    async with recorder.span(trace_id, "STATE_TRANSITION", "two"):
        pass
    with pytest.raises(TraceRecorderError, match="dropped") as excinfo:
        await asyncio.wait_for(
            recorder.close(trace_id, "COMPLETED", "base"), timeout=2
        )

    names = [span["name"] for span in _read_spans(tmp_path, trace_id)]
    assert "one" in names
    assert len(names) == len(set(names))
    assert _read_manifest(tmp_path, trace_id)["dropped_spans"] >= 1
    assert "spans dropped" in str(excinfo.value)


async def test_start_trace_wraps_filesystem_failures(tmp_path: Path) -> None:
    root = tmp_path / "not-a-directory"
    root.write_text("x", encoding="utf-8")
    recorder = TraceRecorder(root)

    with pytest.raises(TraceRecorderError):
        await recorder.start_trace("run-1", "ws", "base")


def test_eval_package_exports_redact_and_has_trace() -> None:
    import eval as eval_package

    assert eval_package.redact is redact
    assert hasattr(eval_package.TraceRecorder, "has_trace")


async def test_runtime_survives_unknown_trace_id(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    recorder = TraceRecorder(tmp_path)
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        runtime = HarnessRuntime(
            store=store,
            llm=ScriptedLLM([LLMResponse(content="done")]),
            tools=FakeTools(),
            workspace=object(),
            sandbox=object(),
            tracer=recorder,
        )

        with caplog.at_level(logging.WARNING):
            result = await runtime.start(
                {"goal": "no trace"}, trace_id="missing-trace"
            )

        assert result.status == RunState.COMPLETED
        assert "trace_recorder_error" in caplog.text
        with pytest.raises(KeyError):
            async with recorder.span(
                "missing-trace", "TOOL_EXEC", "direct"
            ):
                pass
    finally:
        store.close()


async def test_runtime_survives_closed_trace_id(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-1", "ws", "base")
    await recorder.close(trace_id, "COMPLETED", "base")
    store = SQLiteStateStore(tmp_path / "state.db")
    try:
        runtime = HarnessRuntime(
            store=store,
            llm=ScriptedLLM([LLMResponse(content="done")]),
            tools=FakeTools(),
            workspace=object(),
            sandbox=object(),
            tracer=recorder,
        )

        with caplog.at_level(logging.WARNING):
            result = await runtime.start(
                {"goal": "closed trace"},
                run_id="run-closed",
                trace_id=trace_id,
            )

        assert result.status == RunState.COMPLETED
        assert "trace_recorder_error" in caplog.text
    finally:
        store.close()


async def _wait_until(predicate, *, timeout: float = 10.0) -> None:
    """Yield until ``predicate`` is true; bounded and sleep-free."""
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0)

    await asyncio.wait_for(poll(), timeout=timeout)


def _blocking_artifact_writer(started, release):
    def write(path: Path, text: str) -> None:
        started.set()
        if not release.wait(timeout=10):
            raise TimeoutError("artifact writer was not released")
        path.write_text(text, encoding="utf-8")

    return write


async def test_close_waits_for_inflight_large_enqueue(
    tmp_path: Path,
) -> None:
    started = threading.Event()
    release = threading.Event()
    recorder = TraceRecorder(
        tmp_path,
        artifact_threshold_bytes=1024,
        flush_interval_ms=60_000,
        artifact_writer=_blocking_artifact_writer(started, release),
    )
    trace_id = await recorder.start_trace("run-1", "ws", "base")
    large = "y" * (5 * 1024 * 1024)

    async def run_span() -> None:
        async with recorder.span(
            trace_id, "TOOL_EXEC", "big", input={"large": large}
        ):
            pass

    span_task = asyncio.create_task(run_span())
    try:
        assert await asyncio.to_thread(started.wait, 10)

        close_task = asyncio.create_task(
            recorder.close(trace_id, "COMPLETED", "base")
        )
        await _wait_until(lambda: not recorder.has_trace(trace_id))
        assert not close_task.done()

        with pytest.raises(RuntimeError):
            async with recorder.span(trace_id, "STATE_TRANSITION", "late"):
                pass

        release.set()
        await asyncio.wait_for(close_task, timeout=30)
        await span_task
    finally:
        release.set()

    names = [span["name"] for span in _read_spans(tmp_path, trace_id)]
    assert names == ["big"]
    assert _read_manifest(tmp_path, trace_id)["dropped_spans"] == 0
    assert (tmp_path / trace_id / "artifacts").is_dir()


async def test_flush_waits_for_inflight_large_enqueue(
    tmp_path: Path,
) -> None:
    started = threading.Event()
    release = threading.Event()
    recorder = TraceRecorder(
        tmp_path,
        artifact_threshold_bytes=1024,
        flush_interval_ms=60_000,
        artifact_writer=_blocking_artifact_writer(started, release),
    )
    trace_id = await recorder.start_trace("run-1", "ws", "base")
    large = "z" * (1024 * 1024)

    async def run_span() -> None:
        async with recorder.span(
            trace_id, "TOOL_EXEC", "big", input={"large": large}
        ):
            pass

    span_task = asyncio.create_task(run_span())
    try:
        assert await asyncio.to_thread(started.wait, 10)

        flush_task = asyncio.create_task(recorder.flush())
        await asyncio.sleep(0)
        assert not flush_task.done()

        release.set()
        await asyncio.wait_for(flush_task, timeout=30)
        await span_task
    finally:
        release.set()

    names = [span["name"] for span in _read_spans(tmp_path, trace_id)]
    assert names == ["big"]
    await recorder.close(trace_id, "COMPLETED", "base")


async def test_cancelled_close_before_finalization_finalizes_cancelled(
    tmp_path: Path,
) -> None:
    started = threading.Event()
    release = threading.Event()
    recorder = TraceRecorder(
        tmp_path,
        artifact_threshold_bytes=1024,
        flush_interval_ms=60_000,
        artifact_writer=_blocking_artifact_writer(started, release),
    )
    trace_id = await recorder.start_trace("run-1", "ws", "base")
    large = "q" * (1024 * 1024)

    async def run_span() -> None:
        async with recorder.span(
            trace_id, "TOOL_EXEC", "big", input={"large": large}
        ):
            pass

    span_task = asyncio.create_task(run_span())
    try:
        assert await asyncio.to_thread(started.wait, 10)

        close_task = asyncio.create_task(
            recorder.close(trace_id, "COMPLETED", "base")
        )
        await _wait_until(lambda: not recorder.has_trace(trace_id))
        close_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await close_task
    finally:
        release.set()

    await span_task

    manifest = _read_manifest(tmp_path, trace_id)
    assert manifest["status"] == "CANCELLED"
    assert manifest["final_commit"] is None
    assert manifest["end_time"] is not None
    assert _read_spans(tmp_path, trace_id) == []
    with pytest.raises(asyncio.CancelledError):
        await recorder.close(trace_id, "COMPLETED", "base")


# -- Review fix wave 2: recorder-owned tool ordinals -------------------------


async def test_recorder_overrides_duplicate_tool_ordinals(tmp_path: Path) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-seq", "ws-seq", "base")

    for _ in range(2):
        async with recorder.span(
            trace_id,
            "TOOL_EXEC",
            "echo",
            input={"arguments": {"a": 1}},
        ) as span:
            span.attributes = {"tool_call_seq": 7}
            span.output = {"ok": True}

    await recorder.close(trace_id, "COMPLETED", "base")
    spans = _read_spans(tmp_path, trace_id)
    assert [
        span["attributes"]["tool_call_seq"] for span in spans
    ] == [1, 2]


async def test_non_ok_tool_spans_do_not_consume_ordinals(
    tmp_path: Path,
) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-seq", "ws-seq", "base")

    with pytest.raises(asyncio.CancelledError):
        async with recorder.span(trace_id, "TOOL_EXEC", "cancelled"):
            raise asyncio.CancelledError()

    with pytest.raises(RuntimeError):
        async with recorder.span(trace_id, "TOOL_EXEC", "failed") as span:
            span.output = {"ok": False}
            raise RuntimeError("boom")

    async with recorder.span(trace_id, "TOOL_EXEC", "no-output"):
        pass

    async with recorder.span(
        trace_id,
        "TOOL_EXEC",
        "ok",
        input={"arguments": {"a": 1}},
    ) as span:
        span.output = {"ok": True}

    await recorder.close(trace_id, "COMPLETED", "base")
    spans = _read_spans(tmp_path, trace_id)
    assert [span["status"] for span in spans] == [
        "cancelled",
        "error",
        "ok",
        "ok",
    ]
    for span in spans[:3]:
        assert "tool_call_seq" not in span["attributes"]
    assert spans[3]["attributes"]["tool_call_seq"] == 1

