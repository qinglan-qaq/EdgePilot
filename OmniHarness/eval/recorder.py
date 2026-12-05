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
import inspect
import json
import logging
import os
import re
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

_REDACTED = "[REDACTED]"

# Key markers from spec §9.2.  Matching is segment based so counters such as
# ``max_tokens`` / ``prompt_tokens`` stay intact while ``access_token`` and
# ``x-api-key`` redact.
_SENSITIVE_SEGMENTS: frozenset[str] = frozenset(
    {"authorization", "token", "secret", "password", "cookie"}
)
_SENSITIVE_SUBSTRINGS: tuple[str, ...] = ("api_key", "apikey")

# Embedded secret forms redacted from free text before it reaches the JSONL or
# an artifact.  The key/value form covers ``api_key=...`` / ``"token": ...``.
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=\-]+", re.IGNORECASE)
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9._\-]+", re.IGNORECASE)
_SECRET_KV_RE = re.compile(
    r"(?i)(\b(?:api[_-]?key|apikey|authorization|access[_-]?token|"
    r"auth[_-]?token|token|secret|client[_-]?secret|password|passwd|pwd|"
    r"cookie)\b['\"]?\s*[=:]\s*['\"]?)[^\s&;,}\"']+"
)

_DEFAULT_ARTIFACT_THRESHOLD_BYTES = 16 * 1024
_DEFAULT_MAX_PENDING_BYTES = 4 * 1024 * 1024
_ATTRIBUTE_VALUE_STRIP_BYTES = 1024
_ARTIFACT_FALLBACK_CHARS = 1024


def _is_sensitive_key(key: object) -> bool:
    if not isinstance(key, str):
        return False
    normalized = key.lower().replace("-", "_")
    if any(marker in normalized.split("_") for marker in _SENSITIVE_SEGMENTS):
        return True
    compact = normalized.replace("_", "")
    return any(marker in normalized or marker in compact for marker in _SENSITIVE_SUBSTRINGS)


def _redact_text(text: str) -> str:
    """Redact embedded bearer tokens, ``sk-`` tokens and secret key/value pairs."""
    redacted = _BEARER_RE.sub(_REDACTED, text)
    redacted = _SK_RE.sub(_REDACTED, redacted)
    return _SECRET_KV_RE.sub(
        lambda match: f"{match.group(1)}{_REDACTED}",
        redacted,
    )


