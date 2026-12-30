"""Run lifecycle orchestration for the control plane (spec §10.2).

One ``HarnessRuntime`` is created per run, bound to that run's workspace and
shared StateStore (the factory owns the sharing strategy).  Runs execute in a
background ``asyncio.Task`` so no HTTP request blocks on them; the service keeps
the handle so status stays queryable after the task settles.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from pydantic import ValidationError

from eval.models import SpanRecord
from eval.replayer import ReplayMode
from runtime.models import HarnessError, RunResult, RunState, RuntimeConfig
from runtime.state_store import StateStore

from .models import CreateRunRequest, RunView, SpanNode, TraceView

logger = logging.getLogger(__name__)

_TERMINAL_STATES = frozenset({RunState.COMPLETED, RunState.FAILED})
_TERMINAL_PERSISTED_STATUSES = frozenset(
    {RunState.COMPLETED, RunState.FAILED, RunState.INTERRUPTED}
)
_TRACE_CANCELLED = "CANCELLED"


class TraceLifecycle(Protocol):
    """Boundary seam for opening/closing a run trace."""

    async def start(self, run_id: str, workspace_id: str) -> str: ...

    async def close(self, trace_id: str, status: str) -> None: ...


@dataclass
class _RunHandle:
    run_id: str
    workspace_id: str
    runtime: Any
    trace_id: str
    task: asyncio.Task[RunResult] | None = None
    result: RunResult | None = None
    # Set once the run reaches (or is forced into) a terminal state.  ``_view``
    # reports this instead of asking a runtime that may still answer INIT after
    # the background task already failed or was cancelled.
    terminal_state: RunState | None = None
    trace_closed: bool = False
    sandbox_closed: bool = False
    updated_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )


class HarnessControlService:
    """Owns control-plane runs and forwards lifecycle calls to their runtime.

    Run handles live only in this process.  When ``state_store`` is injected,
    ``list``/``get`` fall back to its persisted ``runs`` projection so runs
    survive a control-plane restart as read-only views.

    Single-process assumption: ``_handles`` is per-process.  If another worker
    still owns the run, this process cannot see its liveness and will project
    non-terminal persisted runs as ``INTERRUPTED``.  This is read-only
    visibility, not multi-worker liveness detection.
    """

    def __init__(
        self,
        runtime_factory: Callable[[str], Any],
        trace_lifecycle: TraceLifecycle | None = None,
        trace_root: str | Path | None = None,
        trace_reader: Any = None,
        workspace_ops: Any = None,
        replayer_factory: Any = None,
        state_store: StateStore | None = None,
    ) -> None:
        self.runtime_factory = runtime_factory
        self.trace_lifecycle = trace_lifecycle
        self.trace_root = Path(trace_root) if trace_root is not None else None
        self.trace_reader = trace_reader
        self.workspace_ops = workspace_ops
        self.replayer_factory = replayer_factory
        self.state_store = state_store
        # ``_handles`` is per-process. If another worker still owns the run,
        # this process cannot see its liveness and will project non-terminal
        # persisted runs as ``INTERRUPTED``. This is read-only visibility, not
        # multi-worker liveness detection.
        self._handles: dict[str, _RunHandle] = {}

    # -- run creation / observation ---------------------------------------

    async def create(self, request: CreateRunRequest) -> RunView:
        """Start one run in the background and return its initial view.

        ``request.config`` is validated into ``RuntimeConfig`` before any
        runtime/trace side effect, so an invalid config is a 422 instead of a
        background failure the caller cannot see.  The runtime is built for
        ``request.workspace_id``; the trace is opened before scheduling so the
        runtime receives its ``trace_id``.  The HTTP request returns as soon as
        the task is scheduled.
        """
        config = self._validate_config(request.config)
        run_id = uuid.uuid4().hex
        runtime = self.runtime_factory(request.workspace_id)
        if self.trace_lifecycle is not None:
            trace_id = str(
                await self.trace_lifecycle.start(run_id, request.workspace_id)
            )
        else:
            trace_id = uuid.uuid4().hex

        handle = _RunHandle(
            run_id=run_id,
            workspace_id=request.workspace_id,
            runtime=runtime,
            trace_id=trace_id,
        )
        self._handles[run_id] = handle
        task = asyncio.create_task(
            self._execute(handle, request, config),
            name=f"harness-run-{run_id}",
        )
        handle.task = task
        task.add_done_callback(
            lambda finished: self._on_task_done(handle, finished)
        )
        return await self._view(handle)

    async def wait(self, run_id: str) -> RunResult:
        """Wait for the background task, propagating its result or error."""
        handle = self._handle(run_id)
        if handle.task is None:
            raise HarnessError(
                "run_not_started",
                f"run {run_id} has no background task",
                detail={"run_id": run_id},
            )
        return await handle.task

    async def get(self, run_id: str) -> RunView:
        """Return the live view, else the persisted read-only projection."""
        handle = self._handles.get(run_id)
        if handle is not None:
            return await self._view(handle)
        if self.state_store is not None:
            row = self.state_store.get_run(run_id)
            if row is not None:
                return self._persisted_view(row, with_snapshot=True)
        raise HarnessError(
            "run_not_found",
            f"run {run_id} not found",
            detail={"run_id": run_id},
        )

    async def list(self, limit: int = 200) -> list[RunView]:
        # Snapshot before awaiting: a concurrent ``create`` mutates the dict,
        # which would otherwise raise "dictionary changed size during
        # iteration" or silently include a half-registered run.
        handles = list(self._handles.items())
        views = [await self._view(handle) for _, handle in handles]
        if self.state_store is None:
            return views
        # One bounded query; no runtime, sandbox or snapshot touches here.
        rows = self.state_store.list_runs(limit=limit)
        known = {view.run_id for view in views}
        for row in rows:
            # ``_view`` awaited above, so a concurrent ``create`` may have
            # registered a handle and persisted RUN_CREATED after the t0
            # snapshot.  That run is live here and must not be projected as an
            # orphan INTERRUPTED; excluding it defers it to the next list.
            if row["run_id"] in known or row["run_id"] in self._handles:
                continue
            views.append(self._persisted_view(row, with_snapshot=False))
        return views

    def trace_id_for(self, run_id: str) -> str | None:
        handle = self._handles.get(run_id)
        if handle is not None:
            return handle.trace_id
        if self.state_store is not None:
            try:
                row = self.state_store.get_run(run_id)
            except Exception:  # noqa: BLE001 - error envelope must not raise
                logger.warning(
                    "failed to read persisted trace_id for run %s",
                    run_id,
                    exc_info=True,
                )
                return None
            if row is not None:
                return row["trace_id"] or None
        return None

    def active_trace_for_workspace(self, workspace_id: str) -> str | None:
        """Return the newest run's open trace for ``workspace_id``.

        A run is active while it has not reached a terminal state and its
        trace has not been closed (paused/approval runs stay open so a resume
        keeps writing to the same trace).  Insertion order is creation order,
        so the last matching handle is the most recently created one.
        """
        for handle in reversed(list(self._handles.values())):
            if (
                handle.workspace_id == workspace_id
                and handle.terminal_state is None
                and not handle.trace_closed
            ):
                return handle.trace_id
        return None

    # -- lifecycle forwarding ---------------------------------------------

    async def pause(self, run_id: str) -> RunView:
        handle = self._handle(run_id)
        await handle.runtime.pause(run_id)
        return await self._view(handle)

    async def resume(
        self, run_id: str, human_input: str | None = None
    ) -> RunView:
        handle = self._handle(run_id)
        try:
            result = await handle.runtime.resume(run_id, human_input)
        except Exception:
            # A failed resume is terminal only if the runtime no longer holds a
            # resumable state; keep the trace open for a retry otherwise.
            status = await self._status_after_error(handle)
            await self._finalize_if_terminal(handle, status)
            raise
        if isinstance(result, RunResult):
            handle.result = result
            status = result.status
        else:
            status = await handle.runtime.status(run_id)
        await self._finalize_if_terminal(handle, status)
        return await self._view(handle)

    async def cancel(
        self, run_id: str, reason: str = "cancelled"
    ) -> RunView:
        handle = self._handle(run_id)
        await handle.runtime.cancel(run_id, reason)
        status = await handle.runtime.status(run_id)
        await self._finalize_if_terminal(handle, status)
        return await self._view(handle)

    async def interrupt(self, run_id: str, request: Any) -> dict[str, Any]:
        handle = self._handle(run_id)
        return await handle.runtime.interrupt(run_id, request)

    # -- trace / workspace / replay ---------------------------------------

    async def trace(self, run_id: str) -> TraceView:
        """Return the manifest and parent/child span tree for one run."""
        handle = self._handle(run_id)
        if not handle.trace_id:
            raise HarnessError(
                "trace_not_found",
                f"run {run_id} has no trace",
                detail={"run_id": run_id},
            )
        if self.trace_reader is not None:
            manifest, spans = await self._read_injected_trace(handle.trace_id)
        else:
            manifest, spans = self._read_trace_from_disk(handle.trace_id)
        return self._build_trace_view(handle.trace_id, manifest, spans)

    async def diff(
        self, run_id: str, from_hash: str, to_hash: str
    ) -> dict[str, Any]:
        handle = self._handle(run_id)
        ops = self._require_workspace_ops()
        result = await self._resolve(
            ops.diff(handle.workspace_id, from_hash, to_hash)
        )
        return self._jsonable(result)

    async def checkpoints(self, workspace_id: str) -> Any:
        ops = self._require_workspace_ops()
        result = await self._resolve(ops.checkpoints(workspace_id))
        return self._jsonable(result)

    async def checkpoint(self, workspace_id: str, step_id: str) -> Any:
        ops = self._require_workspace_ops()
        result = await self._resolve(
            ops.create_checkpoint(workspace_id, step_id)
        )
        return self._jsonable(result)

    async def rollback(self, workspace_id: str, step_id: str) -> Any:
        ops = self._require_workspace_ops()
        result = await self._resolve(ops.rollback(workspace_id, step_id))
        return self._jsonable(result)

    async def replay(
        self,
        run_id: str,
        mode: ReplayMode | str,
        llm_mode: str = "recorded",
    ) -> dict[str, Any]:
        handle = self._handle(run_id)
        try:
            replay_mode = ReplayMode(mode)
        except ValueError as exc:
            raise HarnessError(
                "invalid_argument", f"invalid replay mode: {mode!r}"
            ) from exc
        if llm_mode not in ("live", "recorded"):
            raise HarnessError(
                "invalid_argument", f"invalid replay llm_mode: {llm_mode!r}"
            )
        if replay_mode == ReplayMode.SANDBOX_LIVE:
            # Live replay re-executes tools against a real sandbox and is not
            # implemented; reject before touching the replayer.
            raise HarnessError(
                "not_implemented",
                "SANDBOX_LIVE replay is not implemented",
            )
        replayer = self._replayer()
        result = await self._resolve(
            replayer.replay(
                handle.trace_id, replay_mode, llm_mode=llm_mode
            )
        )
        return self._jsonable(result)

    # -- internals --------------------------------------------------------

    @staticmethod
    async def _resolve(value: Any) -> Any:
        if inspect.isawaitable(value):
            return await value
        return value

    @staticmethod
    def _jsonable(value: Any) -> Any:
        if hasattr(value, "model_dump"):
            return value.model_dump(mode="json")
        if isinstance(value, list):
            return [HarnessControlService._jsonable(item) for item in value]
        return value

    def _require_workspace_ops(self) -> Any:
        if self.workspace_ops is None:
            raise HarnessError(
                "workspace_ops_unavailable",
                "workspace operations are not configured",
                retryable=True,
            )
        return self.workspace_ops

    def _replayer(self) -> Any:
        factory = self.replayer_factory
        if factory is None:
            raise HarnessError(
                "replay_unavailable",
                "replay is not configured",
                retryable=True,
            )
        if hasattr(factory, "replay"):
            return factory
        return factory(self.trace_root)

    async def _read_injected_trace(
        self, trace_id: str
    ) -> tuple[dict[str, Any], list[SpanRecord]]:
        reader = self.trace_reader
        read = getattr(reader, "read", reader)
        if not callable(read):
            raise HarnessError(
                "trace_reader_invalid", "trace reader has no read()"
            )
        raw = await self._resolve(read(trace_id))
        if isinstance(raw, dict) and "manifest" in raw:
            manifest = raw.get("manifest", {})
            spans_raw = raw.get("spans", [])
        elif isinstance(raw, (tuple, list)) and len(raw) == 2:
            manifest, spans_raw = raw
        else:
            raise HarnessError(
                "trace_corrupt",
                f"trace reader returned invalid data for {trace_id}",
                detail={"trace_id": trace_id},
            )
        if not isinstance(manifest, dict):
            raise HarnessError(
                "trace_corrupt",
                f"trace {trace_id} manifest is not an object",
                detail={"trace_id": trace_id},
            )
        spans: list[SpanRecord] = []
        for item in spans_raw:
            if isinstance(item, SpanRecord):
                spans.append(item)
                continue
            try:
                spans.append(SpanRecord.model_validate(item))
            except ValidationError as exc:
                raise HarnessError(
                    "trace_corrupt",
                    f"trace {trace_id} has an invalid span record",
                    detail={"trace_id": trace_id},
                ) from exc
        return manifest, spans

    def _read_trace_from_disk(
        self, trace_id: str
    ) -> tuple[dict[str, Any], list[SpanRecord]]:
        if self.trace_root is None:
            raise HarnessError(
                "trace_not_found",
                f"trace {trace_id} not found",
                detail={"trace_id": trace_id},
            )
        directory = self.trace_root / trace_id
        if not directory.is_dir():
            raise HarnessError(
                "trace_not_found",
                f"trace {trace_id} not found",
                detail={"trace_id": trace_id},
            )
        manifest_path = directory / "manifest.json"
        spans_path = directory / "spans.jsonl"
        if not manifest_path.is_file():
            raise HarnessError(
                "trace_corrupt",
                f"trace {trace_id} manifest.json is missing",
                detail={"trace_id": trace_id},
            )
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise HarnessError(
                "trace_corrupt",
                f"trace {trace_id} manifest.json is invalid",
                detail={"trace_id": trace_id},
            ) from exc
        if not isinstance(manifest, dict):
            raise HarnessError(
                "trace_corrupt",
                f"trace {trace_id} manifest is not an object",
                detail={"trace_id": trace_id},
            )

        spans: list[SpanRecord] = []
        spans_bytes: bytes | None = None
        if spans_path.is_file():
            try:
                spans_bytes = spans_path.read_bytes()
                text = spans_bytes.decode("utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise HarnessError(
                    "trace_corrupt",
                    f"trace {trace_id} spans.jsonl is unreadable",
                    detail={"trace_id": trace_id},
                ) from exc
            expected_hash = manifest.get("spans_sha256")
            if expected_hash is not None:
                actual_hash = hashlib.sha256(spans_bytes).hexdigest()
                if not isinstance(expected_hash, str) or (
                    actual_hash != expected_hash.lower()
                ):
                    raise HarnessError(
                        "trace_corrupt",
                        f"trace {trace_id} spans.jsonl hash mismatch",
                        detail={
                            "trace_id": trace_id,
                            "expected": expected_hash,
                            "actual": actual_hash,
                        },
                    )
            for line_number, line in enumerate(text.splitlines(), 1):
                if not line.strip():
                    continue
                try:
                    span = SpanRecord.model_validate_json(line)
                except ValidationError as exc:
                    raise HarnessError(
                        "trace_corrupt",
                        f"trace {trace_id} spans.jsonl line "
                        f"{line_number} is invalid",
                        detail={"trace_id": trace_id, "line": line_number},
                    ) from exc
                if span.trace_id != trace_id:
                    raise HarnessError(
                        "trace_corrupt",
                        f"span {span.span_id} belongs to "
                        f"{span.trace_id!r}, not {trace_id!r}",
                        detail={"trace_id": trace_id, "line": line_number},
                    )
                spans.append(span)
        return manifest, spans

    def _build_trace_view(
        self,
        trace_id: str,
        manifest: dict[str, Any],
        spans: list[SpanRecord],
    ) -> TraceView:
        nodes: dict[str, SpanNode] = {}
        for span in spans:
            if span.span_id in nodes:
                raise HarnessError(
                    "trace_corrupt",
                    f"trace {trace_id} has duplicate span id {span.span_id}",
                    detail={"trace_id": trace_id},
                )
            nodes[span.span_id] = SpanNode(
                span_id=span.span_id,
                parent_span_id=span.parent_span_id,
                type=span.type,
                name=span.name,
                status=span.status,
                start_time=span.start_time,
                end_time=span.end_time,
                workspace_commit_before=span.workspace_commit_before,
                workspace_commit_after=span.workspace_commit_after,
            )

        roots: list[SpanNode] = []
        for span in spans:
            node = nodes[span.span_id]
            if (
                span.parent_span_id is not None
                and span.parent_span_id == span.span_id
            ):
                raise HarnessError(
                    "trace_corrupt",
                    f"span {span.span_id} is its own parent",
                    detail={"trace_id": trace_id, "span_id": span.span_id},
                )
            parent = (
                nodes.get(span.parent_span_id)
                if span.parent_span_id
                else None
            )
            if parent is not None:
                parent.children.append(node)
            else:
                roots.append(node)

        # Every validated span must be reachable from a root.  With a single
        # parent per span this is what rejects cyclic components; the walk is
        # iterative so a deeply nested tree cannot exhaust the Python stack.
        reachable: set[str] = set()
        stack: list[SpanNode] = list(roots)
        while stack:
            current = stack.pop()
            if current.span_id in reachable:
                continue
            reachable.add(current.span_id)
            stack.extend(current.children)
        if len(reachable) != len(nodes):
            unreachable = sorted(set(nodes) - reachable)
            raise HarnessError(
                "trace_corrupt",
                f"trace {trace_id} has a cyclic span graph",
                detail={"trace_id": trace_id, "span_ids": unreachable},
            )

        self._sort_tree(roots)
        manifest_trace_id = manifest.get("trace_id")
        return TraceView(
            trace_id=(
                manifest_trace_id
                if isinstance(manifest_trace_id, str)
                else trace_id
            ),
            manifest=manifest,
            tree=roots,
        )

    @classmethod
    def _sort_tree(cls, nodes: list[SpanNode]) -> None:
        groups: list[list[SpanNode]] = [nodes]
        while groups:
            group = groups.pop()
            group.sort(key=lambda node: (node.start_time, node.span_id))
            groups.extend(node.children for node in group)

    @staticmethod
    def _validate_config(
        config: dict[str, Any] | None,
    ) -> RuntimeConfig | None:
        if config is None:
            return None
        try:
            return RuntimeConfig.model_validate(config)
        except ValidationError as exc:
            errors = [
                {
                    "loc": list(error.get("loc", ())),
                    "msg": error.get("msg", ""),
                    "type": error.get("type", ""),
                }
                for error in exc.errors(
                    include_url=False, include_context=False
                )
            ]
            raise HarnessError(
                "invalid_config",
                "runtime config is invalid",
                detail={"errors": errors},
            ) from exc

    async def _execute(
        self,
        handle: _RunHandle,
        request: CreateRunRequest,
        config: RuntimeConfig | None,
    ) -> RunResult:
        close_status: str | None = None
        try:
            result = await handle.runtime.start(
                request.task,
                config,
                run_id=handle.run_id,
                trace_id=handle.trace_id,
            )
            handle.result = result
            # Paused / waiting-for-approval results are not terminal: the trace
            # stays open so a later resume can keep writing to it.
            await self._finalize_if_terminal(handle, result.status)
            return result
        except asyncio.CancelledError:
            handle.terminal_state = RunState.FAILED
            close_status = _TRACE_CANCELLED
            raise
        except Exception:
            handle.terminal_state = RunState.FAILED
            close_status = RunState.FAILED.value
            raise
        finally:
            handle.updated_at = datetime.now(timezone.utc)
            if close_status is not None and not handle.trace_closed:
                handle.trace_closed = True
                await self._close_trace(handle.trace_id, close_status)
            if close_status is not None:
                await self._close_sandbox(handle)

    async def _finalize_if_terminal(
        self, handle: _RunHandle, status: RunState
    ) -> None:
        """Close the trace (once) and sandbox when ``status`` is terminal."""
        if status not in _TERMINAL_STATES:
            return
        if not handle.trace_closed:
            handle.terminal_state = status
            handle.trace_closed = True
            handle.updated_at = datetime.now(timezone.utc)
            await self._close_trace(handle.trace_id, status.value)
        await self._close_sandbox(handle)

    async def _close_sandbox(self, handle: _RunHandle) -> None:
        """Best-effort runtime sandbox cleanup; never changes run status."""
        if handle.sandbox_closed:
            return
        handle.sandbox_closed = True
        aclose = getattr(handle.runtime, "aclose", None)
        if not callable(aclose):
            return
        try:
            await self._resolve(aclose())
        except Exception:  # noqa: BLE001 - cleanup is best effort
            logger.warning(
                "sandbox close failed for run %s",
                handle.run_id,
                exc_info=True,
            )

    async def _status_after_error(self, handle: _RunHandle) -> RunState:
        try:
            return await handle.runtime.status(handle.run_id)
        except Exception:  # noqa: BLE001 - unknown state is treated as failure
            logger.exception(
                "could not read status for run %s after error", handle.run_id
            )
            return RunState.FAILED

    def _on_task_done(
        self, handle: _RunHandle, task: asyncio.Task[RunResult]
    ) -> None:
        """Record terminal state and consume a dead task's exception.

        ``await service.wait(run_id)`` still re-raises; reading
        ``task.exception()`` here only prevents asyncio's "exception was never
        retrieved" leak when nobody awaits the run.
        """
        handle.updated_at = datetime.now(timezone.utc)
        if task.cancelled():
            handle.terminal_state = RunState.FAILED
            if not handle.trace_closed:
                # Cancelled before the coroutine ever started: ``_execute``'s
                # finally never ran, so close the trace from the callback.
                handle.trace_closed = True
                asyncio.get_running_loop().create_task(
                    self._close_trace(handle.trace_id, _TRACE_CANCELLED)
                )
            if not handle.sandbox_closed:
                asyncio.get_running_loop().create_task(
                    self._close_sandbox(handle)
                )
            return

        error = task.exception()
        if error is not None:
            handle.terminal_state = RunState.FAILED
            logger.error(
                "run %s background task failed: %s",
                handle.run_id,
                error,
                exc_info=error,
            )
            return

        result = task.result()
        handle.result = result
        if result.status in _TERMINAL_STATES:
            handle.terminal_state = result.status

    async def _close_trace(self, trace_id: str, status: str) -> None:
        if self.trace_lifecycle is None:
            return
        try:
            await self.trace_lifecycle.close(trace_id, status)
        except Exception:  # noqa: BLE001 - trace failure must not fail the run
            logger.exception("failed to close trace %s", trace_id)

    async def _view(self, handle: _RunHandle) -> RunView:
        current_step_id: str | None = None
        budget: dict[str, Any] = {}
        workspace_commit: str | None = None
        view_method = getattr(handle.runtime, "view", None)
        if callable(view_method):
            try:
                projection = await self._resolve(view_method(handle.run_id))
            except HarnessError as exc:
                if exc.code != "run_not_found":
                    # A corrupt or failed state store must surface instead of
                    # being projected as an empty run.
                    logger.exception(
                        "run view projection failed for %s", handle.run_id
                    )
                    raise
                projection = None
            except Exception:
                logger.exception(
                    "run view projection failed for %s", handle.run_id
                )
                raise
            if isinstance(projection, dict):
                current_step_id = projection.get("current_step_id")
                budget = projection.get("budget") or {}
                workspace_commit = projection.get("workspace_commit")
        status = handle.terminal_state
        if status is None:
            status = await handle.runtime.status(handle.run_id)
        handle.updated_at = datetime.now(timezone.utc)
        return RunView(
            run_id=handle.run_id,
            trace_id=handle.trace_id,
            status=status,
            current_step_id=current_step_id,
            budget=budget,
            workspace_commit=workspace_commit,
            updated_at=handle.updated_at,
        )

    def _persisted_view(self, row: dict, *, with_snapshot: bool) -> RunView:
        """Map one persisted ``runs`` row to a read-only ``RunView``.

        Pure projection: it never appends events, saves snapshots or writes
        idempotency keys.  Terminal statuses are returned unchanged; a
        non-terminal run with no live handle in this process is reported as
        ``INTERRUPTED`` (read-only visibility, not a resumable state).
        """
        run_id = row["run_id"]
        try:
            stored_status: RunState | None = RunState(row["status"])
        except ValueError:
            logger.warning(
                "run %s has unknown persisted status %r; reporting INTERRUPTED",
                run_id,
                row["status"],
            )
            stored_status = None

        if stored_status in _TERMINAL_PERSISTED_STATUSES:
            status = stored_status
        else:
            status = RunState.INTERRUPTED

        current_step_id: str | None = None
        budget: dict[str, Any] = {}
        workspace_commit: str | None = None
        if with_snapshot and self.state_store is not None:
            try:
                snapshot = self.state_store.load_latest_snapshot(run_id)
            except Exception:  # noqa: BLE001 - snapshot is optional detail
                logger.warning(
                    "failed to load snapshot for rehydrated run %s",
                    run_id,
                    exc_info=True,
                )
                snapshot = None
            if isinstance(snapshot, dict):
                current_step_id = snapshot.get("current_step_id")
                budget = snapshot.get("budget") or {}
                workspace_commit = snapshot.get("workspace_commit")

        updated_at = datetime.fromisoformat(
            row["updated"].replace("Z", "+00:00")
        )
        return RunView(
            run_id=run_id,
            trace_id=row.get("trace_id") or "",
            status=status,
            current_step_id=current_step_id,
            budget=budget,
            workspace_commit=workspace_commit,
            updated_at=updated_at,
        )

    def _handle(self, run_id: str) -> _RunHandle:
        handle = self._handles.get(run_id)
        if handle is None:
            raise HarnessError(
                "run_not_found",
                f"run {run_id} not found",
                detail={"run_id": run_id},
            )
        return handle


__all__ = ["HarnessControlService", "TraceLifecycle"]
