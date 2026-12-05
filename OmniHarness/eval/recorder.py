"""Per-trace span recording.

Each trace owns an independent queue and writer task.  A single global queue
would let concurrent traces interleave records, and a single global sink could
write one trace's spans into another trace's ``spans.jsonl``.  Keeping the
queue/writer pair per trace makes the ownership boundary explicit and lets
``close`` drain exactly one trace before writing its manifest.

The recorder is an optional seam for the runtime: recording failures are
logged as ``trace_recorder_error`` and never raised into the caller's run
logic (``close`` still reports write failures because it is an explicit
finalization call).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

from .models import SpanRecord, SpanStatus, SpanType

logger = logging.getLogger(__name__)

_SPAN_TYPES: frozenset[str] = frozenset(
    {
        "LLM_CALL",
        "TOOL_EXEC",
        "STATE_TRANSITION",
        "SYNC_EVENT",
        "INTERRUPT",
        "MERGE_VERIFY",
    }
)
_SPAN_STATUSES: frozenset[str] = frozenset({"ok", "error", "cancelled"})

# The P3 TracePort calls spans with short lowercase names ("llm", "tool",
# "interrupt", "context"); the durable schema stores the canonical §9.1 names.
_SPAN_TYPE_ALIASES: dict[str, SpanType] = {
    "llm": "LLM_CALL",
    "llm_call": "LLM_CALL",
    "tool": "TOOL_EXEC",
    "tool_exec": "TOOL_EXEC",
    "state": "STATE_TRANSITION",
    "state_transition": "STATE_TRANSITION",
    "context": "STATE_TRANSITION",
    "compaction": "STATE_TRANSITION",
    "sync": "SYNC_EVENT",
    "sync_event": "SYNC_EVENT",
    "interrupt": "INTERRUPT",
    "merge": "MERGE_VERIFY",
    "merge_verify": "MERGE_VERIFY",
}


def _normalize_span_type(value: str) -> str:
    if value in _SPAN_TYPES:
        return value
    return _SPAN_TYPE_ALIASES.get(value.lower(), value)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(slots=True)
class _Barrier:
    """Ask the trace writer to flush and acknowledge."""

    future: asyncio.Future[None]


class _Sentinel:
    """Marks the end of a trace's writer stream."""

    __slots__ = ()


_SENTINEL = _Sentinel()


@dataclass(slots=True)
class _TraceState:
    trace_id: str
    directory: Path
    queue: asyncio.Queue[Any] = field(default_factory=asyncio.Queue)
    task: asyncio.Task[None] | None = None
    closed: bool = False
    error: BaseException | None = None


class SpanHandle:
    """Mutable handle yielded inside ``TraceRecorder.span``.

    Every property writes through to the underlying record, so callers may use
    either ``handle.output = ...`` or ``handle.record.output = ...``.  The
    parent/child links and identifiers are read-only.
    """

    def __init__(self, record: SpanRecord) -> None:
        self.record = record

    @property
    def trace_id(self) -> str:
        return self.record.trace_id

    @property
    def span_id(self) -> str:
        return self.record.span_id

    @property
    def parent_span_id(self) -> str | None:
        return self.record.parent_span_id

    @property
    def status(self) -> str:
        return self.record.status

    @status.setter
    def status(self, value: str) -> None:
        if value not in _SPAN_STATUSES:
            raise ValueError(f"invalid span status: {value!r}")
        self.record.status = value  # type: ignore[assignment]

    @property
    def input(self) -> dict | None:
        return self.record.input

    @input.setter
    def input(self, value: dict | None) -> None:
        self.record.input = value

    @property
    def output(self) -> dict | None:
        return self.record.output

    @output.setter
    def output(self, value: dict | None) -> None:
        self.record.output = value

    @property
    def token_usage(self) -> dict | None:
        return self.record.token_usage

    @token_usage.setter
    def token_usage(self, value: dict | None) -> None:
        self.record.token_usage = value

    @property
    def context_tokens_before(self) -> int | None:
        return self.record.context_tokens_before

    @context_tokens_before.setter
    def context_tokens_before(self, value: int | None) -> None:
        self.record.context_tokens_before = value

    @property
    def context_tokens_after(self) -> int | None:
        return self.record.context_tokens_after

    @context_tokens_after.setter
    def context_tokens_after(self, value: int | None) -> None:
        self.record.context_tokens_after = value

    @property
    def workspace_commit_before(self) -> str | None:
        return self.record.workspace_commit_before

    @workspace_commit_before.setter
    def workspace_commit_before(self, value: str | None) -> None:
        self.record.workspace_commit_before = value

    @property
    def workspace_commit_after(self) -> str | None:
        return self.record.workspace_commit_after

    @workspace_commit_after.setter
    def workspace_commit_after(self, value: str | None) -> None:
        self.record.workspace_commit_after = value

    @property
    def attributes(self) -> dict:
        return self.record.attributes

    @attributes.setter
    def attributes(self, value: dict) -> None:
        self.record.attributes = value


