"""Duplex barge-in controller (spec §8.4).

``DuplexInterruptController`` owns a per-run high-priority queue, routes an
interrupt to ``APPEND_CONSTRAINT`` or ``REWIND_AND_BRANCH`` and drives the
runtime's cancellation / rollback / resume protocol.  The runtime owns the
event-sourced side of the protocol; this module owns intent routing and the
public ``interrupt(run_id, request)`` seam.

The controller only touches the boundary seams through ``HarnessRuntime``
methods, so tests can drive the public seam with boundary fakes.
"""

from __future__ import annotations

import asyncio
import re
from enum import Enum
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .engine import HarnessRuntime

# Spec §8.4 keyword classifier.  "从第 N 步" is the numeric rewind form.
_REWIND_PATTERN = re.compile(r"(重来|回滚|撤销|从第\s*\d+\s*步)")


class InterruptMode(str, Enum):
    APPEND_CONSTRAINT = "APPEND_CONSTRAINT"
    REWIND_AND_BRANCH = "REWIND_AND_BRANCH"


class InterruptRequest(BaseModel):
    """Barge-in request body; exactly the public API schema (spec §8.4)."""

    model_config = ConfigDict(extra="forbid")

    instruction: str = Field(min_length=1)
    source: Literal["text", "voice_barge_in"] = "text"
    mode: InterruptMode | None = None
    target_step_id: str | None = None
    transcript_confidence: float | None = Field(default=None, ge=0.0, le=1.0)


class DuplexInterruptController:
    """Per-run high-priority interrupt queue + intent router."""

    def __init__(self, runtime: "HarnessRuntime", queue_size: int = 64) -> None:
        self.runtime = runtime
        self.queue_size = int(queue_size)
        self._queues: dict[str, asyncio.Queue] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    # -- public seam -------------------------------------------------------

    async def interrupt(self, run_id: str, request: InterruptRequest) -> None:
        """Enqueue and apply one interrupt for ``run_id``.

        Enqueueing happens first so concurrent interrupts are observable as
        queue pressure; a per-run lock then serializes application.  A second
        interrupt can therefore never interleave its cancellation and rollback
        with the first one.
        """
        if not isinstance(request, InterruptRequest):
            request = InterruptRequest.model_validate(request)
        queue = self._queue_for(run_id)
        await queue.put(request)
        try:
            async with self._lock_for(run_id):
                await self._apply(run_id, request)
        finally:
            # The queue is a high-priority signal.  Each caller applies its own
            # request, so draining one entry keeps the bounded queue from
            # growing when interrupts arrive in a burst.
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass

    # -- routing -----------------------------------------------------------

    @staticmethod
    def classify(instruction: str) -> tuple[InterruptMode, str, float]:
        """Return ``(mode, rule, confidence)`` for a bare instruction."""
        match = _REWIND_PATTERN.search(instruction or "")
        if match:
            return (
                InterruptMode.REWIND_AND_BRANCH,
                match.group(0),
                0.9,
            )
        return InterruptMode.APPEND_CONSTRAINT, "default_append", 0.0

    def _route(
        self, request: InterruptRequest
    ) -> tuple[InterruptMode, dict[str, object]]:
        if request.mode is not None:
            return request.mode, {
                "mode_source": "explicit",
                "classifier_rule": "explicit",
                "classifier_confidence": 1.0,
            }
        mode, rule, confidence = self.classify(request.instruction)
        return mode, {
            "mode_source": "classifier",
            "classifier_rule": rule,
            "classifier_confidence": confidence,
        }

    # -- application -------------------------------------------------------

    async def _apply(self, run_id: str, request: InterruptRequest) -> None:
        mode, routing = self._route(request)
        info = await self.runtime.begin_interrupt(run_id, request)
        if info.get("terminal"):
            await self.runtime.record_interrupt_rejected(
                run_id,
                {
                    "reason": "run_terminal",
                    "instruction": request.instruction,
                    "source": request.source,
                    "mode": mode.value,
                },
            )
            return

        low_confidence = bool(
            request.source == "voice_barge_in"
            and request.transcript_confidence is not None
            and request.transcript_confidence < 0.6
        )
        status = info.get("run_status")
        run_step = int(info.get("step") or 0)
        if status in ("EXECUTING_TOOL", "OBSERVING"):
            planning_from = run_step + 1
        else:
            planning_from = run_step
        restart: int = planning_from

        applied: dict[str, object] = {
            "instruction": request.instruction,
            "source": request.source,
            "mode": mode.value,
            "target_step_id": request.target_step_id,
            "transcript_confidence": request.transcript_confidence,
            "low_confidence": low_confidence,
            "ignored_target_step_id": False,
            "stale_tool_results": int(info.get("stale_count") or 0),
            "interrupted_kind": info.get("kind") or "none",
            "interrupted_step_id": info.get("step_id"),
            "previous_step_id": info.get("previous_step_id"),
            **routing,
        }

        if low_confidence:
            # Safety first: the current work is already cancelled and rolled
            # back, but a low-confidence transcript must not auto-replan.
            applied["waiting_approval"] = True
            applied["action"] = "waiting_approval"
        elif mode == InterruptMode.REWIND_AND_BRANCH:
            target = request.target_step_id or info.get("previous_step_id")
            rewind = await self.runtime.rewind(run_id, target)
            if rewind.get("ok"):
                applied["branch"] = rewind.get("branch")
                applied["workspace_commit"] = rewind.get("commit")
                applied["rewound_to_step_id"] = rewind.get("target_step_id")
                applied["action"] = "rewind_and_branch"
                if rewind.get("restart_step") is not None:
                    restart = int(rewind["restart_step"])
            else:
                # Do not guess.  Record the rejection and fall back to the
                # conservative APPEND path so the run stays alive.
                await self.runtime.record_interrupt_rejected(
                    run_id,
                    {
                        "reason": rewind.get("reason") or "checkpoint_not_found",
                        "target_step_id": target,
                        "instruction": request.instruction,
                        "mode": mode.value,
                    },
                )
                applied["rejected"] = True
                applied["rejection_reason"] = (
                    rewind.get("reason") or "checkpoint_not_found"
                )
                applied["fallback"] = InterruptMode.APPEND_CONSTRAINT.value
                applied["action"] = "append_constraint"
                await self.runtime.append_instruction(
                    run_id, request.instruction
                )
        else:
            applied["ignored_target_step_id"] = (
                request.target_step_id is not None
            )
            applied["action"] = "append_constraint"
            await self.runtime.append_instruction(run_id, request.instruction)

        await self.runtime.record_interrupt_applied(run_id, applied)
        outcome = {
            "action": (
                "waiting_approval" if low_confidence else "resume"
            ),
            "mode": mode.value,
            "restart_step": restart,
            "interrupt_info": info,
            "applied": applied,
        }
        await self.runtime.resolve_interrupt(run_id, outcome)

    # -- per-run bookkeeping ----------------------------------------------

    def _queue_for(self, run_id: str) -> asyncio.Queue:
        queue = self._queues.get(run_id)
        if queue is None:
            queue = asyncio.Queue(maxsize=self.queue_size)
            self._queues[run_id] = queue
        return queue

    def _lock_for(self, run_id: str) -> asyncio.Lock:
        lock = self._locks.get(run_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[run_id] = lock
        return lock


__all__ = [
    "DuplexInterruptController",
    "InterruptMode",
    "InterruptRequest",
]
