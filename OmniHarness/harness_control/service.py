"""Run lifecycle orchestration for the control plane (spec §10.2).

One ``HarnessRuntime`` is created per run, bound to that run's workspace and
shared StateStore (the factory owns the sharing strategy).  Runs execute in a
background ``asyncio.Task`` so no HTTP request blocks on them; the service keeps
the handle so status stays queryable after the task settles.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

from pydantic import ValidationError

from runtime.models import HarnessError, RunResult, RunState, RuntimeConfig

from .models import CreateRunRequest, RunView

logger = logging.getLogger(__name__)

_TERMINAL_STATES = frozenset({RunState.COMPLETED, RunState.FAILED})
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
    updated_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )


class HarnessControlService:
    """Owns control-plane runs and forwards lifecycle calls to their runtime."""

    def __init__(
        self,
        runtime_factory: Callable[[str], Any],
        trace_lifecycle: TraceLifecycle | None = None,
    ) -> None:
        self.runtime_factory = runtime_factory
        self.trace_lifecycle = trace_lifecycle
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
        """Refresh status from the run's runtime on every call."""
        handle = self._handle(run_id)
        return await self._view(handle)

    async def list(self) -> list[RunView]:
        # Snapshot before awaiting: a concurrent ``create`` mutates the dict,
        # which would otherwise raise "dictionary changed size during
        # iteration" or silently include a half-registered run.
        handles = list(self._handles.items())
        return [await self._view(handle) for _, handle in handles]

    def trace_id_for(self, run_id: str) -> str | None:
        handle = self._handles.get(run_id)
        return handle.trace_id if handle is not None else None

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

    # -- internals --------------------------------------------------------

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

    async def _finalize_if_terminal(
        self, handle: _RunHandle, status: RunState
    ) -> None:
        """Close the trace exactly once when ``status`` is terminal."""
        if status not in _TERMINAL_STATES or handle.trace_closed:
            return
        handle.terminal_state = status
        handle.trace_closed = True
        handle.updated_at = datetime.now(timezone.utc)
        await self._close_trace(handle.trace_id, status.value)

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
        status = handle.terminal_state
        if status is None:
            status = await handle.runtime.status(handle.run_id)
        handle.updated_at = datetime.now(timezone.utc)
        return RunView(
            run_id=handle.run_id,
            trace_id=handle.trace_id,
            status=status,
            current_step_id=None,
            budget={},
            workspace_commit=None,
            updated_at=handle.updated_at,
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