def redact(value: Any) -> Any:
    """Return a redacted copy of ``value`` without mutating the caller object."""
    if isinstance(value, dict):
        result: dict[Any, Any] = {}
        for key, item in value.items():
            if _is_sensitive_key(key):
                result[key] = _REDACTED
            else:
                result[key] = redact(item)
        return result
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value)
    return value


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
    pending_bytes: int = 0
    item_sizes: dict[int, int] = field(default_factory=dict)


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
        artifact_threshold_bytes: int = _DEFAULT_ARTIFACT_THRESHOLD_BYTES,
        max_pending_bytes: int = _DEFAULT_MAX_PENDING_BYTES,
        max_queue_size: int | None = None,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        if flush_interval_ms < 0:
            raise ValueError("flush_interval_ms must not be negative")
        if artifact_threshold_bytes < 1:
            raise ValueError("artifact_threshold_bytes must be at least 1")
        if max_pending_bytes < 1:
            raise ValueError("max_pending_bytes must be at least 1")
        if max_queue_size is not None and max_queue_size < 1:
            raise ValueError("max_queue_size must be at least 1")
        self.root = Path(root)
        self.batch_size = batch_size
        self.flush_interval_ms = flush_interval_ms
        self.artifact_threshold_bytes = artifact_threshold_bytes
        self.max_pending_bytes = max_pending_bytes
        self.max_queue_size = max_queue_size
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
        """Admit a record without ever blocking or raising.

        Redaction, artifact extraction, serialization and queue admission are
        all recorder-internal work: a failure here is logged as
        ``trace_recorder_error`` and the record is dropped instead of failing
        the runtime step that produced it.
        """
        if state.closed:
            logger.warning(
                "trace_recorder_error: span for closed trace %s dropped",
                state.trace_id,
            )
            return

        try:
            self._sanitize_record(state, record)
        except Exception as exc:
            logger.warning(
                "trace_recorder_error: redaction failed for %s: %s",
                state.trace_id,
                exc,
            )
            # Never let a sanitization failure leak the original payload.
            record.input = None
            record.output = None
            record.token_usage = None
            record.attributes = {}

        size = self._record_size(state, record)
        if size is None:
            self._drop_record(state, "serialization failed")
            return

        if self._over_capacity(state, size):
            self._apply_backpressure(record)
            size = self._record_size(state, record)
            if size is None:
                self._drop_record(state, "serialization failed after backpressure")
                return
            if self._over_capacity(state, size):
                self._drop_record(state, "pending budget still exceeded")
                return

        try:
            state.queue.put_nowait(record)
        except Exception as exc:
            self._drop_record(state, f"queue admission failed: {exc}")
            return
        state.pending_bytes += size
        state.item_sizes[id(record)] = size

    def _sanitize_record(self, state: _TraceState, record: SpanRecord) -> None:
        try:
            record.input = self._prepare_payload(
                state, record, "input", copy.deepcopy(record.input)
            )
        except Exception:
            if record.input is not None:
                record.input = self._prepare_payload(
                    state, record, "input", record.input
                )
        try:
            record.output = self._prepare_payload(
                state, record, "output", copy.deepcopy(record.output)
            )
        except Exception:
            if record.output is not None:
                record.output = self._prepare_payload(
                    state, record, "output", record.output
                )
        # Metrics and free-form attributes are copied (never caller-shared) but
        # token_usage is not passed through value redaction: costs must remain
        # intact and counters such as prompt_tokens are not secrets.
        record.token_usage = copy.deepcopy(record.token_usage)
        record.attributes = copy.deepcopy(record.attributes)

    def _prepare_payload(
        self,
        state: _TraceState,
        record: SpanRecord,
        field_name: str,
        value: Any,
    ) -> Any:
        counter = [0]

        def walk(item: Any) -> Any:
            if isinstance(item, dict):
                result: dict[Any, Any] = {}
                for key, child in item.items():
                    if _is_sensitive_key(key):
                        result[key] = _REDACTED
                    else:
                        result[key] = walk(child)
                return result
            if isinstance(item, (list, tuple)):
                return [walk(child) for child in item]
            if isinstance(item, str):
                return self._prepare_string(
                    state, record, field_name, item, counter
                )
            return item

        return walk(value)

    def _prepare_string(
        self,
        state: _TraceState,
        record: SpanRecord,
        field_name: str,
        value: str,
        counter: list[int],
    ) -> Any:
        byte_length = len(value.encode("utf-8"))
        if byte_length <= self.artifact_threshold_bytes:
            return _redact_text(value)

        redacted = _redact_text(value)
        index = counter[0]
        counter[0] += 1
        name = f"{record.span_id}-{field_name}-{index}.log"
        path = state.directory / "artifacts" / name
        try:
            path.write_text(redacted, encoding="utf-8")
        except Exception as exc:
            logger.warning(
                "trace_recorder_error: artifact write failed for %s: %s",
                state.trace_id,
                exc,
            )
            # Preserve a bounded, redacted representation so the JSONL never
            # repeats the full payload and never leaks a plaintext secret.
            return {
                "artifact": None,
                "bytes": byte_length,
                "truncated": redacted[:_ARTIFACT_FALLBACK_CHARS],
            }
        return {"artifact": f"artifacts/{name}", "bytes": byte_length}

    def _over_capacity(self, state: _TraceState, size: int) -> bool:
        if self.max_queue_size is not None:
            if state.queue.qsize() >= self.max_queue_size:
                return True
        return state.pending_bytes + size > self.max_pending_bytes

    def _apply_backpressure(self, record: SpanRecord) -> None:
        kept: dict[Any, Any] = {}
        for key, value in record.attributes.items():
            if self._json_size(value) <= _ATTRIBUTE_VALUE_STRIP_BYTES:
                kept[key] = value
        record.attributes = kept
        record.attributes["trace_backpressure"] = True

    def _record_size(self, state: _TraceState, record: SpanRecord) -> int | None:
        try:
            return len(record.model_dump_json().encode("utf-8"))
        except Exception as exc:
            logger.warning(
                "trace_recorder_error: serialization failed for %s: %s",
                state.trace_id,
                exc,
            )
            return None

    def _drop_record(self, state: _TraceState, reason: str) -> None:
        state.dropped_spans += 1
        logger.warning(
            "trace_recorder_error: span for %s dropped (%s)",
            state.trace_id,
            reason,
        )

    @staticmethod
    def _json_size(value: Any) -> int:
        try:
            return len(
                json.dumps(
                    value, ensure_ascii=False, default=str
                ).encode("utf-8")
            )
        except Exception:
            return 0

    @staticmethod
    def _release_pending(state: _TraceState, record: SpanRecord) -> None:
        size = state.item_sizes.pop(id(record), None)
        if size:
            state.pending_bytes = max(0, state.pending_bytes - size)

    async def safe_record(
        self, action: Any, *, trace_id: str | None = None
    ) -> Any:
        """Run a recorder side action without letting it fail the caller.

        Cancellation is propagated; every other exception is logged as
        ``trace_recorder_error`` and ``None`` is returned.
        """
        try:
            value = action() if callable(action) else action
            if inspect.isawaitable(value):
                return await value
            return value
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "trace_recorder_error: %s: %s",
                trace_id or "unknown",
                exc,
            )
            return None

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

                if isinstance(item, SpanRecord):
                    self._release_pending(state, item)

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
                    if isinstance(item, SpanRecord):
                        self._release_pending(state, item)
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
