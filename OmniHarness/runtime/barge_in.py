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
import inspect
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
    # Optional per spec §8.4: REWIND defaults to the previous checkpoint when
    # this is absent.  An explicitly empty target is never a valid step id.
    target_step_id: str | None = Field(default=None, min_length=1)
    transcript_confidence: float | None = Field(default=None, ge=0.0, le=1.0)


class DuplexInterruptController:
    """Per-run high-priority interrupt queue + intent router."""

    def __init__(self, runtime: "HarnessRuntime", queue_size: int = 64) -> None:
        self.runtime = runtime
        self.queue_size = int(queue_size)
        self._queues: dict[str, asyncio.Queue] = {}

    # -- public seam -------------------------------------------------------

    async def interrupt(
        self, run_id: str, request: InterruptRequest
    ) -> dict[str, object]:
        """Enqueue and apply one interrupt for ``run_id``.

        Always returns a structured outcome (never raises for a terminal run).
        Enqueueing happens first so concurrent interrupts are observable as
        queue pressure; the runtime-wide per-run lock then serializes
        application across all controller instances.
        """
        if not isinstance(request, InterruptRequest):
            request = InterruptRequest.model_validate(request)
        checker = getattr(self.runtime, "run_exists", None)
        if callable(checker):
            known = checker(run_id)
            if inspect.isawaitable(known):
                known = await known
            if not known:
                # Never fabricate an event stream for an id that was never
                # created; the API maps this structured rejection to 404.
                return {
                    "status": "rejected",
                    "reason": "run_not_found",
                    "appended": False,
                }
        queue = self._queue_for(run_id)
        await queue.put(request)
        try:
            async with self.runtime.interrupt_lock(run_id):
                return await self._apply(run_id, request)
        finally:
            # The queue is a high-priority signal.  Each caller applies its own
            # request, so draining one entry keeps the bounded queue from
            # growing when interrupts arrive in a burst.
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            if queue.empty():
                self._queues.pop(run_id, None)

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

    async def _apply(
        self, run_id: str, request: InterruptRequest
    ) -> dict[str, object]:
        mode, routing = self._route(request)
        low_confidence = bool(
            request.source == "voice_barge_in"
            and request.transcript_confidence is not None
            and request.transcript_confidence < 0.6
        )
        info: dict[str, object] = {}
        applied: dict[str, object] = {
            "instruction": request.instruction,
            "source": request.source,
            "mode": mode.value,
            "target_step_id": request.target_step_id,
            "transcript_confidence": request.transcript_confidence,
            "low_confidence": low_confidence,
            "ignored_target_step_id": False,
            "stale_tool_results": 0,
            **routing,
        }
        restart = 0
        outcome: dict[str, object] | None = None
        result: dict[str, object] | None = None
        try:
            info = await self.runtime.begin_interrupt(run_id, request)
            if info.get("terminal"):
                rejection = {
                    "reason": "run_terminal",
                    "instruction": request.instruction,
                    "source": request.source,
                    "mode": mode.value,
                    "raced": bool(info.get("raced")),
                }
                appended = await self.runtime.record_interrupt_rejected(
                    run_id, rejection
                )
                if info.get("raced"):
                    # No loop can consume the outcome after RUN_FINISHED.
                    self.runtime.abandon_interrupt(run_id)
                result = {
                    "status": "rejected",
                    "reason": "run_terminal",
                    "mode": mode.value,
                    "appended": bool(appended),
                    "raced": bool(info.get("raced")),
                    "run_status": info.get("run_status"),
                }
                outcome = {
                    "action": "terminal",
                    "mode": mode.value,
                    "interrupt_info": info,
                }
                return result

            applied["stale_tool_results"] = int(
                info.get("stale_count") or 0
            )
            applied["interrupted_kind"] = info.get("kind") or "none"
            applied["interrupted_step_id"] = info.get("step_id")
            applied["previous_step_id"] = info.get("previous_step_id")
            status = info.get("run_status")
            run_step = int(info.get("step") or 0)
            if status in ("EXECUTING_TOOL", "OBSERVING"):
                restart = run_step + 1
            else:
                restart = run_step

            if low_confidence:
                # Safety first: the work is cancelled/cleaned up, but a
                # low-confidence transcript must not auto-replan.
                applied["waiting_approval"] = True
                applied["action"] = "waiting_approval"
                await self.runtime.record_interrupt_applied(run_id, applied)
                result = {
                    "status": "applied",
                    "mode": mode.value,
                    "action": "waiting_approval",
                    "appended": True,
                }
                outcome = {
                    "action": "waiting_approval",
                    "mode": mode.value,
                    "restart_step": restart,
                    "interrupt_info": info,
                    "applied": applied,
                }
            elif mode == InterruptMode.REWIND_AND_BRANCH:
                target = request.target_step_id or info.get(
                    "previous_step_id"
                )
                rewind = await self.runtime.rewind(run_id, target)
                if rewind.get("ok"):
                    applied["branch"] = rewind.get("branch")
                    applied["workspace_commit"] = rewind.get("commit")
                    applied["rewound_to_step_id"] = rewind.get(
                        "target_step_id"
                    )
                    applied["action"] = "rewind_and_branch"
                    if rewind.get("restart_step") is not None:
                        restart = int(rewind["restart_step"])
                    # The checkpoint restore intentionally drops post-checkpoint
                    # messages; re-apply the user's instruction so the replanned
                    # LLM sees it (e.g. "方案 B").
                    await self.runtime.append_instruction(
                        run_id, request.instruction
                    )
                    await self.runtime.record_interrupt_applied(
                        run_id, applied
                    )
                    result = {
                        "status": "applied",
                        "mode": mode.value,
                        "action": "rewind_and_branch",
                        "branch": rewind.get("branch"),
                        "appended": True,
                    }
                    outcome = {
                        "action": "resume",
                        "mode": mode.value,
                        "restart_step": restart,
                        "interrupt_info": info,
                        "applied": applied,
                    }
                else:
                    # Do not guess and do not silently degrade to APPEND.  The
                    # run is parked for a human, with the instruction recorded
                    # only in the rejection/applied events.
                    reason = (
                        rewind.get("reason") or "checkpoint_not_found"
                    )
                    rejected_appended = (
                        await self.runtime.record_interrupt_rejected(
                            run_id,
                            {
                                "reason": reason,
                                "target_step_id": target,
                                "instruction": request.instruction,
                                "mode": mode.value,
                            },
                        )
                    )
                    applied["rejected"] = True
                    applied["rejection_reason"] = reason
                    applied["action"] = "rejected"
                    applied["waiting_approval"] = True
                    await self.runtime.record_interrupt_applied(
                        run_id, applied
                    )
                    result = {
                        "status": "rejected",
                        "reason": reason,
                        "mode": mode.value,
                        "appended": bool(rejected_appended),
                    }
                    outcome = {
                        "action": "waiting_approval",
                        "mode": mode.value,
                        "restart_step": restart,
                        "interrupt_info": info,
                        "applied": applied,
                    }
            else:
                applied["ignored_target_step_id"] = (
                    request.target_step_id is not None
                )
                applied["action"] = "append_constraint"
                await self.runtime.append_instruction(
                    run_id, request.instruction
                )
                await self.runtime.record_interrupt_applied(run_id, applied)
                result = {
                    "status": "applied",
                    "mode": mode.value,
                    "action": "append_constraint",
                    "appended": True,
                    "ignored_target_step_id": applied[
                        "ignored_target_step_id"
                    ],
                }
                outcome = {
                    "action": "resume",
                    "mode": mode.value,
                    "restart_step": restart,
                    "interrupt_info": info,
                    "applied": applied,
                }
            return result
        except Exception as exc:  # noqa: BLE001 - application must resolve
            code = getattr(exc, "code", None) or "interrupt_failed"
            message = getattr(exc, "message", None) or str(exc)
            rejection = {
                "reason": code,
                "error": message,
                "instruction": request.instruction,
                "target_step_id": request.target_step_id,
                "mode": mode.value,
            }
            append_ok = False
            try:
                append_ok = await self.runtime.record_interrupt_rejected(
                    run_id, rejection
                )
            except Exception:  # pragma: no cover - best effort only
                append_ok = False
            try:
                await self.runtime.record_interrupt_applied(
                    run_id,
                    {
                        **applied,
                        "rejected": True,
                        "rejection_reason": code,
                        "action": "interrupt_failed",
                        "waiting_approval": True,
                        "error": message,
                    },
                )
            except Exception:  # pragma: no cover - best effort only
                pass
            try:
                await self.runtime.park_interrupt_for_approval(run_id)
            except Exception:  # pragma: no cover - best effort only
                pass
            outcome = {
                "action": "waiting_approval",
                "mode": mode.value,
                "restart_step": restart,
                "interrupt_info": info,
                "applied": applied,
            }
            return {
                "status": "rejected",
                "reason": code,
                "mode": mode.value,
                "appended": bool(append_ok),
                "error": message,
            }
        finally:
            # Never leave the loop waiting for an outcome that will not come.
            if outcome is None:
                outcome = {
                    "action": "waiting_approval",
                    "mode": mode.value,
                    "restart_step": restart,
                    "interrupt_info": info,
                    "applied": applied,
                }
            try:
                await self.runtime.resolve_interrupt(run_id, outcome)
            except Exception:  # pragma: no cover - last resort cleanup
                self.runtime.abandon_interrupt(run_id)
            self.runtime.clear_interrupted_rollback(run_id)

    # -- per-run bookkeeping ----------------------------------------------

    def _queue_for(self, run_id: str) -> asyncio.Queue:
        queue = self._queues.get(run_id)
        if queue is None:
            queue = asyncio.Queue(maxsize=self.queue_size)
            self._queues[run_id] = queue
        return queue


__all__ = [
    "DuplexInterruptController",
    "InterruptMode",
    "InterruptRequest",
]