class TraceRecorder:
    """Write one JSONL span stream and one manifest per trace."""

    def __init__(
        self,
        root: Path,
        *,
        batch_size: int = 100,
        flush_interval_ms: int = 1000,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        if flush_interval_ms < 0:
            raise ValueError("flush_interval_ms must not be negative")
        self.root = Path(root)
        self.batch_size = batch_size
        self.flush_interval_ms = flush_interval_ms
        self._traces: dict[str, _TraceState] = {}

    async def start_trace(
        self, run_id: str, workspace_id: str, initial_commit: str
    ) -> str:
        trace_id = uuid.uuid4().hex
        directory = self.root / trace_id
        (directory / "artifacts").mkdir(parents=True, exist_ok=True)
        spans_path = directory / "spans.jsonl"
        spans_path.touch()

        manifest = {
            "trace_id": trace_id,
            "run_id": run_id,
            "workspace_id": workspace_id,
            "initial_commit": initial_commit,
            "final_commit": None,
            "start_time": _utc_now().isoformat(),
            "end_time": None,
            "status": "RUNNING",
            "omni_version": "0.1.0",
            "redaction": "default",
        }
        self._write_manifest(directory, manifest)

        state = _TraceState(trace_id=trace_id, directory=directory)
        state.task = asyncio.create_task(
            self._writer_loop(state),
            name=f"trace-writer-{trace_id}",
        )
        self._traces[trace_id] = state
        return trace_id

    @asynccontextmanager
    async def span(
        self,
        trace_id: str,
        type: str,
        name: str,
        *,
        parent_span_id: str | None = None,
        input: dict | None = None,
    ) -> AsyncIterator[SpanHandle]:
        state = self._require_open(trace_id)
        started_at = _utc_now()
        started_monotonic = time.monotonic()
        record = SpanRecord(
            trace_id=trace_id,
            span_id=uuid.uuid4().hex[:16],
            parent_span_id=parent_span_id,
            type=_normalize_span_type(type),  # type: ignore[arg-type]
            name=name,
            start_time=started_at,
            end_time=started_at,
            duration_ms=0,
            input=input,
        )
        handle = SpanHandle(record)
        try:
            yield handle
        except asyncio.CancelledError:
            if handle.status == "ok":
                handle.status = "cancelled"
            raise
        except BaseException:
            handle.status = "error"
            raise
        finally:
            record.end_time = _utc_now()
            record.duration_ms = max(
                0, int((time.monotonic() - started_monotonic) * 1000)
            )
            self._enqueue(state, record)

    async def record_event(
        self, trace_id: str, event_type: str, payload: dict
    ) -> None:
        """Persist an observable event as a completed STATE_TRANSITION span."""
        state = self._require_open(trace_id)
        now = _utc_now()
        record = SpanRecord(
            trace_id=trace_id,
            span_id=uuid.uuid4().hex[:16],
            parent_span_id=None,
            type="STATE_TRANSITION",
            name=event_type,
            start_time=now,
            end_time=now,
            duration_ms=0,
            input={"event_type": event_type, "payload": payload},
            attributes={"event_type": event_type},
        )
        self._enqueue(state, record)

    async def flush(self) -> None:
        """Flush every open trace's buffered spans to disk."""
        for state in list(self._traces.values()):
            if state.closed:
                continue
            await self._flush_state(state)

    async def close(
        self, trace_id: str, status: str, final_commit: str | None
    ) -> None:
        state = self._traces.get(trace_id)
        if state is None:
            raise KeyError(f"unknown trace: {trace_id}")
        if state.closed:
            return
        state.closed = True

        # A barrier guarantees every previously queued span is written and
        # flushed to the OS before the manifest records the trace as ended.
        await self._flush_state(state)
        state.queue.put_nowait(_SENTINEL)
        if state.task is not None:
            await state.task

        manifest = json.loads(
            (state.directory / "manifest.json").read_text(encoding="utf-8")
        )
        manifest.update(
            {
                "status": status,
                "final_commit": final_commit,
                "end_time": _utc_now().isoformat(),
            }
        )
        self._write_manifest(state.directory, manifest)

    def _require_open(self, trace_id: str) -> _TraceState:
        state = self._traces.get(trace_id)
        if state is None:
            raise KeyError(f"unknown trace: {trace_id}")
        if state.closed:
            raise RuntimeError(f"trace is already closed: {trace_id}")
        return state

    def _enqueue(self, state: _TraceState, record: SpanRecord) -> None:
        if state.closed:
            logger.warning(
                "trace_recorder_error: span for closed trace %s dropped",
                state.trace_id,
            )
            return
        try:
            state.queue.put_nowait(record)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(
                "trace_recorder_error: enqueue failed for %s: %s",
                state.trace_id,
                exc,
            )

    async def _flush_state(self, state: _TraceState) -> None:
        if state.task is not None and state.task.done():
            if state.error is not None:
                raise state.error
            if not state.task.cancelled():
                exc = state.task.exception()
                if exc is not None:
                    raise exc
            return
        future: asyncio.Future[None] = (
            asyncio.get_running_loop().create_future()
        )
        state.queue.put_nowait(_Barrier(future))
        await future

    async def _writer_loop(self, state: _TraceState) -> None:
        path = state.directory / "spans.jsonl"
        interval = self.flush_interval_ms / 1000.0 if self.flush_interval_ms else None
        buffer: list[str] = []
        handle = path.open("a", encoding="utf-8")
        try:
            while True:
                try:
                    if interval is None:
                        item = await state.queue.get()
                    else:
                        item = await asyncio.wait_for(
                            state.queue.get(), timeout=interval
                        )
                except asyncio.TimeoutError:
                    self._flush_buffer(handle, buffer)
                    continue

                try:
                    if item is _SENTINEL:
                        self._flush_buffer(handle, buffer)
                        break
                    if isinstance(item, _Barrier):
                        self._flush_buffer(handle, buffer)
                        if not item.future.done():
                            item.future.set_result(None)
                        continue
                    buffer.append(item.model_dump_json())
                    if len(buffer) >= self.batch_size:
                        self._flush_buffer(handle, buffer)
                except Exception as exc:
                    state.error = exc
                    logger.warning(
                        "trace_recorder_error: write failed for %s: %s",
                        state.trace_id,
                        exc,
                    )
                finally:
                    state.queue.task_done()
        finally:
            try:
                self._flush_buffer(handle, buffer)
            finally:
                handle.close()

    @staticmethod
    def _flush_buffer(handle, buffer: list[str]) -> None:
        if not buffer:
            return
        handle.write("".join(f"{line}\n" for line in buffer))
        buffer.clear()
        handle.flush()

    @staticmethod
    def _write_manifest(directory: Path, manifest: dict) -> None:
        path = directory / "manifest.json"
        path.write_text(
            json.dumps(manifest, ensure_ascii=False),
            encoding="utf-8",
        )
