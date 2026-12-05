"""Per-trace span recording.

Each trace owns an independent queue and writer task.  A single global queue
would let concurrent traces interleave records, and a single global sink could
write one trace's spans into another trace's ``spans.jsonl``.  Keeping the
queue/writer pair per trace makes the ownership boundary explicit and lets
``close`` drain exactly one trace before writing its manifest.

The recorder is an optional seam for the runtime: recording failures are
logged as ``trace_recorder_error``.  ``close`` is an explicit finalization
call, so it writes the manifest whenever possible and then surfaces a typed
``TraceRecorderError`` instead of hanging.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Callable, TextIO, get_args

from .models import SpanRecord, SpanStatus, SpanType

logger = logging.getLogger(__name__)

_SPAN_TYPES: frozenset[str] = frozenset(get_args(SpanType))
_SPAN_STATUSES: frozenset[str] = frozenset(get_args(SpanStatus))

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

FileFactory = Callable[[Path], TextIO]


class TraceRecorderError(RuntimeError):
    """A span/manifest write failure surfaced by an explicit recorder call."""


def _default_file_factory(path: Path) -> TextIO:
    return path.open("a", encoding="utf-8")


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
    dropped_spans: int = 0
    close_event: asyncio.Event | None = None
    close_error: BaseException | None = None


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
    def status(self) -> SpanStatus:
        return self.record.status

    @status.setter
    def status(self, value: SpanStatus) -> None:
        if value not in _SPAN_STATUSES:
            raise ValueError(f"invalid span status: {value!r}")
        self.record.status = value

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
        file_factory: FileFactory | None = None,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        if flush_interval_ms < 0:
            raise ValueError("flush_interval_ms must not be negative")
        self.root = Path(root)
        self.batch_size = batch_size
        self.flush_interval_ms = flush_interval_ms
        self._file_factory = file_factory or _default_file_factory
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
        if state.close_event is not None:
            # A concurrent/duplicate close joins the same finalization and
            # observes the same final manifest before returning.
            await state.close_event.wait()
            if state.close_error is not None:
                raise state.close_error
            return

        state.close_event = asyncio.Event()
        state.closed = True
        try:
            await self._finalize_trace(state, status, final_commit)
        except BaseException as exc:
            state.close_error = exc
            raise
        finally:
            state.close_event.set()

    async def _finalize_trace(
        self, state: _TraceState, status: str, final_commit: str | None
    ) -> None:
        cancelled = False
        state.queue.put_nowait(_SENTINEL)
        if state.task is not None:
            try:
                await state.task
            except asyncio.CancelledError:
                # Cancellation belongs to the caller.  Stop the writer, mark
                # the trace as cancelled (never COMPLETED), then re-raise after
                # the best-effort manifest write below.
                cancelled = True
                if not state.task.done():
                    state.task.cancel()
            except BaseException as exc:
                # Writer errors are recorded, not allowed to skip manifest
                # finalization or leave a closing caller waiting.
                self._record_writer_error(state, exc)

        # A dead writer may have left spans (enqueued after it stopped) in the
        # queue.  Drain them so close neither retains the queue nor reports a
        # successful finalization while spans were dropped.
        dropped = self._discard_pending(state)
        if dropped:
            self._record_writer_error(
                state,
                TraceRecorderError(
                    f"{dropped} span(s) dropped after writer stopped"
                ),
            )

        manifest_error: BaseException | None = None
        try:
            manifest = json.loads(
                (state.directory / "manifest.json").read_text(encoding="utf-8")
            )
            manifest.update(
                {
                    "status": "CANCELLED" if cancelled else status,
                    "final_commit": None if cancelled else final_commit,
                    "end_time": _utc_now().isoformat(),
                }
            )
            self._write_manifest(state.directory, manifest)
        except BaseException as exc:
            manifest_error = exc
            self._record_writer_error(state, exc)

        if cancelled:
            raise asyncio.CancelledError()

        failure = state.error or manifest_error
        if failure is not None:
            detail = f"trace {state.trace_id} finalization failed"
            if state.dropped_spans:
                detail += f" ({state.dropped_spans} spans dropped)"
            raise TraceRecorderError(detail) from failure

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
            record.input = copy.deepcopy(record.input)
            record.output = copy.deepcopy(record.output)
            record.token_usage = copy.deepcopy(record.token_usage)
            record.attributes = copy.deepcopy(record.attributes)
        except Exception as exc:
            logger.warning(
                "trace_recorder_error: deep copy failed for %s: %s",
                state.trace_id,
                exc,
            )
        try:
            state.queue.put_nowait(record)
        except Exception as exc:  # pragma: no cover - defensive
            self._record_writer_error(state, exc)

    async def _flush_state(self, state: _TraceState) -> None:
        task = state.task
        if task is None:
            return
        if task.done():
            self._raise_writer_error(state)
            return

        future: asyncio.Future[None] = (
            asyncio.get_running_loop().create_future()
        )
        future.add_done_callback(self._consume_future_exception)
        state.queue.put_nowait(_Barrier(future))
        done, _ = await asyncio.wait(
            {future, task}, return_when=asyncio.FIRST_COMPLETED
        )
        if future in done:
            await future
            return

        # The writer stopped without acknowledging the barrier.  Never wait
        # forever on a dead writer.
        if not future.done():
            future.cancel()
        self._raise_writer_error(state)

    def _raise_writer_error(self, state: _TraceState) -> None:
        failure = state.error
        task = state.task
        if failure is None and task is not None:
            if task.cancelled():
                failure = asyncio.CancelledError()
            elif task.done():
                failure = task.exception()
        if failure is None:
            failure = RuntimeError("trace writer stopped before flushing")
        raise TraceRecorderError(
            f"trace {state.trace_id} writer failed"
        ) from failure

    async def _writer_loop(self, state: _TraceState) -> None:
        path = state.directory / "spans.jsonl"
        interval = self.flush_interval_ms / 1000.0 if self.flush_interval_ms else None
        buffer: list[str] = []
        handle: TextIO | None = None
        try:
            handle = self._file_factory(path)
            while True:
                try:
                    if interval is None:
                        item = await state.queue.get()
                    else:
                        item = await asyncio.wait_for(
                            state.queue.get(), timeout=interval
                        )
                except asyncio.TimeoutError:
                    try:
                        self._flush_buffer(handle, buffer)
                    except Exception as exc:
                        self._record_writer_error(state, exc)
                    continue

                try:
                    if item is _SENTINEL:
                        # Break unconditionally: close must never wait on a
                        # writer that is trying to write a broken sink.
                        try:
                            self._flush_buffer(handle, buffer)
                        except Exception as exc:
                            self._record_writer_error(state, exc)
                        break
                    if isinstance(item, _Barrier):
                        barrier_error: BaseException | None = None
                        try:
                            self._flush_buffer(handle, buffer)
                        except BaseException as exc:
                            self._record_writer_error(state, exc)
                            barrier_error = exc
                            if not isinstance(exc, Exception):
                                raise
                        finally:
                            if not item.future.done():
                                if barrier_error is None:
                                    item.future.set_result(None)
                                else:
                                    item.future.set_exception(
                                        TraceRecorderError(
                                            f"trace {state.trace_id} "
                                            "flush failed"
                                        )
                                    )
                        continue
                    try:
                        buffer.append(item.model_dump_json())
                        if len(buffer) >= self.batch_size:
                            self._flush_buffer(handle, buffer)
                    except Exception as exc:
                        self._record_writer_error(state, exc)
                finally:
                    state.queue.task_done()
        except BaseException as exc:
            self._record_writer_error(state, exc)
        finally:
            dropped = self._discard_pending(state)
            if dropped:
                self._record_writer_error(
                    state,
                    TraceRecorderError(
                        f"{dropped} span(s) dropped when writer stopped"
                    ),
                )
            if handle is not None:
                try:
                    self._flush_buffer(handle, buffer)
                except Exception as exc:
                    self._record_writer_error(state, exc)
                finally:
                    try:
                        handle.close()
                    except Exception as exc:
                        self._record_writer_error(state, exc)

    def _discard_pending(self, state: _TraceState) -> int:
        dropped = 0
        while True:
            try:
                item = state.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            try:
                if isinstance(item, _Barrier):
                    if not item.future.done():
                        item.future.set_exception(
                            TraceRecorderError(
                                f"trace {state.trace_id} writer stopped "
                                "before flushing"
                            )
                        )
                elif item is not _SENTINEL:
                    state.dropped_spans += 1
                    dropped += 1
            finally:
                state.queue.task_done()
        return dropped

    def _record_writer_error(
        self, state: _TraceState, exc: BaseException
    ) -> None:
        if state.error is None:
            state.error = exc
        logger.warning(
            "trace_recorder_error: writer failed for %s: %s",
            state.trace_id,
            exc,
        )

    @staticmethod
    def _consume_future_exception(future: asyncio.Future[Any]) -> None:
        if not future.cancelled():
            future.exception()

    @staticmethod
    def _flush_buffer(handle: TextIO, buffer: list[str]) -> None:
        if not buffer:
            return
        handle.write("".join(f"{line}\n" for line in buffer))
        # Clear only after the sink accepted and flushed the data.  On
        # failure the buffer is retained so close can report the loss instead
        # of silently dropping records.
        handle.flush()
        buffer.clear()

    @staticmethod
    def _write_manifest(directory: Path, manifest: dict) -> None:
        path = directory / "manifest.json"
        temp = directory / "manifest.json.tmp"
        temp.write_text(
            json.dumps(manifest, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(temp, path)
