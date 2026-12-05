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

from runtime.models import HarnessError, RunResult, RunState

from .models import CreateRunRequest, RunView

logger = logging.getLogger(__name__)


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

        The runtime is built for ``request.workspace_id``; the trace is opened
        before scheduling so the runtime receives its ``trace_id``.  The HTTP
        request returns as soon as the task is scheduled.
        """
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
        handle.task = asyncio.create_task(
            self._execute(handle, request), name=f"harness-run-{run_id}"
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
        return [await self._view(handle) for handle in self._handles.values()]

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
        await handle.runtime.resume(run_id, human_input)
        return await self._view(handle)

    async def cancel(
        self, run_id: str, reason: str = "cancelled"
    ) -> RunView:
        handle = self._handle(run_id)
        await handle.runtime.cancel(run_id, reason)
        return await self._view(handle)

    async def interrupt(self, run_id: str, request: Any) -> dict[str, Any]:
        handle = self._handle(run_id)
        return await handle.runtime.interrupt(run_id, request)

    # -- internals --------------------------------------------------------

    async def _execute(
        self, handle: _RunHandle, request: CreateRunRequest
    ) -> RunResult:
        terminal = RunState.FAILED
        try:
            result = await handle.runtime.start(
                request.task,
                request.config,
                run_id=handle.run_id,
                trace_id=handle.trace_id,
            )
            handle.result = result
            terminal = result.status
            return result
        finally:
            # A cancelled/errored background run is terminal FAILED even when
            # the runtime did not get far enough to return a result.
            handle.updated_at = datetime.now(timezone.utc)
            await self._close_trace(handle.trace_id, terminal)

    async def _close_trace(self, trace_id: str, status: RunState) -> None:
        if self.trace_lifecycle is None:
            return
        try:
            await self.trace_lifecycle.close(trace_id, status.value)
        except Exception:  # noqa: BLE001 - trace failure must not fail the run
            logger.exception("failed to close trace %s", trace_id)

    async def _view(self, handle: _RunHandle) -> RunView:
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
