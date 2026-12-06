"""Event-sourced five-step execution loop (spec §8.1, §8.2, §8.7).

``HarnessRuntime`` owns one run at a time::

    INIT -> PLANNING -> EXECUTING_TOOL -> OBSERVING -> PLANNING -> ...
                                                       -> COMPLETED

Every transition and every LLM/tool boundary call is appended to the
``StateStore`` event stream.  A snapshot is written after each legal state
transition, when the messages, tool-call count, token count and workspace HEAD
for that transition are final.  There is deliberately no mid-event cadence
snapshot: a snapshot must never capture a partially applied event.

Optional seams (budget, compactor, tracer and workspace checkpoints) are
duck-typed.  Phase 3 Tasks 5-8 can pass their implementations without this
module importing them.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from .governance import BudgetConfig, BudgetGuard
from .idempotency import IdempotentToolWrapper
from .models import (
    HarnessError,
    LLMResponse,
    RunResult,
    RunState,
    RuntimeConfig,
    ToolContext,
    ToolResult,
)
from .state_store import StateStore

_TERMINAL_STATES = frozenset({RunState.COMPLETED, RunState.FAILED})

# A budget or loop violation is not a technical failure: the run is suspended
# and handed to a human instead of being rewritten to FAILED (spec §8.5).
_SUSPENSION_CODES = frozenset({"budget_exceeded", "loop_detected"})

logger = logging.getLogger(__name__)

# Cancel marks the child and kills the process group before waiting for it.
# The bounded await is short: a child that cannot be stopped must not keep a
# control-plane cancel (or the run lock) hostage indefinitely.
_CANCEL_CHILD_TIMEOUT = 1.0


class _RunPaused(Exception):
    """Internal control-flow signal: the loop must stop and stay INTERRUPTED."""


class _RunCancelled(Exception):
    """Internal control-flow signal: the loop must stop after a cancel."""


# Sentinel returned by ``_call_tracked`` when a barge-in cancelled the current
# LLM/tool await.  The loop coordinates with ``DuplexInterruptController``
# through the per-run interrupt record instead of propagating CancelledError.
_CALL_INTERRUPTED = object()


class _RunControl:
    """Per-loop cooperative stop flags.

    ``pause``/``cancel`` are called from outside the loop while it is awaiting
    the LLM, a tool or the store.  The flags are observed at every await
    boundary; they are never persisted (events are the only persisted truth).
    """

    __slots__ = ("pause", "cancel")

    def __init__(self) -> None:
        self.pause = False
        self.cancel = False


# Spec §8.1.1.  FAILED is reachable from every active state via cancel, and the
# runtime uses it for terminal failures too.
_LEGAL_TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.INIT: frozenset({RunState.PLANNING, RunState.FAILED}),
    RunState.PLANNING: frozenset(
        {
            RunState.EXECUTING_TOOL,
            RunState.WAITING_APPROVAL,
            RunState.COMPLETED,
            RunState.FAILED,
        }
    ),
    RunState.EXECUTING_TOOL: frozenset(
        {RunState.OBSERVING, RunState.INTERRUPTED, RunState.FAILED}
    ),
    RunState.OBSERVING: frozenset(
        {RunState.PLANNING, RunState.COMPLETED, RunState.FAILED}
    ),
    RunState.INTERRUPTED: frozenset(
        {
            RunState.PLANNING,
            RunState.EXECUTING_TOOL,
            RunState.OBSERVING,
            RunState.WAITING_APPROVAL,
            RunState.FAILED,
        }
    ),
    RunState.WAITING_APPROVAL: frozenset(
        {RunState.PLANNING, RunState.EXECUTING_TOOL, RunState.FAILED}
    ),
    RunState.COMPLETED: frozenset(),
    RunState.FAILED: frozenset(),
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _coerce_state(value: object) -> RunState | None:
    if isinstance(value, RunState):
        return value
    if isinstance(value, str) and value:
        try:
            return RunState(value)
        except ValueError:
            return None
    return None


def _json_safe(value: Any) -> Any:
    """Return a JSON-round-trippable copy, stringifying unknown values."""
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return str(value)


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _args_hash(args: Any) -> str:
    """Stable replay key for tool arguments (spec §9.3)."""
    return hashlib.sha256(
        _canonical_json(args if args is not None else {}).encode("utf-8")
    ).hexdigest()


def _estimate_tokens(messages: list[dict]) -> int:
    payload = _canonical_json(messages)
    return max(1, len(payload) // 4)


def _usage_tokens(usage: dict | None) -> int:
    usage = usage or {}
    total = usage.get("total_tokens")
    if total is None:
        total = int(usage.get("input_tokens") or 0) + int(
            usage.get("output_tokens") or 0
        )
    return int(total or 0)


def _coerce_arguments(value: object) -> object:
    """Match the live tool-call path: decode JSON strings before storage."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    if value is None:
        return {}
    return value


def _assistant_message(payload: dict) -> dict:
    return {
        "role": "assistant",
        "content": payload.get("content"),
        "tool_calls": [
            {
                "id": call.get("id"),
                "type": "function",
                "function": {
                    "name": call.get("name"),
                    "arguments": _canonical_json(
                        _coerce_arguments(call.get("arguments"))
                    ),
                },
            }
            for call in (payload.get("tool_calls") or [])
            if isinstance(call, dict)
        ],
    }


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _get(value: object, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


class HarnessRuntime:
    """Five-step event-sourced runtime.

    ``budget`` is expected to expose ``check_llm``, ``record_llm_usage`` and
    ``check_tool``.  A ``BudgetConfig`` (or plain mapping) is wrapped in a
    ``BudgetGuard`` so callers may pass either the policy or the guard.
    ``compactor`` exposes ``compact(run_id, messages)``.
    ``tracer`` exposes ``span(trace_id, type, name, *, parent_span_id=None,
    input=None)`` returning an async context manager.  Runtime fields such as
    ``run_id`` and ``step_id`` travel inside ``input``.  ``tools`` may be a plain ``ToolRegistryProtocol``
    or an ``IdempotentToolWrapper``; the wrapper is detected from its
    ``execute`` signature.  ``tool_specs`` optionally injects the ToolSpec list
    (or name map); otherwise it is read once per run from ``list_tools()``.
    Non-idempotent specs are routed through an ``IdempotentToolWrapper`` built
    around the plain registry when the caller did not supply one; idempotent
    specs and tools without specs execute directly.
    """

    def __init__(
        self,
        store: StateStore,
        llm,
        tools,
        workspace,
        sandbox,
        *,
        budget=None,
        compactor=None,
        tracer=None,
        tool_specs=None,
    ) -> None:
        self.store = store
        self.llm = llm
        self.tools = tools
        self.workspace = workspace
        self.sandbox = sandbox
        self._budget_from_constructor = budget is not None
        self.budget = self._coerce_budget(budget)
        self.compactor = compactor
        self.tracer = tracer
        # Optional ToolSpec seam (Task 5): a list of ToolSpec or a
        # name -> ToolSpec map.  When absent the specs are read once per run
        # from ``tools.list_tools()`` (or the wrapped registry).  Non-idempotent
        # specs are routed through an internally constructed wrapper.
        self.tool_specs = tool_specs
        self._idempotent_wrapper = None
        self._runs: dict[str, dict[str, Any]] = {}
        self._statuses: dict[str, RunState] = {}
        self._controls: dict[str, _RunControl] = {}
        # One mutation lock per run.  It serializes event appends, transitions
        # and the terminal cancel sequence so a late loop append can never land
        # after RUN_FINISHED.
        self._locks: dict[str, asyncio.Lock] = {}
        # Barge-in coordination (Task 8): the LLM/tool coroutine currently in
        # flight per run, and the optional controller installed via
        # ``HarnessRuntime.interrupt``.
        self._current_tasks: dict[str, dict[str, Any]] = {}
        self.interrupt_controller = None
        # Runtime-level per-run interrupt serialization: every controller for a
        # run shares this lock, so two controller instances cannot interleave.
        self._interrupt_locks: dict[str, asyncio.Lock] = {}
        # Runs whose five-step loop is currently executing.  A no-child-task
        # interrupt on such a run must be consumed before a second interrupt can
        # apply; a seeded/suspended run without a loop does not wait.
        self._active_loops: set[str] = set()

    # -- public API --------------------------------------------------------

    async def status(self, run_id: str) -> RunState:
        """Return the in-memory state, else the persisted projection.

        Unknown runs read as ``INIT``.  Store failures are not converted into
        ``INIT``: a broken store is an operational error and must surface.
        """
        current = self._statuses.get(run_id)
        if current is not None:
            return current

        events = await self._call(self.store.load_events, run_id)
        persisted = self._status_from_events(events)
        if persisted is not None:
            return persisted

        snapshot = await self._call(self.store.load_latest_snapshot, run_id)
        if isinstance(snapshot, dict):
            persisted = _coerce_state(snapshot.get("state") or snapshot.get("status"))
            if persisted is not None:
                return persisted

        runs = await self._call(self.store.list_runs)
        for row in runs:
            if row.get("run_id") == run_id:
                persisted = _coerce_state(row.get("status"))
                if persisted is not None:
                    return persisted
        return RunState.INIT

    async def run_exists(self, run_id: str) -> bool:
        """Return whether ``run_id`` has any live or persisted identity.

        Public counterpart to ``_run_exists`` for control-plane routes that
        must answer 404 for an unknown run before invoking ``interrupt``.
        """
        return await self._run_exists(run_id)

    async def view(self, run_id: str) -> dict[str, Any]:
        """Read-only projection of ``run_id`` for the control plane.

        Returns the latest LLM/tool boundary step, the budget snapshot and the
        workspace commit.  Nothing is appended to the event stream and the
        runtime registry is not mutated: an unloaded run is replayed from its
        persisted events/snapshot purely to project it.
        """
        run = self._runs.get(run_id)
        if run is None:
            replay = await self._replay_state(run_id)
            run = replay["run"]
            budget = replay.get("budget")
            if not isinstance(budget, dict):
                budget = {}
        else:
            budget = await self._budget_snapshot(run_id)
            if not isinstance(budget, dict):
                budget = {}
        return {
            "current_step_id": run.get("current_step_id"),
            "budget": budget,
            "workspace_commit": run.get("workspace_commit"),
        }

    async def pause(self, run_id: str) -> None:
        """Pause an active run and leave it ``INTERRUPTED``.

        The legal transition table has no ``PLANNING``/``OBSERVING`` ->
        ``INTERRUPTED`` edge, so the PAUSE event is appended directly and the
        event projection (and ``status``) maps it to ``INTERRUPTED``.  A run
        already paused is a no-op; a terminal run raises ``run_terminal``.
        A paused run's prior state is persisted and restored by ``resume``.
        """
        run = await self._load_run(run_id)
        status = run["status"]
        if status in _TERMINAL_STATES:
            raise HarnessError(
                "run_terminal",
                f"cannot pause a terminal run: {run_id}",
                detail={"status": status.value},
            )
        # A pause abandons any in-flight LLM call: refund the reservation now
        # so it cannot leak if the response is never recorded.
        await self._release_pending_llm(run_id)
        if status == RunState.INTERRUPTED:
            return

        control = self._controls.get(run_id)
        if control is not None:
            control.pause = True
        lock = self._lock_for(run_id)
        async with lock:
            # The loop may have reached a terminal state while we waited.
            status = run["status"]
            if status in _TERMINAL_STATES:
                raise HarnessError(
                    "run_terminal",
                    f"cannot pause a terminal run: {run_id}",
                    detail={"status": status.value},
                )
            if status == RunState.INTERRUPTED:
                return
            run["status"] = RunState.INTERRUPTED
            self._statuses[run_id] = RunState.INTERRUPTED
            await self._append_locked(
                run_id,
                "PAUSE",
                {"previous_state": status.value, "reason": "paused"},
            )

    async def cancel(self, run_id: str, reason: str = "cancelled") -> None:
        """Cancel an active run, persist FAILED and release its sandbox.

        ``reason`` is metadata only: the stable error code is always
        ``"cancelled"``.  An unknown run raises ``run_not_found``; a terminal
        run is an idempotent no-op (no duplicate ``RUN_FINISHED`` and no second
        sandbox release).  Raising for an unknown run is deliberate: cancel
        must never fabricate a FAILED run that was never created.  Only the
        sandbox process group is killed; the runtime never stops or deletes the
        sandbox/workspace volume.

        The order is fixed and must not regress to "await the child, then
        kill": mark the control flag, mark and cancel the active child, *kill
        the process group immediately*, then await the child with a short
        timeout.  A child blocked in sandbox exec can therefore never deadlock
        the cancel path, and a child that refuses to die only produces a
        warning instead of keeping the run lock forever.
        """
        run = await self._load_run(run_id)
        if run["status"] in _TERMINAL_STATES:
            return

        control = self._controls.get(run_id)
        if control is not None:
            control.cancel = True

        info = self._current_tasks.get(run_id)
        child = info.get("task") if info is not None else None
        if info is not None:
            info["interrupt_cancelled"] = True
            interrupt = run.get("interrupt")
            if interrupt is not None:
                interrupt["task_cancelled"] = True
            if child is not None:
                child.cancel()

        # Kill before awaiting the child: a child blocked in a sandbox exec is
        # only released by the process-group kill, not by cancellation alone.
        # The sandbox is released exactly once on this path.
        await self._release_sandbox(run_id, run)
        if child is not None:
            await self._wait_child_dead(run_id, child)

        # Settle stale work only after the child is dead: the abandoned LLM
        # reservation must never survive the cancel.
        await self._release_pending_llm(run_id)

        lock = self._lock_for(run_id)
        await lock.acquire()
        try:
            if run["status"] in _TERMINAL_STATES:
                return
            await self._append_locked(run_id, "CANCEL", {"reason": reason})
            await self._transition_locked(run_id, RunState.FAILED)
            await self._finish_locked(
                run_id,
                RunState.FAILED,
                error_code="cancelled",
                reason=reason,
            )
        finally:
            # A timed-out/stubborn child must not keep this lock hostage; a
            # later operation must always be able to acquire it.
            lock.release()

    # -- barge-in / duplex interrupt (spec §8.4) ---------------------------

    async def interrupt(self, run_id: str, request) -> dict[str, Any]:
        """Public duplex-interrupt seam (spec §8.2).

        Delegates to a lazily created ``DuplexInterruptController`` and returns
        the structured outcome (applied/rejected) instead of discarding it.
        """
        if self.interrupt_controller is None:
            from .barge_in import DuplexInterruptController

            self.interrupt_controller = DuplexInterruptController(self)
        return await self.interrupt_controller.interrupt(run_id, request)

    async def begin_interrupt(self, run_id: str, request) -> dict[str, Any]:
        """Persist INTERRUPT_REQUESTED, then cancel the in-flight work.

        The requested event is written *before* cancelling so the event stream
        always explains why an await disappeared.  Returns boundary facts the
        controller needs for intent routing (interrupted kind/step, previous
        checkpoint, stale count and the run's sandbox id).
        """
        run = await self._load_run(run_id)
        # A rollback marker belongs to one interrupt only.  A later interrupt
        # (APPEND or a rejected REWIND) must never make a subsequent REWIND skip
        # a real rollback.
        run.pop("interrupted_rollback_step", None)
        if run.get("finished") or run["status"] in _TERMINAL_STATES:
            return {
                "terminal": True,
                "kind": "none",
                "run_status": run["status"].value,
                "step": int(run.get("step") or 0),
            }
        interrupt = {
            "request": request,
            "event": asyncio.Event(),
            "consumed": asyncio.Event(),
            "outcome": None,
            "task_cancelled": False,
            # A no-child interrupt still must be consumed by an active loop
            # before a second interrupt may apply.
            "awaiting_consumption": run_id in self._active_loops,
        }
        run["interrupt"] = interrupt
        try:
            await self._append(
                run_id,
                "INTERRUPT_REQUESTED",
                {
                    "instruction": request.instruction,
                    "source": request.source,
                    "mode": (
                        request.mode.value
                        if getattr(request, "mode", None) is not None
                        else None
                    ),
                    "target_step_id": request.target_step_id,
                    "transcript_confidence": request.transcript_confidence,
                },
            )
        except HarnessError as exc:
            run["interrupt"] = None
            if exc.code != "run_terminal":
                raise
            # RUN_FINISHED won the race before INTERRUPT_REQUESTED.  Events
            # after RUN_FINISHED are forbidden, so no event is written.
            return {
                "terminal": True,
                "raced": True,
                "kind": "none",
                "run_status": run["status"].value,
                "step": int(run.get("step") or 0),
            }
        info = await self.cancel_current_task(run_id)
        info["run_status"] = run["status"].value
        info["step"] = int(run.get("step") or 0)
        info["previous_step_id"] = self._previous_checkpoint_step(
            run, info.get("step_id")
        )
        if run.get("finished") or run["status"] in _TERMINAL_STATES:
            # An active run lost the terminal race after cancelling.  The
            # controller records the rejection only if the append guard allows
            # it; no INTERRUPT_APPLIED may follow RUN_FINISHED.
            info["terminal"] = True
            info["raced"] = True
        return info

    async def cancel_current_task(self, run_id: str) -> dict[str, Any]:
        """Cancel the current LLM/tool coroutine and clean up its side effects.

        The child is marked, cancelled and then the sandbox process group is
        killed *before* the bounded await.  A child that ignores cancellation
        and returns anyway is recorded as a stale (discarded) tool result; a
        child that refuses to stop only logs a warning.  A tool that was
        executing is rolled back to its pre-call checkpoint.
        """
        run = self._runs.get(run_id) or {}
        interrupt = run.get("interrupt")
        info = self._current_tasks.get(run_id)
        result: dict[str, Any] = {
            "kind": "none",
            "step_id": None,
            "tool": None,
            "cancelled": False,
            "stale_count": 0,
            "sandbox_id": self._sandbox_id(run) if run else None,
            "step": int(run.get("step") or 0) if run else 0,
        }
        if info is None:
            # A no-child-task interrupt can hit while the loop is in
            # checkpoint/budget/LLM-response bookkeeping.  The assistant turn
            # may already be in the conversation, so settle it now regardless
            # of kind; otherwise the next LLM request is unbalanced.
            settlement = {}
            await self._settle_interrupted_tool(run_id, run, settlement)
            result["stale_count"] = int(settlement.get("stale_count") or 0)
            # A reservation can exist between ``_check_llm`` and child
            # registration; releasing an absent one is a no-op.
            await self._release_pending_llm(run_id)
            await self._release_sandbox(run_id, run)
            return result

        result.update(
            kind=info.get("kind", "none"),
            step_id=info.get("step_id"),
            tool=info.get("tool"),
            step=int(info.get("step") or 0),
        )
        if info.get("kind") == "llm":
            # The cancelled child will never return a response: release its
            # exact reservation id now so the interrupt cannot leak headroom.
            await self._release_pending_llm(run_id)
        info["interrupt_cancelled"] = True
        if interrupt is not None:
            interrupt["task_cancelled"] = True
        task: asyncio.Task | None = info.get("task")
        if task is not None:
            task.cancel()
        # Kill immediately after cancelling: never await the child first.
        await self._release_sandbox(run_id, run)
        returned, value = await self._wait_child_dead(run_id, task)
        result["cancelled"] = True

        await self._settle_interrupted_tool(
            run_id,
            run,
            info,
            late_result=value if returned else None,
        )
        result["stale_count"] = int(info.get("stale_count") or 0)

        if info.get("kind") == "tool" and info.get("step_id"):
            rollback = getattr(self.workspace, "rollback_to_step", None)
            if callable(rollback):
                try:
                    await self._call(rollback, info["step_id"])
                    run["interrupted_rollback_step"] = info["step_id"]
                except Exception as exc:
                    logger.warning(
                        "barge-in rollback failed for run %s step %s: %s",
                        run_id,
                        info["step_id"],
                        exc,
                    )
        return result

    async def rewind(self, run_id: str, target_step_id: str | None) -> dict[str, Any]:
        """Branch from a checkpoint and restore the run to that step.

        The target checkpoint must exist both in memory (or the persisted
        CHECKPOINT_CREATED stream) and, when the workspace exposes a validator,
        in the workspace.  A missing checkpoint is rejected instead of guessed.
        """
        run = await self._load_run(run_id)
        if not target_step_id:
            return {
                "ok": False,
                "reason": "checkpoint_not_found",
                "target_step_id": target_step_id,
            }
        record = await self._find_checkpoint(run_id, target_step_id)
        if record is None or not record.get("commit"):
            return {
                "ok": False,
                "reason": "checkpoint_not_found",
                "target_step_id": target_step_id,
            }
        creator = getattr(self.workspace, "create_branch", None)
        if not callable(creator):
            # REWIND must never pretend to have branched.  The controller turns
            # this into INTERRUPT_REJECTED and parks the run for a human.
            return {
                "ok": False,
                "reason": "branching_unavailable",
                "target_step_id": target_step_id,
            }
        n = int(run.get("rewind_count") or 0) + 1
        branch = f"rewind/{run_id}/{n}"
        await self._call(creator, branch, record["commit"])
        # Numbering is consumed only after the branch actually exists.
        run["rewind_count"] = n

        # A tool interrupt already rolled back to its own pre-call checkpoint;
        # do not roll the same target back twice.
        if run.get("interrupted_rollback_step") != target_step_id:
            rollback = getattr(self.workspace, "rollback_to_step", None)
            if callable(rollback):
                await self._call(rollback, target_step_id)

        # Restore the in-memory conversation and counters to the checkpoint.
        messages = record.get("messages")
        if messages is not None:
            restored = _json_safe(messages)
            # The checkpoint was taken after the assistant planned this call but
            # before it executed; drop that dangling plan so the next planning
            # turn is balanced.
            while (
                restored
                and isinstance(restored[-1], dict)
                and restored[-1].get("role") == "assistant"
                and restored[-1].get("tool_calls")
            ):
                restored.pop()
            run["messages"] = restored
            run["tool_calls"] = int(record.get("tool_calls") or 0)
            run["step"] = int(record.get("step") or 0)
        run["workspace_commit"] = record["commit"]
        run["workspace_commit_restored"] = True

        order = list(run.get("checkpoint_order") or [])
        stale_ids: set[str] = {target_step_id}
        if target_step_id in order:
            index = order.index(target_step_id)
            # The checkpoint precedes the target tool call, so the target id
            # must be available again to the replanning LLM (and later ids are
            # stale as well).
            stale_ids |= set(order[index:])
            order = order[: index + 1]
            used = run.get("used_step_ids")
            if isinstance(used, set):
                used.difference_update(stale_ids)
        run["checkpoint_order"] = order
        run.pop("interrupted_rollback_step", None)

        # A rollback restores the workspace to the checkpoint, so reissuing one
        # of these step ids must re-apply its side effect.  Without forcing, the
        # idempotency table would return the pre-rewind result (or a cancelled
        # failure) and the side effect would never happen again.
        force_ids = run.get("rewind_force_step_ids")
        if not isinstance(force_ids, set):
            force_ids = set()
            run["rewind_force_step_ids"] = force_ids
        force_ids.update(stale_ids)
        # Succeeded records are never retried by ``force`` (a completed side
        # effect must not repeat), so a rewind must remove them entirely.
        delete_for_step = getattr(
            self.store, "delete_idempotent_for_step", None
        )
        if callable(delete_for_step):
            for stale_step in stale_ids:
                await self._call(delete_for_step, run_id, stale_step)

        # Drop rolled-back completions from the live loop view as well.  A
        # resumed run shares this dict with ``_continue``; pruning only
        # ``used_step_ids`` would still classify a reissued id as replayed.
        checkpoint_seq = int(record.get("seq") or 0)
        completed_view = run.get("completed_results")
        completed_seqs = run.get("completed_seqs")
        if isinstance(completed_view, dict):
            for step_id in list(completed_view):
                seq = (
                    int(completed_seqs.get(step_id, 0))
                    if isinstance(completed_seqs, dict)
                    else 0
                )
                if step_id in stale_ids or (
                    checkpoint_seq > 0 and seq >= checkpoint_seq
                ):
                    completed_view.pop(step_id, None)
                    if isinstance(completed_seqs, dict):
                        completed_seqs.pop(step_id, None)

        # Event-sourced rewind: a restart must apply this event instead of
        # inferring the checkpoint from stale in-memory state.
        used_step_ids = run.get("used_step_ids")
        rewind_payload = {
            "target_step_id": target_step_id,
            "branch": branch,
            "workspace_commit": record["commit"],
            "checkpoint_seq": int(record.get("seq") or 0),
            "messages": _json_safe(run.get("messages") or []),
            "checkpoint_order": list(order),
            "step": int(run.get("step") or 0),
            "tool_calls": int(run.get("tool_calls") or 0),
            "used_step_ids": sorted(used_step_ids)
            if isinstance(used_step_ids, set)
            else [],
            "stale_step_ids": sorted(stale_ids),
            "n": n,
        }
        await self._append(run_id, "REWIND", rewind_payload)
        run["last_rewind"] = rewind_payload
        return {
            "ok": True,
            "branch": branch,
            "commit": record["commit"],
            "target_step_id": target_step_id,
            "restart_step": int(run.get("step") or 0),
        }

    async def append_instruction(self, run_id: str, instruction: str) -> None:
        """Inject a new instruction as the next user message and event it."""
        run = await self._load_run(run_id)
        text = str(instruction)
        await self._append(
            run_id, "INSTRUCTION_APPENDED", {"instruction": text}
        )
        run["messages"].append({"role": "user", "content": text})

    async def record_interrupt_rejected(
        self, run_id: str, payload: dict[str, Any]
    ) -> bool:
        """Persist INTERRUPT_REJECTED unless RUN_FINISHED already closed the run.

        Returns ``True`` when the event was appended.  A terminal race is not an
        exception: events after ``RUN_FINISHED`` are forbidden, so the caller
        gets a structured ``False`` and must not retry.
        """
        safe = _json_safe(payload)
        try:
            await self._append(run_id, "INTERRUPT_REJECTED", safe)
        except HarnessError as exc:
            if exc.code == "run_terminal":
                return False
            raise
        run = self._runs.get(run_id) or {}
        trace_id = run.get("trace_id")
        if trace_id and self.tracer is not None:
            try:
                async with self._span(
                    trace_id, "interrupt", "barge_in_rejected", input=safe
                ):
                    pass
            except Exception as exc:
                logger.warning(
                    "interrupt rejection span failed for run %s: %s",
                    run_id,
                    exc,
                )
            recorder = getattr(self.tracer, "record_event", None)
            if callable(recorder):
                try:
                    await self._call(
                        recorder, trace_id, "INTERRUPT_REJECTED", safe
                    )
                except Exception as exc:
                    logger.warning(
                        "interrupt rejection trace event failed for run %s: %s",
                        run_id,
                        exc,
                    )
        return True

    async def record_interrupt_applied(
        self, run_id: str, payload: dict[str, Any]
    ) -> None:
        """Persist INTERRUPT_APPLIED and emit the matching trace span/event."""
        run = await self._load_run(run_id)
        safe = _json_safe(payload)
        await self._append(run_id, "INTERRUPT_APPLIED", safe)
        trace_id = run.get("trace_id")
        if trace_id and self.tracer is not None:
            try:
                async with self._span(
                    trace_id, "interrupt", "barge_in", input=safe
                ):
                    pass
            except Exception as exc:
                logger.warning(
                    "interrupt span failed for run %s: %s", run_id, exc
                )
            recorder = getattr(self.tracer, "record_event", None)
            if callable(recorder):
                try:
                    await self._call(recorder, trace_id, "INTERRUPT", safe)
                except Exception as exc:
                    logger.warning(
                        "interrupt trace event failed for run %s: %s",
                        run_id,
                        exc,
                    )
        if safe.get("waiting_approval"):
            await self._park_waiting_approval(run_id)

    async def resolve_interrupt(
        self, run_id: str, outcome: dict[str, Any]
    ) -> None:
        """Hand the applied interrupt outcome back to the paused loop."""
        run = self._runs.get(run_id)
        interrupt = run.get("interrupt") if run else None
        if interrupt is None:
            return
        interrupt["outcome"] = _json_safe(outcome)
        interrupt["event"].set()
        if interrupt.get("task_cancelled") or interrupt.get(
            "awaiting_consumption"
        ):
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 10
            while not interrupt["consumed"].is_set():
                current = self._runs.get(run_id)
                if (
                    current is None
                    or current.get("finished")
                    or run_id not in self._active_loops
                    or loop.time() >= deadline
                ):
                    # The loop ended or was torn down without consuming; never
                    # block the controller for the full bound.
                    break
                try:
                    await asyncio.wait_for(
                        interrupt["consumed"].wait(), timeout=0.05
                    )
                except asyncio.TimeoutError:
                    continue

    async def _park_waiting_approval(self, run_id: str) -> None:
        async with self._lock_for(run_id):
            run = self._runs.get(run_id)
            if run is None or run.get("finished"):
                return
            status = run["status"]
            # Prefer the legal table where possible: EXECUTING_TOOL and
            # PLANNING both reach WAITING_APPROVAL through INTERRUPTED/PLANNING.
            if status == RunState.EXECUTING_TOOL:
                await self._transition_locked(run_id, RunState.INTERRUPTED)
                status = RunState.INTERRUPTED
            if status in (RunState.PLANNING, RunState.INTERRUPTED):
                await self._transition_locked(run_id, RunState.WAITING_APPROVAL)
            else:
                # OBSERVING/WAITING_APPROVAL have no direct legal edge; mirror
                # the budget suspension pattern: the event is the reason.
                run["status"] = RunState.WAITING_APPROVAL
                self._statuses[run_id] = RunState.WAITING_APPROVAL
                await self._save_snapshot(run_id)
            run["interrupt_waiting_approval"] = True

    async def park_interrupt_for_approval(self, run_id: str) -> None:
        """Public error-path helper: never leave an interrupt active."""
        await self._park_waiting_approval(run_id)

    def abandon_interrupt(self, run_id: str) -> None:
        """Last-resort cleanup when outcome delivery itself failed."""
        run = self._runs.get(run_id)
        if run is None:
            return
        interrupt = run.get("interrupt")
        run["interrupt"] = None
        if interrupt is not None:
            interrupt["outcome"] = {"action": "waiting_approval"}
            interrupt["event"].set()
            interrupt["consumed"].set()

    def clear_interrupted_rollback(self, run_id: str) -> None:
        """Consume the one-shot tool rollback marker for this interrupt."""
        run = self._runs.get(run_id)
        if run is not None:
            run.pop("interrupted_rollback_step", None)

    async def _interrupt_pending(self, run_id: str) -> bool:
        run = self._runs.get(run_id)
        interrupt = run.get("interrupt") if run else None
        if interrupt is None:
            return False
        if interrupt.get("outcome") is None:
            try:
                await asyncio.wait_for(interrupt["event"].wait(), timeout=60)
            except asyncio.TimeoutError as exc:
                raise HarnessError(
                    "interrupt_timeout",
                    f"interrupt for run {run_id} was never applied",
                ) from exc
        return True

    async def _consume_pending_interrupt(
        self, run_id: str, run: dict[str, Any], step_index: int
    ) -> tuple[bool, int | None] | None:
        if not await self._interrupt_pending(run_id):
            return None
        return await self._resume_after_interrupt(run_id, run, step_index)

    async def _resume_after_interrupt(
        self, run_id: str, run: dict[str, Any], step_index: int
    ) -> tuple[bool, int | None]:
        """Consume the applied outcome and restore a PLANNING entry point."""
        interrupt = run.get("interrupt")
        if interrupt is None:
            return False, None
        while interrupt.get("outcome") is None:
            try:
                await asyncio.wait_for(interrupt["event"].wait(), timeout=60)
            except asyncio.TimeoutError as exc:
                raise HarnessError(
                    "interrupt_timeout",
                    f"interrupt for run {run_id} was never applied",
                ) from exc
        outcome = interrupt.get("outcome") or {}
        if outcome.get("action") == "waiting_approval":
            if run.get("interrupt") is interrupt:
                run["interrupt"] = None
            interrupt["consumed"].set()
            return True, None

        try:
            status = run["status"]
            if status == RunState.EXECUTING_TOOL:
                # An interrupted tool goes through INTERRUPTED (spec §8.1
                # legal edge), never OBSERVING: it produced no observation.
                await self._transition(run_id, RunState.INTERRUPTED)
                await self._transition(run_id, RunState.PLANNING)
            elif status in (RunState.OBSERVING, RunState.INTERRUPTED):
                await self._transition(run_id, RunState.PLANNING)
            # PLANNING and WAITING_APPROVAL already have a legal planning entry.
        finally:
            if run.get("interrupt") is interrupt:
                run["interrupt"] = None
            interrupt["consumed"].set()
        restart = outcome.get("restart_step")
        return False, int(restart) if restart is not None else None

    async def _call_tracked(
        self,
        run_id: str,
        kind: str,
        step_id: str,
        factory,
        *,
        tool: str | None = None,
    ):
        """Run one boundary call in a tracked child task.

        Registration happens synchronously after ``create_task`` so an
        interrupt scheduled on the event loop can always find the in-flight
        await.  A cancellation requested by the controller returns the
        ``_CALL_INTERRUPTED`` sentinel instead of leaking CancelledError into
        the state machine.
        """
        run = self._runs.get(run_id)
        if run is not None and run.get("interrupt") is not None:
            return _CALL_INTERRUPTED
        task = asyncio.create_task(factory())
        info = {
            "task": task,
            "kind": kind,
            "step_id": step_id,
            "tool": tool,
            "step": int(run.get("step") or 0) if run else 0,
        }
        self._current_tasks[run_id] = info
        try:
            result = await task
        except asyncio.CancelledError:
            if info.get("interrupt_cancelled"):
                return _CALL_INTERRUPTED
            # External cancellation (process shutdown, caller task.cancel()):
            # the child is being torn down too, but the sandbox process group
            # must be killed so no orphaned command keeps running.
            if run is not None:
                await self._release_sandbox(run_id, run)
            raise
        finally:
            if self._current_tasks.get(run_id) is info:
                self._current_tasks.pop(run_id, None)
        if info.get("interrupt_cancelled"):
            if kind == "tool" and info.get("step_id"):
                run = self._runs.get(run_id)
                if run is not None:
                    await self._settle_interrupted_tool(
                        run_id, run, info, late_result=result
                    )
            return _CALL_INTERRUPTED
        return result

    @staticmethod
    def _claim_interrupted(info: dict[str, Any]) -> bool:
        if info.get("interrupted_settled"):
            return False
        # Set the claim synchronously so the controller and the loop cannot
        # both settle the same interrupted tool call.
        info["interrupted_settled"] = True
        return True

    async def _settle_interrupted_tool(
        self,
        run_id: str,
        run: dict[str, Any],
        info: dict[str, Any],
        *,
        late_result: Any = None,
    ) -> None:
        """Settle every unanswered tool call in the interrupted assistant turn.

        The assistant already emitted a ``tool_calls`` block.  A barge-in must
        leave exactly one matching ``role=tool`` message per call or the next
        LLM request is invalid.  Each result is marked
        ``stale``/``discarded`` and never counted as a completed tool call or
        replayed into ``completed_results``.  The executing call may still
        return late data; it is preserved only as ``late_result`` metadata.
        """
        if not self._claim_interrupted(info):
            return
        current_id = info.get("step_id")
        messages = run.setdefault("messages", [])
        settled = {
            message.get("tool_call_id")
            for message in messages
            if isinstance(message, dict) and message.get("role") == "tool"
        }
        targets: list[tuple[str, str | None]] = []
        for call in self._current_assistant_tool_calls(messages):
            if not isinstance(call, dict):
                continue
            step_id = call.get("id")
            if not isinstance(step_id, str) or not step_id:
                continue
            if step_id in settled:
                continue
            function = call.get("function") or {}
            name = function.get("name") if isinstance(function, dict) else None
            targets.append((step_id, name))
        if (
            info.get("kind") == "tool"
            and current_id
            and all(step_id != current_id for step_id, _ in targets)
        ):
            targets.append((current_id, info.get("tool")))

        count = 0
        info["stale_count"] = len(targets)
        for step_id, name in targets:
            payload: dict[str, Any] = {
                "step_id": step_id,
                "name": name,
                "ok": False,
                "result": None,
                "error": None,
                "error_code": "interrupted",
                "attempts": 0,
                "idempotent_reused": False,
                "forced": False,
                "stale": True,
                "discarded": True,
            }
            if step_id == current_id and late_result is not None:
                payload["late_result"] = _get(late_result, "data")
            await self._append(run_id, "TOOL_RESULT", payload)
            run.setdefault("unresolved_tool_ids", set()).discard(step_id)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": step_id,
                    "content": self._tool_content_from_payload(payload),
                }
            )
            count += 1
        info["stale_count"] = count
        run["stale_results"] = int(run.get("stale_results") or 0) + count

    async def _find_checkpoint(
        self, run_id: str, step_id: str
    ) -> dict[str, Any] | None:
        run = self._runs.get(run_id) or {}
        validator = getattr(self.workspace, "has_checkpoint", None)
        if callable(validator):
            try:
                exists = await self._call(validator, step_id)
            except Exception as exc:
                logger.warning(
                    "checkpoint validation failed for %s/%s: %s",
                    run_id,
                    step_id,
                    exc,
                )
                exists = False
            if not exists:
                return None
        record = (run.get("checkpoints") or {}).get(step_id)
        if record is not None and record.get("commit"):
            return record
        events = await self._call(self.store.load_events, run_id)
        for event in reversed(events):
            payload = event.get("payload") or {}
            if (
                event["type"] == "CHECKPOINT_CREATED"
                and payload.get("step_id") == step_id
                and payload.get("workspace_commit")
            ):
                order = list(run.get("checkpoint_order") or [])
                if step_id not in order:
                    order.append(step_id)
                run["checkpoint_order"] = order
                return {
                    "commit": payload["workspace_commit"],
                    "step": int(
                        payload.get("step")
                        if payload.get("step") is not None
                        else len(order) - 1
                    ),
                    "tool_calls": int(payload.get("tool_calls") or 0),
                    "seq": int(event["seq"]),
                    "messages": payload.get("messages"),
                }
        return None

    @staticmethod
    def _previous_checkpoint_step(
        run: dict[str, Any], current_step_id: str | None
    ) -> str | None:
        order = list(run.get("checkpoint_order") or [])
        if current_step_id and current_step_id in order:
            index = order.index(current_step_id)
            return order[index - 1] if index > 0 else None
        return order[-1] if order else None

    async def start(
        self,
        task: dict,
        config: RuntimeConfig | None = None,
        *,
        run_id: str | None = None,
        trace_id: str | None = None,
    ) -> RunResult:
        """Execute one task through the five-step loop and persist every step.

        ``trace_id`` is an optional seam for callers that own a
        ``TraceRecorder``: pass the id returned by ``start_trace`` so the
        runtime's spans land in that trace.  When omitted a fresh id is
        generated, so existing callers are unchanged.
        """
        cfg = config or RuntimeConfig()
        self._configure_budget(cfg)
        if run_id is None:
            run_id = str(uuid.uuid4())
        elif await self._run_exists(run_id):
            raise HarnessError("run_exists", f"run already exists: {run_id}")

        trace_id = trace_id or uuid.uuid4().hex
        started = _utc_now()
        task_payload = task if isinstance(task, dict) else {"goal": str(task)}
        goal = task_payload.get("goal", "")
        budget_started_at = self._start_run_budget(run_id)
        run: dict[str, Any] = {
            "status": RunState.INIT,
            "messages": [{"role": "user", "content": goal}],
            "tool_calls": 0,
            "total_tokens": 0,
            "config": cfg.model_dump(mode="json"),
            "task": task_payload,
            "step": 0,
            "current_step_id": None,
            "workspace_id": self._resolve_workspace_id(task_payload, cfg, run_id),
            "workspace_commit": None,
            "used_step_ids": set(),
            "last_seq": 0,
            "finished": False,
            "llm_reserved": False,
            "budget_started_at": budget_started_at,
            "last_budget_error_code": None,
            "tool_progress_since_budget": False,
            "trace_id": trace_id,
            # Barge-in bookkeeping (Task 8).  Checkpoint records are kept in
            # memory for the live run; their existence is also persisted as
            # CHECKPOINT_CREATED events for replay validation.
            "interrupt": None,
            "checkpoints": {},
            "checkpoint_order": [],
            "rewind_count": 0,
            "stale_results": 0,
            # A TOOL_REQUEST is ambiguous until its TOOL_RESULT settles.  The
            # id is persisted with the EXECUTING_TOOL snapshot so a crash with
            # an empty event tail still parks instead of replanning.
            "unresolved_tool_ids": set(),
            "retry_consumed_step_ids": set(),
            "approval_skipped_step_ids": set(),
            "approval_retry_step_ids": set(),
            # Live loop view of settled results.  ``rewind`` prunes this same
            # dict so a resumed-then-rewound run never treats the rolled-back
            # step as replayed.
            "completed_results": {},
            "completed_seqs": {},
            # The most recent LLM_CALL span id, used as the parent of the
            # TOOL_EXEC spans that answer its tool calls (spec §9.1 causal
            # tree).  ``None`` until the first LLM span handle is recorded.
            "last_llm_span_id": None,
        }
        self._runs[run_id] = run
        self._statuses[run_id] = RunState.INIT
        control = _RunControl()
        self._controls[run_id] = control

        try:
            await self._append(
                run_id,
                "RUN_CREATED",
                {
                    "task": task_payload,
                    "config": run["config"],
                    "status": RunState.INIT.value,
                    # Recovery metadata: a resumed terminal run returns the
                    # same trace identity and start time without needing a
                    # second result table.
                    "trace_id": trace_id,
                    "started_at": started.isoformat(),
                    "budget_started_at": budget_started_at,
                },
            )
            await self._transition(run_id, RunState.PLANNING)
            self._active_loops.add(run_id)
            return await self._continue(run_id, trace_id, started)
        except _RunPaused:
            await self._release_pending_llm(run_id)
            return self._result(
                run_id, trace_id, RunState.INTERRUPTED, started
            )
        except _RunCancelled:
            await self._release_pending_llm(run_id)
            return self._result(
                run_id,
                trace_id,
                RunState.FAILED,
                started,
                error_code="cancelled",
            )
        except Exception as exc:  # keep the run result machine-readable
            return await self._fail(run_id, trace_id, started, exc)
        finally:
            await self._release_pending_llm(run_id)
            self._active_loops.discard(run_id)
            self._current_tasks.pop(run_id, None)
            if self._controls.get(run_id) is control:
                del self._controls[run_id]

    async def resume(
        self,
        run_id: str,
        human_input: str | None = None,
        *,
        approval: str | None = None,
    ) -> RunResult:
        """Rebuild ``run_id`` from its snapshot/event stream and continue it.

        The latest snapshot is restored and only events after its ``seq`` are
        replayed.  A missing or non-contiguous event sequence is corruption:
        the runtime refuses to guess which side effects already happened.
        Settled tool results are never executed again.  Terminal runs return
        their persisted result without calling the LLM or any tool.

        A tool request without a result crashed inside the tool: the side
        effect is ambiguous, so the first resume parks in WAITING_APPROVAL
        with a synthetic ``interrupted_unknown`` result instead of reissuing
        it.  ``approval="skip"`` continues planning without executing the
        original call; ``approval="retry"`` allows exactly one execution and
        records that consumption durably.

        Resuming a paused run restores ``PAUSE.previous_state`` and appends
        ``RESUME``.  In that event, ``previous_state`` has the same value as
        ``state``: it names the state the run was resumed into.  The earlier
        ``PAUSE`` event remains the authoritative record of where the pause
        happened, so re-reading the stream never mistakes ``RESUME`` for a new
        pause origin.
        """
        if approval not in (None, "retry", "skip"):
            raise HarnessError(
                "invalid_approval",
                f"unknown approval action {approval!r}",
                detail={"approval": approval},
            )
        replay = await self._replay_state(run_id)
        run = replay["run"]
        self._runs[run_id] = run
        self._statuses[run_id] = run["status"]

        if run["status"] in _TERMINAL_STATES:
            return self._replay_result(run, replay)

        cfg = RuntimeConfig.model_validate(run["config"])
        self._configure_budget(cfg)
        self._restore_budget(run_id, replay, run)

        control = _RunControl()
        self._controls[run_id] = control
        trace_id = replay["trace_id"]
        started = replay["started_at"]
        try:
            # Settle requests that crashed mid-tool as interrupted results
            # before any new planning happens.  They are recorded once, never
            # executed.
            for interrupted in replay["interrupted_results"]:
                await self._append(run_id, "TOOL_RESULT", interrupted)

            unresolved = run.get("unresolved_tool_ids")
            if isinstance(unresolved, set) and unresolved:
                if approval == "skip":
                    run.setdefault("approval_skipped_step_ids", set()).update(
                        unresolved
                    )
                    await self._enter_planning_from_approval(run_id, run)
                elif approval == "retry":
                    consumed = run.setdefault(
                        "retry_consumed_step_ids", set()
                    )
                    pending = unresolved - consumed
                    if not pending:
                        # One retry was already consumed and crashed again.
                        # Never hand out a second automatic execution.
                        await self._park_for_approval(run_id, run)
                        return self._result(
                            run_id,
                            trace_id,
                            RunState.WAITING_APPROVAL,
                            started,
                            error_code="approval_required",
                        )
                    retry_ids = run.setdefault(
                        "approval_retry_step_ids", set()
                    )
                    for step_id in sorted(pending):
                        await self._append(
                            run_id,
                            "TOOL_RETRY_CONSUMED",
                            {
                                "step_id": step_id,
                                "approval": "retry",
                                "reason": "approval_retry",
                            },
                        )
                        consumed.add(step_id)
                        retry_ids.add(step_id)
                    await self._enter_planning_from_approval(run_id, run)
                else:
                    # EXECUTING_TOOL has no WAITING_APPROVAL edge, so record
                    # the parking in the snapshot only (same pattern as a
                    # budget suspension).  No LLM or tool call is made.
                    await self._park_for_approval(run_id, run)
                    return self._result(
                        run_id,
                        trace_id,
                        RunState.WAITING_APPROVAL,
                        started,
                        error_code="approval_required",
                    )

            if run["status"] == RunState.INTERRUPTED:
                # Restore exactly the state recorded on the latest PAUSE and
                # then make the resume itself explicit in the event stream.
                previous = replay["previous_state"] or RunState.PLANNING
                if previous == RunState.INIT:
                    # INIT has no legal INTERRUPTED edge; planning is the only
                    # meaningful continuation for a run paused before planning.
                    previous = RunState.PLANNING
                await self._transition(run_id, previous)
                await self._append(
                    run_id,
                    "RESUME",
                    {
                        "state": previous.value,
                        "previous_state": previous.value,
                        "reason": "paused",
                    },
                )
            self._raise_if_stopped(run_id)
            self._active_loops.add(run_id)
            return await self._continue(
                run_id,
                trace_id,
                started,
                start_step=replay["next_step"],
                human_input=human_input,
                completed_results=replay["completed_results"],
            )
        except _RunPaused:
            await self._release_pending_llm(run_id)
            return self._result(
                run_id, trace_id, RunState.INTERRUPTED, started
            )
        except _RunCancelled:
            await self._release_pending_llm(run_id)
            return self._result(
                run_id,
                trace_id,
                RunState.FAILED,
                started,
                error_code="cancelled",
            )
        except Exception as exc:  # keep the run result machine-readable
            return await self._fail(run_id, trace_id, started, exc)
        finally:
            await self._release_pending_llm(run_id)
            self._active_loops.discard(run_id)
            self._current_tasks.pop(run_id, None)
            if self._controls.get(run_id) is control:
                del self._controls[run_id]

    async def _continue(
        self,
        run_id: str,
        trace_id: str,
        started: datetime,
        *,
        start_step: int = 0,
        human_input: str | None = None,
        completed_results: dict[str, dict] | None = None,
    ) -> RunResult:
        """Run the five-step loop from the current in-memory state.

        ``start`` starts at step zero; ``resume`` starts after the last fully
        planned step and passes the already-settled tool results so a repeated
        step id is recorded as replayed instead of executed again.
        """
        run = self._runs[run_id]
        cfg = RuntimeConfig.model_validate(run["config"])
        completed = run.get("completed_results")
        if not isinstance(completed, dict):
            completed = dict(completed_results or {})
            run["completed_results"] = completed
        else:
            for step_id, payload in (completed_results or {}).items():
                completed.setdefault(step_id, payload)
        run.setdefault("completed_seqs", {})

        if human_input is not None:
            run["messages"].append(
                {"role": "user", "content": str(human_input)}
            )

        self._raise_if_stopped(run_id)
        await self._ensure_planning(run_id)
        tool_specs = await self._load_tool_specs()
        step_index = int(start_step)
        while step_index < cfg.max_steps:
            run["step"] = step_index
            messages = run["messages"]
            if await self._interrupt_pending(run_id):
                resolution = await self._consume_pending_interrupt(
                    run_id, run, step_index
                )
                if resolution is not None:
                    suspend, restart = resolution
                    if suspend:
                        return self._result(
                            run_id, trace_id, run["status"], started
                        )
                    step_index = (
                        restart if restart is not None else step_index
                    )
                    continue
            # Snapshot the pre-compaction context so the LLM span can record
            # what the model actually saw, not just the post-compaction view.
            pre_compaction_messages = _json_safe(messages)
            pre_compaction_tokens = _estimate_tokens(messages)
            compacted_tokens = await self._compact_context(
                run_id, trace_id, messages
            )
            if compacted_tokens is None:
                # No compactor: the context the LLM sees is the snapshot.
                context_tokens_before = pre_compaction_tokens
                context_tokens_after = _estimate_tokens(messages)
            else:
                context_tokens_before, context_tokens_after = compacted_tokens
            await self._check_llm(run_id, messages)
            self._raise_if_stopped(run_id)
            resolution = await self._consume_pending_interrupt(
                run_id, run, step_index
            )
            if resolution is not None:
                suspend, restart = resolution
                if suspend:
                    return self._result(
                        run_id, trace_id, run["status"], started
                    )
                step_index = restart if restart is not None else step_index
                continue

            llm_step_id = f"{run_id}:plan-{step_index}"
            run["current_step_id"] = llm_step_id
            await self._append(
                run_id,
                "LLM_REQUEST",
                {"step_id": llm_step_id, "message_count": len(messages)},
            )
            async with self._span(
                trace_id,
                "llm",
                llm_step_id,
                input={
                    "run_id": run_id,
                    "step_id": llm_step_id,
                    "message_count": len(messages),
                    # Pre-compaction view: the exact context the runtime
                    # built for this call before any compaction rewrite.
                    "messages": pre_compaction_messages,
                },
            ) as llm_span:
                response = await self._call_tracked(
                    run_id,
                    "llm",
                    llm_step_id,
                    lambda: self._call(
                        self.llm.complete,
                        messages,
                        tool_specs,
                        run_id=run_id,
                        step_id=llm_step_id,
                    ),
                )
                if response is _CALL_INTERRUPTED:
                    if llm_span is not None:
                        self._annotate_llm_interrupted(llm_span)
                elif llm_span is not None:
                    self._annotate_llm_span(llm_span, response)
                if llm_span is not None:
                    # Link the tool executions that answer this response back
                    # to this span, and record the context window size.  The
                    # trace seam is optional, so a handle without a concrete
                    # span_id simply leaves tool children unparented.
                    span_id = getattr(llm_span, "span_id", None)
                    if span_id is not None:
                        run["last_llm_span_id"] = span_id
                    try:
                        llm_span.context_tokens_before = context_tokens_before
                        llm_span.context_tokens_after = context_tokens_after
                    except Exception as exc:
                        logger.warning(
                            "trace annotation: llm context size failed: %s", exc
                        )
            if response is _CALL_INTERRUPTED:
                suspend, restart = await self._resume_after_interrupt(
                    run_id, run, step_index
                )
                if suspend:
                    return self._result(
                        run_id, trace_id, run["status"], started
                    )
                step_index = restart if restart is not None else step_index
                continue
            # The first await boundary after the LLM: a pause/cancel must not
            # record the response or plan any tool work.
            self._raise_if_stopped(run_id)
            await self._record_llm_response(run_id, run, llm_step_id, response)
            resolution = await self._consume_pending_interrupt(
                run_id, run, step_index
            )
            if resolution is not None:
                suspend, restart = resolution
                if suspend:
                    return self._result(
                        run_id, trace_id, run["status"], started
                    )
                step_index = restart if restart is not None else step_index
                continue

            if not response.tool_calls:
                self._raise_if_stopped(run_id)
                output = response.content
                await self._transition(run_id, RunState.COMPLETED)
                await self._finish(
                    run_id,
                    RunState.COMPLETED,
                    final_output=output,
                )
                return self._result(
                    run_id,
                    trace_id,
                    RunState.COMPLETED,
                    started,
                    final_output=output,
                )

            calls = self._normalise_tool_calls(
                run_id, run, response.tool_calls, completed
            )
            if any(call.get("blocked") for call in calls):
                # A reissued crash-interrupted id is never executed without an
                # explicit retry/skip approval.  Park before recording the
                # assistant turn so the history has no dangling tool call.
                await self._park_for_approval(run_id, run)
                return self._result(
                    run_id,
                    trace_id,
                    RunState.WAITING_APPROVAL,
                    started,
                    error_code="approval_required",
                )
            run["messages"].append(
                {
                    "role": "assistant",
                    "content": response.content,
                    "tool_calls": [
                        {
                            "id": call["id"],
                            "type": "function",
                            "function": {
                                "name": call["name"],
                                "arguments": _canonical_json(call["arguments"]),
                            },
                        }
                        for call in calls
                    ],
                }
            )

            interrupted = False
            for index, call in enumerate(calls):
                if call.get("skipped"):
                    # The synthetic interrupted_unknown result is the answer
                    # for this call; skip never executes the side effect.
                    # The LLM may reissue the same id, so add one reply here to
                    # keep the assistant/tool history balanced.
                    run["messages"].append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": self._tool_content_from_payload(
                                {
                                    "result": None,
                                    "error": None,
                                    "error_code": "interrupted_unknown",
                                }
                            ),
                        }
                    )
                    continue
                self._raise_if_stopped(run_id)
                resolution = await self._consume_pending_interrupt(
                    run_id, run, step_index
                )
                if resolution is not None:
                    suspend, restart = resolution
                    if suspend:
                        return self._result(
                            run_id, trace_id, run["status"], started
                        )
                    step_index = (
                        restart if restart is not None else step_index
                    )
                    interrupted = True
                    break
                if index > 0:
                    # OBSERVING -> PLANNING -> EXECUTING_TOOL is the legal
                    # path for a second call in the same LLM response.
                    await self._transition(run_id, RunState.PLANNING)

                if call.get("replayed"):
                    await self._transition(run_id, RunState.EXECUTING_TOOL)
                    # The step id already has a settled TOOL_RESULT.  Do not
                    # re-run the side effect or emit a second TOOL_REQUEST;
                    # record the replay explicitly instead.
                    prior = completed.get(call["id"]) or {}
                    run["messages"].append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": self._tool_content_from_payload(prior),
                        }
                    )
                    await self._append(
                        run_id,
                        "TOOL_RESULT",
                        {
                            "step_id": call["id"],
                            "name": call["name"],
                            "ok": bool(prior.get("ok", True)),
                            "result": prior.get("result"),
                            "error": prior.get("error"),
                            "error_code": prior.get("error_code"),
                            "attempts": int(prior.get("attempts", 1) or 1),
                            "idempotent_reused": bool(
                                prior.get("idempotent_reused", False)
                            ),
                            "forced": bool(prior.get("forced", False)),
                            "replayed": True,
                            "stale": False,
                        },
                    )
                    await self._transition(run_id, RunState.OBSERVING)
                    run.setdefault("unresolved_tool_ids", set()).discard(
                        call["id"]
                    )
                    continue

                await self._check_tool(run_id, call)
                self._raise_if_stopped(run_id)
                resolution = await self._consume_pending_interrupt(
                    run_id, run, step_index
                )
                if resolution is not None:
                    suspend, restart = resolution
                    if suspend:
                        return self._result(
                            run_id, trace_id, run["status"], started
                        )
                    step_index = (
                        restart if restart is not None else step_index
                    )
                    interrupted = True
                    break
                await self._checkpoint_if_needed(run_id, run, call, tool_specs)
                self._raise_if_stopped(run_id)
                resolution = await self._consume_pending_interrupt(
                    run_id, run, step_index
                )
                if resolution is not None:
                    suspend, restart = resolution
                    if suspend:
                        return self._result(
                            run_id, trace_id, run["status"], started
                        )
                    step_index = (
                        restart if restart is not None else step_index
                    )
                    interrupted = True
                    break
                request_seq = await self._append_unless_interrupted(
                    run_id,
                    "TOOL_REQUEST",
                    {
                        "step_id": call["id"],
                        "name": call["name"],
                        "arguments": call["arguments"],
                    },
                )
                if request_seq is None:
                    resolution = await self._consume_pending_interrupt(
                        run_id, run, step_index
                    )
                    if resolution is not None:
                        suspend, restart = resolution
                        if suspend:
                            return self._result(
                                run_id, trace_id, run["status"], started
                            )
                        step_index = (
                            restart if restart is not None else step_index
                        )
                    interrupted = True
                    break
                # The request is now durable but its result is not.  Track it
                # before the EXECUTING_TOOL snapshot: a crash that restores
                # that snapshot with an empty tail must still know the tool is
                # ambiguous (D5).
                run.setdefault("unresolved_tool_ids", set()).add(call["id"])
                self._raise_if_stopped(run_id)
                resolution = await self._consume_pending_interrupt(
                    run_id, run, step_index
                )
                if resolution is not None:
                    suspend, restart = resolution
                    if suspend:
                        return self._result(
                            run_id, trace_id, run["status"], started
                        )
                    step_index = (
                        restart if restart is not None else step_index
                    )
                    interrupted = True
                    break
                # Persist TOOL_REQUEST before the EXECUTING_TOOL snapshot so a
                # pause/crash in between never leaves a dangling assistant call.
                run["current_step_id"] = call["id"]
                await self._transition(run_id, RunState.EXECUTING_TOOL)
                async with self._span(
                    trace_id,
                    "tool",
                    call["name"],
                    parent_span_id=run.get("last_llm_span_id"),
                    input={
                        "run_id": run_id,
                        "step_id": call["id"],
                        "tool": call["name"],
                        "arguments": call["arguments"],
                    },
                ) as tool_span:
                    commit_before = (
                        await self._workspace_head()
                        if tool_span is not None
                        else None
                    )
                    try:
                        result = await self._call_tracked(
                            run_id,
                            "tool",
                            call["id"],
                            lambda: self._execute_tool(
                                run_id, trace_id, call, tool_specs
                            ),
                            tool=call["name"],
                        )
                    except Exception as exc:
                        if tool_span is not None:
                            commit_after = await self._workspace_head()
                            self._annotate_tool_outcome(
                                tool_span,
                                call,
                                status="error",
                                output={
                                    "ok": False,
                                    "error_code": "tool_execution_failed",
                                    "error": str(exc),
                                },
                                commit_before=commit_before,
                                commit_after=commit_after,
                            )
                        raise
                    if result is _CALL_INTERRUPTED:
                        if tool_span is not None:
                            commit_after = await self._workspace_head()
                            self._annotate_tool_outcome(
                                tool_span,
                                call,
                                status="cancelled",
                                output={
                                    "interrupted": True,
                                    "error_code": "interrupted",
                                },
                                commit_before=commit_before,
                                commit_after=commit_after,
                            )
                    elif tool_span is not None:
                        # The recorder owns the trace-global ordinal; runtime
                        # metadata here is only identity/output/commits.
                        commit_after = await self._workspace_head()
                        self._annotate_tool_span(
                            tool_span,
                            call,
                            result,
                            commit_before=commit_before,
                            commit_after=commit_after,
                        )
                if result is _CALL_INTERRUPTED:
                    suspend, restart = await self._resume_after_interrupt(
                        run_id, run, step_index
                    )
                    if suspend:
                        return self._result(
                            run_id, trace_id, run["status"], started
                        )
                    step_index = (
                        restart
                        if restart is not None
                        else step_index + 1
                    )
                    interrupted = True
                    break
                resolution = await self._consume_pending_interrupt(
                    run_id, run, step_index
                )
                if resolution is not None:
                    suspend, restart = resolution
                    if suspend:
                        return self._result(
                            run_id, trace_id, run["status"], started
                        )
                    step_index = (
                        restart if restart is not None else step_index + 1
                    )
                    interrupted = True
                    break
                # A tool may finish after a concurrent pause/cancel.  The
                # result is then discarded: no TOOL_RESULT, no OBSERVING
                # transition, and no second tool call.
                self._raise_if_stopped(run_id)
                result_payload = {
                    "step_id": call["id"],
                    "name": call["name"],
                    "ok": bool(_get(result, "ok", False)),
                    "result": _get(result, "data"),
                    "error": _get(result, "error"),
                    "error_code": _get(result, "error_code"),
                    "attempts": int(_get(result, "attempts", 1) or 1),
                    "idempotent_reused": bool(
                        _get(result, "idempotent_reused", False)
                    ),
                    "forced": bool(_get(result, "forced", False)),
                }
                result_seq = await self._append_unless_interrupted(
                    run_id, "TOOL_RESULT", result_payload
                )
                if result_seq is None:
                    resolution = await self._consume_pending_interrupt(
                        run_id, run, step_index
                    )
                    if resolution is not None:
                        suspend, restart = resolution
                        if suspend:
                            return self._result(
                                run_id, trace_id, run["status"], started
                            )
                        step_index = (
                            restart
                            if restart is not None
                            else step_index + 1
                        )
                    interrupted = True
                    break
                run["tool_calls"] += 1
                run["messages"].append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": self._tool_content(result),
                    }
                )
                run["tool_progress_since_budget"] = True
                run.setdefault("unresolved_tool_ids", set()).discard(
                    call["id"]
                )
                await self._transition(run_id, RunState.OBSERVING)

            if interrupted:
                continue
            if calls:
                await self._transition(run_id, RunState.PLANNING)
            step_index += 1

        await self._transition(run_id, RunState.FAILED)
        await self._finish(
            run_id,
            RunState.FAILED,
            error_code="max_steps",
        )
        return self._result(
            run_id,
            trace_id,
            RunState.FAILED,
            started,
            error_code="max_steps",
        )

    async def _ensure_planning(self, run_id: str) -> None:
        """Move a restored run to PLANNING using only legal transitions."""
        status = self._runs[run_id]["status"]
        if status == RunState.PLANNING:
            return
        if status in (RunState.INIT, RunState.OBSERVING, RunState.WAITING_APPROVAL):
            await self._transition(run_id, RunState.PLANNING)
            return
        if status == RunState.EXECUTING_TOOL:
            # A crash can leave the tool result already settled while the
            # transition was not written yet.
            await self._transition(run_id, RunState.OBSERVING)
            await self._transition(run_id, RunState.PLANNING)
            return
        if status == RunState.INTERRUPTED:
            await self._transition(run_id, RunState.PLANNING)
            return
        raise HarnessError(
            "resume_from_invalid_state",
            f"cannot resume from {status.value}",
            detail={"status": status.value},
        )

    # -- events and snapshots ---------------------------------------------

    def _lock_for(self, run_id: str) -> asyncio.Lock:
        lock = self._locks.get(run_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[run_id] = lock
        return lock

    def interrupt_lock(self, run_id: str) -> asyncio.Lock:
        """Per-run lock shared by every ``DuplexInterruptController``.

        Barge-in application spans several awaits (requested event, cancel,
        rollback, applied event, resolve).  The lock must live on the runtime,
        not on one controller instance, so a second controller cannot overwrite
        ``run["interrupt"]`` mid-application.
        """
        lock = self._interrupt_locks.get(run_id)
        if lock is None:
            lock = asyncio.Lock()
            self._interrupt_locks[run_id] = lock
        return lock

    def _raise_if_stopped(self, run_id: str) -> None:
        """Cooperative stop check at every loop await boundary."""
        control = self._controls.get(run_id)
        if control is None:
            return
        if control.cancel:
            raise _RunCancelled()
        if control.pause:
            raise _RunPaused()

    async def _append(self, run_id: str, event_type: str, payload: dict) -> int:
        async with self._lock_for(run_id):
            return await self._append_locked(run_id, event_type, payload)

    async def _append_locked(
        self, run_id: str, event_type: str, payload: dict
    ) -> int:
        run = self._runs.get(run_id)
        if run is not None and run.get("finished"):
            # Immutability rule: once RUN_FINISHED is written the stream is
            # closed.  A late loop write is a bug, not a new fact.
            raise HarnessError(
                "run_terminal", f"run {run_id} is already finished"
            )
        seq = await self._call(
            self.store.append_event,
            run_id,
            event_type,
            _json_safe(payload),
        )
        if run is not None:
            run["last_seq"] = int(seq)
        return int(seq)

    async def _append_unless_interrupted(
        self, run_id: str, event_type: str, payload: dict
    ) -> int | None:
        """Append a tool-side event only while no interrupt owns the run.

        The check and append happen under the run lock, so an
        ``INTERRUPT_APPLIED`` cannot be overtaken by a late CHECKPOINT_CREATED
        or TOOL_REQUEST from the loop.  Returns the event seq, or ``None`` when
        an interrupt suppressed the write.
        """
        async with self._lock_for(run_id):
            run = self._runs.get(run_id)
            if run is not None and run.get("interrupt") is not None:
                return None
            return await self._append_locked(run_id, event_type, payload)

    async def _transition(self, run_id: str, target: RunState) -> None:
        async with self._lock_for(run_id):
            await self._transition_locked(run_id, target)

    async def _transition_locked(self, run_id: str, target: RunState) -> None:
        run = self._runs[run_id]
        previous = run["status"]
        if previous == target:
            return
        if run.get("finished"):
            raise HarnessError(
                "run_terminal", f"run {run_id} is already finished"
            )
        # A pause/cancel flips the control flags before taking this lock, so a
        # transition already queued behind PAUSE must not move the run out of
        # INTERRUPTED.  FAILED stays allowed because that is the cancel path;
        # resume uses a fresh control whose pause flag is clear.
        control = self._controls.get(run_id)
        if control is not None and target is not RunState.FAILED:
            if control.cancel:
                raise _RunCancelled()
            if control.pause:
                raise _RunPaused()
        allowed = _LEGAL_TRANSITIONS.get(previous, frozenset())
        if target not in allowed:
            raise HarnessError(
                "illegal_state_transition",
                f"illegal transition {previous.value} -> {target.value}",
                detail={"from": previous.value, "to": target.value},
            )
        run["status"] = target
        self._statuses[run_id] = target
        await self._append_locked(
            run_id,
            "STATE_CHANGED",
            {"from": previous.value, "to": target.value},
        )
        await self._save_snapshot(run_id)

    async def _save_snapshot(self, run_id: str) -> None:
        run = self._runs.get(run_id)
        if run is None:
            return
        status: RunState = run["status"]
        commit = run.get("workspace_commit")
        head = getattr(self.workspace, "current_head", None)
        if callable(head) and not run.get("workspace_commit_restored"):
            try:
                value = await self._call(head)
                if isinstance(value, str) and value:
                    commit = value
                    run["workspace_commit"] = commit
            except Exception:
                # HEAD is useful recovery metadata, not a reason to abort the
                # run loop.
                pass
        budget_state = await self._budget_snapshot(run_id)
        budget_started_at = run.get("budget_started_at")
        if budget_started_at is None and isinstance(budget_state, dict):
            budget_started_at = budget_state.get("started_at")
            if budget_started_at is not None:
                run["budget_started_at"] = budget_started_at
        state = {
            "run_id": run_id,
            "state": status.value,
            "status": status.value,
            "messages": run["messages"],
            "tool_calls": run["tool_calls"],
            "tokens": run["total_tokens"],
            "config": run["config"],
            "task": run["task"],
            "step": run["step"],
            "current_step_id": run.get("current_step_id"),
            "workspace_id": run["workspace_id"],
            "workspace_commit": commit,
            "step_ids": sorted(run["used_step_ids"]),
            # Hard-cap recovery data: consumed tokens, admitted tool calls and
            # the run's wall-clock origin survive a fresh-runtime resume.
            "budget": budget_state,
            "budget_started_at": budget_started_at,
            # Barge-in recovery metadata: checkpoint order (not the message
            # copies) is enough to validate a REWIND target after a crash.
            "checkpoint_order": list(run.get("checkpoint_order") or []),
            "rewind_count": int(run.get("rewind_count") or 0),
            "rewind_force_step_ids": sorted(run.get("rewind_force_step_ids") or []),
            "stale_results": int(run.get("stale_results") or 0),
            # Crash-mid-tool recovery: a snapshot written after the synthetic
            # result must still remember which ids are blocked, and which
            # retries were already spent.
            "unresolved_tool_ids": sorted(
                run.get("unresolved_tool_ids") or []
            ),
            "retry_consumed_step_ids": sorted(
                run.get("retry_consumed_step_ids") or []
            ),
        }
        await self._call(
            self.store.save_snapshot,
            run_id,
            int(run.get("last_seq", 0)),
            _json_safe(state),
            commit,
        )

    async def _finish(self, run_id: str, status: RunState, **payload: Any) -> None:
        async with self._lock_for(run_id):
            await self._finish_locked(run_id, status, **payload)

    async def _finish_locked(
        self, run_id: str, status: RunState, **payload: Any
    ) -> None:
        run = self._runs[run_id]
        if run.get("finished"):
            return
        await self._append_locked(
            run_id,
            "RUN_FINISHED",
            {"status": status.value, **payload},
        )
        run["finished"] = True
        # Remember the terminal outcome so a late runtime error cannot rewrite
        # a concurrent cancel into run_terminal in the returned RunResult.
        if status == RunState.FAILED:
            run["terminal_error_code"] = payload.get("error_code") or "runtime_error"
        else:
            run["terminal_error_code"] = None

    async def _park_for_approval(
        self, run_id: str, run: dict[str, Any]
    ) -> None:
        """Park a crashed-mid-tool run without fabricating an illegal edge.

        ``EXECUTING_TOOL`` has no ``WAITING_APPROVAL`` transition, so the
        status moves in memory and the snapshot records it.  The synthetic
        ``interrupted_unknown`` result already in the stream keeps the
        conversation balanced and proves the tool was never settled.
        """
        if run.get("finished") or run["status"] in _TERMINAL_STATES:
            return
        run["status"] = RunState.WAITING_APPROVAL
        self._statuses[run_id] = RunState.WAITING_APPROVAL
        await self._save_snapshot(run_id)

    async def _enter_planning_from_approval(
        self, run_id: str, run: dict[str, Any]
    ) -> None:
        """Move WAITING_APPROVAL (even an implicit park) into PLANNING."""
        if run["status"] != RunState.WAITING_APPROVAL:
            # A caller may approve before the explicit park snapshot was
            # written; mirror the budget-suspension in-memory switch first.
            run["status"] = RunState.WAITING_APPROVAL
            self._statuses[run_id] = RunState.WAITING_APPROVAL
        await self._transition(run_id, RunState.PLANNING)

    async def _suspend_for_budget(
        self, run_id: str, exc: Exception
    ) -> None:
        """Park the run in WAITING_APPROVAL without deleting the workspace.

        The legal transition table has no ``EXECUTING_TOOL``/``OBSERVING`` ->
        ``WAITING_APPROVAL`` edge, so the suspension follows the PAUSE pattern:
        append the reason event, switch the in-memory state and save a snapshot
        at that event's seq.  No illegal ``STATE_CHANGED`` is written, and the
        event projection maps ``BUDGET_EXCEEDED`` to ``WAITING_APPROVAL`` for
        recovery.
        """
        code = getattr(exc, "code", None) or "budget_exceeded"
        reason = getattr(exc, "message", None) or str(exc)
        detail = getattr(exc, "detail", None) or {}
        async with self._lock_for(run_id):
            run = self._runs[run_id]
            if run.get("finished") or run["status"] in _TERMINAL_STATES:
                return
            # Re-resuming an already exhausted run must not grow the event
            # stream with another identical BUDGET_EXCEEDED.  A settled tool
            # result since the last suspension is real progress and allows a
            # fresh fact to be recorded.
            duplicate = (
                run.get("last_budget_error_code") == code
                and not run.get("tool_progress_since_budget")
            )
            if not duplicate:
                await self._append_locked(
                    run_id,
                    "BUDGET_EXCEEDED",
                    {
                        "code": code,
                        "reason": reason,
                        "detail": detail,
                        "previous_state": run["status"].value,
                    },
                )
            # The blocked call (and any later call in the same assistant
            # message) stays in the conversation but has no result.  Persist a
            # synthetic failed result so resume/approval sees a balanced
            # assistant tool_calls / tool-message history.
            await self._settle_suspended_tool_calls_locked(
                run_id, run, code, reason
            )
            run["status"] = RunState.WAITING_APPROVAL
            run["budget_error_code"] = code
            run["last_budget_error_code"] = code
            run["tool_progress_since_budget"] = False
            self._statuses[run_id] = RunState.WAITING_APPROVAL
            await self._save_snapshot(run_id)

    async def _settle_suspended_tool_calls_locked(
        self,
        run_id: str,
        run: dict[str, Any],
        code: str,
        reason: str,
    ) -> None:
        """Persist non-executed results for unsettled calls in the last turn."""
        calls = self._current_assistant_tool_calls(run["messages"])
        if not calls:
            return
        settled = {
            message.get("tool_call_id")
            for message in run["messages"]
            if isinstance(message, dict) and message.get("role") == "tool"
        }
        for call in calls:
            if not isinstance(call, dict):
                continue
            step_id = call.get("id")
            if not isinstance(step_id, str) or not step_id:
                continue
            if step_id in settled:
                continue
            function = call.get("function") or {}
            name = function.get("name") if isinstance(function, dict) else ""
            payload = {
                "step_id": step_id,
                "name": name,
                "ok": False,
                "result": None,
                "error": {"code": code, "message": reason},
                "error_code": code,
                "attempts": 1,
                "idempotent_reused": False,
                "forced": False,
                "suspended": True,
                "stale": False,
                "replayed": False,
            }
            await self._append_locked(run_id, "TOOL_RESULT", payload)
            run["messages"].append(
                {
                    "role": "tool",
                    "tool_call_id": step_id,
                    "content": self._tool_content_from_payload(payload),
                }
            )
            settled.add(step_id)

    @staticmethod
    def _current_assistant_tool_calls(messages: list[dict]) -> list[dict]:
        for message in reversed(messages):
            if not isinstance(message, dict):
                continue
            if message.get("role") != "assistant":
                continue
            calls = message.get("tool_calls")
            return list(calls) if isinstance(calls, list) else []
        return []

    @classmethod
    def _reconcile_unanswered_tool_calls(
        cls,
        messages: list[dict],
        unresolved_ids: set[str] | None = None,
    ) -> tuple[list[dict], list[dict]]:
        """Synthesize one interrupted reply per unanswered call occurrence.

        A retried step may legitimately appear twice in the assistant history
        with only one settled reply (the retry crashed).  Counting replies per
        id globally would leave the second occurrence dangling, so replies are
        consumed in call order and every deficit gets its own synthetic tool
        message.
        """
        unresolved = unresolved_ids or set()
        replies: dict[str, int] = {}
        for message in messages:
            if (
                isinstance(message, dict)
                and message.get("role") == "tool"
                and isinstance(message.get("tool_call_id"), str)
            ):
                step_id = message["tool_call_id"]
                replies[step_id] = replies.get(step_id, 0) + 1

        synthesized: list[dict] = []
        index = 0
        while index < len(messages):
            message = messages[index]
            index += 1
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            pending: list[dict] = []
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                step_id = call.get("id")
                if not isinstance(step_id, str) or not step_id:
                    continue
                if replies.get(step_id, 0) > 0:
                    replies[step_id] -= 1
                    continue
                function = call.get("function") or {}
                name = (
                    function.get("name")
                    if isinstance(function, dict)
                    else None
                )
                known = step_id in unresolved
                payload = {
                    "step_id": step_id,
                    "name": name,
                    "ok": False,
                    "result": None,
                    "error": None,
                    "error_code": (
                        "interrupted_unknown" if known else "interrupted"
                    ),
                    "stale": True,
                    "discarded": True,
                }
                pending.append(
                    {
                        "role": "tool",
                        "tool_call_id": step_id,
                        "content": cls._tool_content_from_payload(payload),
                    }
                )
                synthesized.append(payload)
            if pending:
                messages[index:index] = pending
                index += len(pending)
        return messages, synthesized

    @staticmethod
    def _status_from_events(events: list[dict]) -> RunState | None:
        status: RunState | None = None
        for event in events:
            event_type = event.get("type")
            payload = event.get("payload") or {}
            if event_type == "RUN_CREATED":
                status = _coerce_state(payload.get("status")) or RunState.INIT
            elif event_type == "STATE_CHANGED":
                status = _coerce_state(payload.get("to")) or status
            elif event_type == "PAUSE":
                status = RunState.INTERRUPTED
            elif event_type == "BUDGET_EXCEEDED":
                # Budget/loop suspension is recorded like PAUSE: the event
                # itself is the authoritative reason for WAITING_APPROVAL and
                # no illegal STATE_CHANGED row is fabricated.
                status = RunState.WAITING_APPROVAL
            elif event_type == "INTERRUPT_APPLIED":
                if payload.get("waiting_approval"):
                    status = RunState.WAITING_APPROVAL
            elif event_type == "CANCEL":
                status = RunState.FAILED
            elif event_type == "RUN_FINISHED":
                status = _coerce_state(payload.get("status")) or status
        return status

    async def _replay_state(self, run_id: str) -> dict[str, Any]:
        """Restore the latest snapshot and replay only its event tail.

        The event stream must be contiguous from seq 1 and the snapshot seq
        must name an existing event.  Otherwise recovery would have to guess
        whether a tool side effect happened, so it raises
        ``state_store_corrupt`` instead.
        """
        events = await self._call(self.store.load_events, run_id)
        if not events:
            raise HarnessError(
                "run_not_found", f"run {run_id} has no events"
            )

        seqs = [int(event["seq"]) for event in events]
        if seqs != list(range(1, len(seqs) + 1)):
            raise HarnessError(
                "state_store_corrupt",
                f"run {run_id} event stream is not contiguous from seq 1",
                detail={"seqs": seqs},
            )

        snapshot = await self._call(self.store.load_latest_snapshot, run_id)
        snapshot_seq = 0
        if isinstance(snapshot, dict):
            snapshot_seq = int(snapshot.get("snapshot_seq") or 0)
            if snapshot_seq > 0 and snapshot_seq not in seqs:
                raise HarnessError(
                    "state_store_corrupt",
                    f"snapshot seq {snapshot_seq} has no matching event",
                    detail={"snapshot_seq": snapshot_seq, "last_seq": seqs[-1]},
                )
        tail = [event for event in events if int(event["seq"]) > snapshot_seq]
        if tail and int(tail[0]["seq"]) != snapshot_seq + 1:
            raise HarnessError(
                "state_store_corrupt",
                "event tail does not start at snapshot_seq + 1",
                detail={
                    "snapshot_seq": snapshot_seq,
                    "next_seq": int(tail[0]["seq"]),
                },
            )

        created_event = next(
            (event for event in events if event["type"] == "RUN_CREATED"), None
        )
        created = (created_event or {}).get("payload") or {}

        if isinstance(snapshot, dict):
            status = (
                _coerce_state(snapshot.get("state") or snapshot.get("status"))
                or RunState.INIT
            )
            messages = _json_safe(snapshot.get("messages") or [])
            tool_calls = int(snapshot.get("tool_calls") or 0)
            total_tokens = int(snapshot.get("tokens") or 0)
            config = _json_safe(
                snapshot.get("config") or created.get("config") or {}
            )
            task = _json_safe(snapshot.get("task") or created.get("task") or {})
            step = int(snapshot.get("step") or 0)
            current_step_id = snapshot.get("current_step_id")
            if not isinstance(current_step_id, str) or not current_step_id:
                current_step_id = None
            workspace_id = snapshot.get("workspace_id")
            workspace_commit = snapshot.get("workspace_commit")
            used_step_ids = {
                str(value)
                for value in (snapshot.get("step_ids") or [])
                if isinstance(value, str) and value
            }
            budget_state = (
                _json_safe(snapshot.get("budget"))
                if isinstance(snapshot.get("budget"), dict)
                else None
            )
            budget_started_at = snapshot.get("budget_started_at")
            checkpoint_order = [
                str(value)
                for value in (snapshot.get("checkpoint_order") or [])
                if isinstance(value, str) and value
            ]
            rewind_count = int(snapshot.get("rewind_count") or 0)
            rewind_force_step_ids = {
                str(value)
                for value in (snapshot.get("rewind_force_step_ids") or [])
                if isinstance(value, str) and value
            }
            stale_results = int(snapshot.get("stale_results") or 0)
            unresolved_tool_ids = {
                str(value)
                for value in (snapshot.get("unresolved_tool_ids") or [])
                if isinstance(value, str) and value
            }
            retry_consumed_step_ids = {
                str(value)
                for value in (snapshot.get("retry_consumed_step_ids") or [])
                if isinstance(value, str) and value
            }
        else:
            status = _coerce_state(created.get("status")) or RunState.INIT
            task = _json_safe(created.get("task") or {})
            config = _json_safe(created.get("config") or {})
            messages = [{"role": "user", "content": task.get("goal", "")}]
            tool_calls = 0
            total_tokens = 0
            step = 0
            current_step_id = None
            workspace_id = None
            workspace_commit = None
            used_step_ids = set()
            budget_state = None
            budget_started_at = None
            checkpoint_order = []
            rewind_count = 0
            rewind_force_step_ids = set()
            stale_results = 0
            unresolved_tool_ids = set()
            retry_consumed_step_ids = set()

        if budget_started_at is None:
            budget_started_at = created.get("budget_started_at")
        if budget_started_at is None and isinstance(budget_state, dict):
            budget_started_at = budget_state.get("started_at")

        cfg = RuntimeConfig.model_validate(config)
        if not workspace_id:
            workspace_id = self._resolve_workspace_id(task, cfg, run_id)

        # Seed ids from the whole stream (not only the tail): snapshot step_ids
        # may already cover everything before snapshot_seq.
        completed_results: dict[str, dict] = {}
        result_seqs: dict[str, int] = {}
        checkpoint_seqs: dict[str, int] = {}
        last_checkpoint_seq = 0
        previous_state: RunState | None = None
        interrupted_unknown_present = False
        last_budget_error_code: str | None = None
        tool_progress_since_budget = False
        next_step = 0
        for event in events:
            event_type = event["type"]
            payload = event.get("payload") or {}
            if event_type in {"TOOL_REQUEST", "TOOL_RESULT"}:
                step_id = payload.get("step_id")
                if isinstance(step_id, str) and step_id:
                    used_step_ids.add(step_id)
            if event_type in {"LLM_REQUEST", "TOOL_REQUEST"}:
                step_id = payload.get("step_id")
                if isinstance(step_id, str) and step_id:
                    current_step_id = step_id
            if event_type == "TOOL_RESULT" and payload.get("stale"):
                # A stale/interrupted result never executed; the id must stay
                # available for a reissued call (and never count as completed).
                step_id = payload.get("step_id")
                if isinstance(step_id, str) and step_id:
                    used_step_ids.discard(step_id)
                    if payload.get("error_code") == "interrupted_unknown":
                        # The tool request was ambiguous (crash mid-tool);
                        # keep it blocked until a human skip/retry decision.
                        unresolved_tool_ids.add(step_id)
                        interrupted_unknown_present = True
                    else:
                        # A barge-in stale result settles the request safely.
                        unresolved_tool_ids.discard(step_id)
            if event_type == "TOOL_RETRY_CONSUMED":
                step_id = payload.get("step_id")
                if isinstance(step_id, str) and step_id:
                    retry_consumed_step_ids.add(step_id)
            if event_type == "CHECKPOINT_CREATED":
                step_id = payload.get("step_id")
                if isinstance(step_id, str) and step_id:
                    checkpoint_seqs[step_id] = int(event["seq"])
                    last_checkpoint_seq = int(event["seq"])
                    if step_id not in checkpoint_order:
                        checkpoint_order.append(step_id)
            if event_type == "REWIND":
                # A rewind truncates the replayed history: only results whose
                # TOOL_RESULT precedes the checkpoint's event seq belong to the
                # restored state.  The target tool's own result is after the
                # checkpoint, so it must be re-executed if replanned.
                rewind_seq = int(event["seq"])
                checkpoint_seq = int(
                    payload.get("checkpoint_seq")
                    or checkpoint_seqs.get(payload.get("target_step_id"), 0)
                    or last_checkpoint_seq
                )
                if checkpoint_seq <= 0 or checkpoint_seq >= rewind_seq:
                    raise HarnessError(
                        "state_store_corrupt",
                        f"REWIND for run {run_id} has no preceding checkpoint",
                        detail={
                            "rewind_seq": rewind_seq,
                            "checkpoint_seq": checkpoint_seq,
                            "target_step_id": payload.get("target_step_id"),
                        },
                    )
                completed_results = {
                    key: value
                    for key, value in completed_results.items()
                    if result_seqs.get(key, 0) < checkpoint_seq
                }
                result_seqs = {
                    key: seq
                    for key, seq in result_seqs.items()
                    if seq < checkpoint_seq
                }
                checkpoint_order = [
                    str(value)
                    for value in (payload.get("checkpoint_order") or [])
                    if isinstance(value, str) and value
                ]
                restored_used = payload.get("used_step_ids") or []
                used_step_ids = {
                    str(value)
                    for value in restored_used
                    if isinstance(value, str) and value
                }
                next_step = int(payload.get("step") or 0)
                rewind_count = max(rewind_count, int(payload.get("n") or 0))
                rewind_force_step_ids.update(
                    str(value)
                    for value in (payload.get("stale_step_ids") or [])
                    if isinstance(value, str) and value
                )
                tool_progress_since_budget = True
            elif event_type == "LLM_RESPONSE":
                next_step += 1
            if event_type == "TOOL_RESULT":
                step_id = payload.get("step_id")
                if (
                    isinstance(step_id, str)
                    and step_id
                    and not payload.get("stale")
                    and not payload.get("suspended")
                ):
                    # A settled execution resolves a crash-interrupted id.
                    unresolved_tool_ids.discard(step_id)
                # Stale interrupt results never enter ``completed_results``;
                # the synthetic tool message is reconstructed from the event so
                # a resumed LLM still has a balanced tool_calls history.
                # Suspended results are a synthetic settlement for human
                # approval, not a completed execution that a resumed LLM should
                # reuse.
                if (
                    isinstance(step_id, str)
                    and step_id
                    and not payload.get("stale")
                    and not payload.get("suspended")
                ):
                    # A replayed result is history reconstruction.  Keep the
                    # original settled result's seq so REWIND filtering still
                    # uses the canonical execution point.
                    if payload.get("replayed") and step_id in completed_results:
                        pass
                    else:
                        completed_results[step_id] = payload
                        result_seqs[step_id] = int(event["seq"])
                    # A replayed result is history reconstruction, not new
                    # progress since the last suspension.
                    if not payload.get("replayed"):
                        tool_progress_since_budget = True
            elif event_type == "BUDGET_EXCEEDED":
                last_budget_error_code = payload.get("code")
                tool_progress_since_budget = False
            elif event_type == "PAUSE":
                previous = _coerce_state(payload.get("previous_state"))
                if previous is not None:
                    previous_state = previous

        finished = False
        finish_payload: dict | None = None
        last_final_output: str | None = None
        interrupted_results: list[dict] = []

        # A request without a result in its replay segment crashed inside the
        # tool: the call is ambiguous but must not leave a dangling assistant
        # tool_calls message.  Results are scoped per REWIND segment so a
        # pre-rewind stale result cannot settle a post-rewind request with the
        # same step id.
        resolved_segments: list[set[str]] = [set()]
        for event in tail:
            if event["type"] == "REWIND":
                resolved_segments.append(set())
                continue
            if event["type"] == "TOOL_RESULT":
                step_id = (event.get("payload") or {}).get("step_id")
                if step_id:
                    resolved_segments[-1].add(str(step_id))
        segment_index = 0
        resolved_requests = resolved_segments[0]
        synthetic_requests: set[str] = set()

        for event in tail:
            event_type = event["type"]
            payload = event.get("payload") or {}
            if event_type == "STATE_CHANGED":
                target = _coerce_state(payload.get("to"))
                if target is not None:
                    status = target
            elif event_type == "PAUSE":
                status = RunState.INTERRUPTED
                previous = _coerce_state(payload.get("previous_state"))
                if previous is not None:
                    previous_state = previous
            elif event_type == "INSTRUCTION_APPENDED":
                instruction = payload.get("instruction")
                if isinstance(instruction, str) and instruction:
                    messages.append(
                        {"role": "user", "content": instruction}
                    )
            elif event_type == "BUDGET_EXCEEDED":
                status = RunState.WAITING_APPROVAL
                last_budget_error_code = payload.get("code")
                tool_progress_since_budget = False
            elif event_type == "INTERRUPT_APPLIED":
                # A low-confidence voice interrupt parks for approval without
                # fabricating an illegal STATE_CHANGED edge.
                if payload.get("waiting_approval"):
                    status = RunState.WAITING_APPROVAL
            elif event_type == "REWIND":
                # Event-sourced rewind: restore exactly the state recorded at
                # the checkpoint instead of deriving it from earlier events.
                segment_index += 1
                resolved_requests = resolved_segments[segment_index]
                synthetic_requests = set()
                restored_messages = payload.get("messages")
                if isinstance(restored_messages, list):
                    messages = _json_safe(restored_messages)
                checkpoint_order = [
                    str(value)
                    for value in (payload.get("checkpoint_order") or [])
                    if isinstance(value, str) and value
                ]
                restored_used = payload.get("used_step_ids") or []
                used_step_ids = {
                    str(value)
                    for value in restored_used
                    if isinstance(value, str) and value
                }
                rewind_force_step_ids.update(
                    str(value)
                    for value in (payload.get("stale_step_ids") or [])
                    if isinstance(value, str) and value
                )
                step = int(payload.get("step") or 0)
                tool_calls = int(payload.get("tool_calls") or 0)
                commit = payload.get("workspace_commit")
                if isinstance(commit, str) and commit:
                    workspace_commit = commit
                rewind_count = max(
                    rewind_count, int(payload.get("n") or 0)
                )
                interrupted_results.clear()
                last_final_output = None
            elif event_type == "CANCEL":
                status = RunState.FAILED
                finished = True
                finish_payload = {
                    "status": RunState.FAILED.value,
                    "error_code": "cancelled",
                    "reason": payload.get("reason"),
                }
            elif event_type == "RUN_FINISHED":
                target = _coerce_state(payload.get("status"))
                if target is not None:
                    status = target
                finished = True
                finish_payload = payload
            elif event_type == "CHECKPOINT_CREATED":
                # Only checkpoints after snapshot_seq may move the head.  A
                # checkpoint older than the snapshot was already folded into
                # the snapshot's newer workspace_commit.
                commit = payload.get("workspace_commit")
                if isinstance(commit, str) and commit:
                    workspace_commit = commit
            elif event_type == "LLM_RESPONSE":
                total_tokens += _usage_tokens(payload.get("usage"))
                if payload.get("tool_calls"):
                    messages.append(_assistant_message(payload))
                elif payload.get("content") is not None:
                    last_final_output = payload.get("content")
            elif event_type == "TOOL_REQUEST":
                step_id = payload.get("step_id")
                if (
                    step_id
                    and step_id not in resolved_requests
                    and step_id not in synthetic_requests
                ):
                    synthetic_requests.add(step_id)
                    interrupted = {
                        "step_id": step_id,
                        "name": payload.get("name"),
                        "ok": False,
                        "result": None,
                        "error": None,
                        "error_code": "interrupted_unknown",
                        "stale": True,
                    }
                    unresolved_tool_ids.add(step_id)
                    used_step_ids.add(step_id)
                    tool_calls += 1
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": step_id,
                            "content": self._tool_content_from_payload(
                                interrupted
                            ),
                        }
                    )
                    interrupted_results.append(interrupted)
            elif event_type == "TOOL_RETRY_CONSUMED":
                step_id = payload.get("step_id")
                if isinstance(step_id, str) and step_id:
                    retry_consumed_step_ids.add(step_id)
            elif event_type == "TOOL_RESULT":
                step_id = payload.get("step_id")
                if payload.get("stale"):
                    # Reconstruct one synthetic tool message so a resumed LLM
                    # has a balanced history.  The original stale payload may
                    # carry late output; it must not enter state.  Only an
                    # ``interrupted_unknown`` result names a crash-mid-tool
                    # block; barge-in stale results stay ``interrupted``.
                    interrupted_unknown = (
                        payload.get("error_code") == "interrupted_unknown"
                    )
                    if step_id:
                        if interrupted_unknown:
                            unresolved_tool_ids.add(step_id)
                            interrupted_unknown_present = True
                        else:
                            unresolved_tool_ids.discard(step_id)
                        synthetic = {
                            "step_id": step_id,
                            "name": payload.get("name"),
                            "ok": False,
                            "result": None,
                            "error": None,
                            "error_code": (
                                "interrupted_unknown"
                                if interrupted_unknown
                                else "interrupted"
                            ),
                            "stale": True,
                            "discarded": True,
                        }
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": step_id,
                                "content": self._tool_content_from_payload(
                                    synthetic
                                ),
                            }
                        )
                    continue
                suspended = bool(payload.get("suspended"))
                if step_id and not suspended:
                    # A settled execution resolves a crash-interrupted id.
                    unresolved_tool_ids.discard(step_id)
                if step_id and not payload.get("replayed") and not suspended:
                    tool_calls += 1
                if not suspended and not payload.get("replayed"):
                    tool_progress_since_budget = True
                if step_id:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": step_id,
                            "content": self._tool_content_from_payload(payload),
                        }
                    )

        # A pause/crash after the assistant planned calls but before
        # TOOL_REQUEST leaves no request event to settle.  Reconcile the final
        # conversation directly so every assistant tool_call has a tool reply.
        # An explicit PAUSE is not a crash: resuming it keeps the pre-D5
        # continuation contract and settles as plain ``interrupted``.  A crash
        # (no PAUSE, status EXECUTING_TOOL) keeps the crash-mid-tool block.
        # Never exempt a pause taken *after* the run already parked (the
        # PAUSE.previous_state is then WAITING_APPROVAL) or a stream that
        # already contains an interrupted_unknown settlement: clearing those
        # would execute the ambiguous id without approval.
        paused_resume = (
            status == RunState.INTERRUPTED
            and previous_state != RunState.WAITING_APPROVAL
            and not interrupted_unknown_present
        )
        reconcile_unresolved = (
            set() if paused_resume else unresolved_tool_ids
        )
        messages, reconciled = self._reconcile_unanswered_tool_calls(
            messages, reconcile_unresolved
        )
        for payload in reconciled:
            step_id = payload.get("step_id")
            if isinstance(step_id, str):
                used_step_ids.discard(step_id)
                if step_id in reconcile_unresolved:
                    # A snapshot may already know the request crashed mid-tool
                    # even when the event tail is empty.  Keep the stronger
                    # interrupted_unknown classification, never "interrupted".
                    payload["stale"] = True
                    payload["error_code"] = "interrupted_unknown"
        interrupted_results.extend(reconciled)
        if paused_resume:
            unresolved_tool_ids = set()

        if finish_payload is None:
            for event in reversed(events):
                if event["type"] == "RUN_FINISHED":
                    finish_payload = event.get("payload") or {}
                    break
                if event["type"] == "CANCEL":
                    finish_payload = {
                        "status": RunState.FAILED.value,
                        "error_code": "cancelled",
                        "reason": (event.get("payload") or {}).get("reason"),
                    }
                    break

        started = _parse_datetime(created.get("started_at")) or _utc_now()
        run: dict[str, Any] = {
            "status": status,
            "messages": messages,
            "tool_calls": tool_calls,
            "total_tokens": total_tokens,
            "config": config,
            "task": task,
            "step": max(int(next_step) - 1, 0),
            "current_step_id": current_step_id,
            "workspace_id": workspace_id,
            "workspace_commit": workspace_commit,
            "used_step_ids": used_step_ids,
            "last_seq": seqs[-1],
            "finished": finished,
            # A restored HEAD is the authoritative recovery point until a new
            # checkpoint supersedes it.
            "workspace_commit_restored": workspace_commit is not None,
            "llm_reserved": False,
            "budget_started_at": budget_started_at,
            "last_budget_error_code": last_budget_error_code,
            "tool_progress_since_budget": tool_progress_since_budget,
            "trace_id": created.get("trace_id") or uuid.uuid4().hex,
            "interrupt": None,
            "checkpoints": {},
            "checkpoint_order": checkpoint_order,
            "rewind_count": rewind_count,
            "rewind_force_step_ids": rewind_force_step_ids,
            "stale_results": stale_results,
            "unresolved_tool_ids": unresolved_tool_ids,
            "retry_consumed_step_ids": retry_consumed_step_ids,
            "approval_skipped_step_ids": set(),
            "approval_retry_step_ids": set(),
            "completed_results": completed_results,
            "completed_seqs": result_seqs,
        }
        return {
            "run_id": run_id,
            "run": run,
            "next_step": int(next_step),
            "completed_results": completed_results,
            "interrupted_results": interrupted_results,
            "previous_state": previous_state,
            "finish_payload": finish_payload,
            "last_final_output": last_final_output,
            "trace_id": created.get("trace_id") or uuid.uuid4().hex,
            "started_at": started,
            "budget": budget_state,
            "budget_started_at": budget_started_at,
        }

    def _replay_result(
        self, run: dict[str, Any], replay: dict[str, Any]
    ) -> RunResult:
        """Return a terminal run's persisted result without executing anything."""
        payload = replay.get("finish_payload") or {}
        status: RunState = run["status"]
        final_output = payload.get("final_output")
        if final_output is None and status == RunState.COMPLETED:
            final_output = replay.get("last_final_output")
        error_code = payload.get("error_code")
        return RunResult(
            run_id=replay["run_id"],
            trace_id=replay["trace_id"],
            status=status,
            final_output=final_output,
            error_code=error_code,
            tool_calls=int(run["tool_calls"]),
            total_tokens=int(run["total_tokens"]),
            started_at=replay["started_at"],
            finished_at=_utc_now(),
        )

    # -- optional seams ----------------------------------------------------

    async def _load_tool_specs(self) -> list[Any]:
        if self.tool_specs is not None:
            if isinstance(self.tool_specs, dict):
                return list(self.tool_specs.values())
            return list(self.tool_specs)
        lister = getattr(self.tools, "list_tools", None)
        if not callable(lister):
            # IdempotentToolWrapper seam: expose the wrapped registry's specs.
            registry = getattr(self.tools, "registry", None)
            lister = getattr(registry, "list_tools", None)
        if not callable(lister):
            return []
        try:
            value = await self._call(lister)
            return list(value or [])
        except HarnessError:
            raise
        except Exception as exc:
            raise HarnessError("tool_list_failed", str(exc)) from exc

    @staticmethod
    def _coerce_budget(budget):
        if isinstance(budget, BudgetConfig):
            return BudgetGuard(budget)
        if isinstance(budget, dict):
            return BudgetGuard(BudgetConfig.model_validate(budget))
        return budget

    def _configure_budget(self, cfg: RuntimeConfig) -> None:
        """Honor ``RuntimeConfig.budget`` when no constructor budget was given.

        A constructor budget is a process-level seam and is kept for every run.
        Otherwise each run's persisted config decides: a config budget creates
        a fresh guard (later rehydrated from the snapshot), and a run without
        one does not inherit a previous run's guard.
        """
        if self._budget_from_constructor:
            return
        self.budget = self._coerce_budget(cfg.budget) if cfg.budget else None

    def _start_run_budget(self, run_id: str) -> float | None:
        if self.budget is None:
            return None
        starter = getattr(self.budget, "start_run", None)
        if not callable(starter):
            return None
        try:
            return starter(run_id)
        except Exception as exc:
            logger.warning(
                "budget start_run failed for %s: %s", run_id, exc
            )
            return None

    async def _budget_snapshot(self, run_id: str) -> dict | None:
        if self.budget is None:
            return None
        snapshotter = getattr(self.budget, "snapshot", None)
        if not callable(snapshotter):
            return None
        try:
            value = await self._call(snapshotter, run_id)
        except Exception as exc:
            logger.warning(
                "budget snapshot failed for %s: %s", run_id, exc
            )
            return None
        if isinstance(value, dict):
            return _json_safe(value)
        return None

    def _restore_budget(
        self, run_id: str, replay: dict[str, Any], run: dict[str, Any]
    ) -> None:
        if self.budget is None:
            return
        restore = getattr(self.budget, "restore", None)
        if not callable(restore):
            return
        state = replay.get("budget") or {}
        started_at = replay.get("budget_started_at")
        if started_at is None:
            started_at = state.get("started_at")
        # A pause does not write a snapshot, so the latest snapshot can lag the
        # replayed event stream.  Never let it under-count a hard cap: the
        # counter is the larger of the snapshot and the replayed projection.
        consumed_tokens = max(
            int(state.get("consumed") or 0),
            int(run.get("total_tokens") or 0),
        )
        tool_calls = max(
            int(state.get("tool_calls") or 0),
            int(run.get("tool_calls") or 0),
        )
        try:
            restore(
                run_id,
                consumed_tokens=consumed_tokens,
                tool_calls=tool_calls,
                started_at=started_at,
            )
        except Exception as exc:
            logger.warning(
                "budget restore failed for %s: %s", run_id, exc
            )
            return
        run["budget_started_at"] = started_at

    async def _release_reservation(
        self, run_id: str, reservation_id: str
    ) -> None:
        """Refund one exact reservation id through the budget seam."""
        release = (
            getattr(self.budget, "release_llm", None)
            if self.budget is not None
            else None
        )
        if not callable(release):
            return
        try:
            # Call a sync seam synchronously so this cleanup also works in
            # a task that is unwinding from asyncio.CancelledError (the
            # finally path must not depend on a new worker thread/future).
            if inspect.iscoroutinefunction(release):
                await release(run_id, reservation_id=reservation_id)
            else:
                try:
                    value = release(run_id, reservation_id=reservation_id)
                except TypeError:
                    # Legacy sync budget whose release_llm only takes a
                    # run id.
                    value = release(run_id)
                if inspect.isawaitable(value):
                    await value
        except Exception as exc:
            logger.warning(
                "budget reservation release failed for %s: %s",
                run_id,
                exc,
            )

    async def _release_pending_llm(self, run_id: str) -> None:
        """Refund a reservation whose LLM response will never be recorded.

        Releases the exact ``reservation_id`` stored by ``_check_llm``.  The
        released id is remembered so a delayed ``_record_llm_response`` can be
        matched against the guard: an already-released id is a no-op there
        instead of consuming somebody else's reservation.
        """
        run = self._runs.get(run_id)
        if run is None:
            return
        reservation_id = run.get("llm_reservation_id")
        if not reservation_id:
            run["llm_reserved"] = False
            return
        await self._release_reservation(run_id, reservation_id)
        run["llm_reserved"] = False
        run["llm_released_reservation_id"] = reservation_id
        run["llm_reservation_id"] = None

    async def _compact_context(
        self, run_id: str, trace_id: str, messages: list[dict]
    ) -> tuple[int, int] | None:
        """Compact in place and return ``(tokens_before, tokens_after)``.

        ``None`` means no compactor is configured; the caller then records its
        own estimates.  Compactor-reported token counts win when present,
        otherwise the pre/post message estimates are used.  Event and trace
        emission still only happens for a real change, so a no-op compactor
        adds no noise while still reporting its context size.
        """
        if self.compactor is None:
            return None
        estimated_before = _estimate_tokens(messages)
        original = list(messages)
        value = await self._call(self.compactor.compact, run_id, messages)
        compacted = _get(value, "messages")
        if compacted is None and isinstance(value, list):
            compacted = value
        tokens_before = _get(value, "tokens_before")
        tokens_after = _get(value, "tokens_after")
        dropped = _get(value, "dropped_span_ids") or []
        summarized = _get(value, "summary_span_ids") or []
        compacted_messages = list(compacted) if compacted is not None else None
        if compacted_messages is not None:
            messages[:] = compacted_messages
        if tokens_before is None:
            tokens_before = estimated_before
        if tokens_after is None:
            tokens_after = _estimate_tokens(messages)
        # A no-op compactor must not add event/trace noise.  Any of these facts
        # means compaction really changed the live context.
        changed = bool(
            (compacted_messages is not None and compacted_messages != original)
            or dropped
            or summarized
            or tokens_before != tokens_after
        )
        if not changed:
            return tokens_before, tokens_after
        payload = {
            "tokens_before": tokens_before,
            "tokens_after": tokens_after,
            "dropped_span_ids": dropped,
            "summary_span_ids": summarized,
            "message_count": len(messages),
        }
        await self._append(run_id, "CONTEXT_COMPACTED", payload)
        await self._trace_compaction(trace_id, payload)
        return tokens_before, tokens_after

    async def _trace_compaction(self, trace_id: str, payload: dict) -> None:
        """Mirror a real compaction into the optional TracePort.

        The span carries the full ``CompactResult`` payload; tracers that also
        implement ``record_event`` get an explicit ``CONTEXT_COMPACTED``
        event.  Trace failures are operational, not run-state, failures, so
        they are logged rather than rewriting the run outcome.
        """
        if self.tracer is None:
            return
        try:
            async with self._span(
                trace_id, "context", "compact", input=payload
            ):
                pass
        except Exception as exc:
            logger.warning(
                "context compaction span failed for trace %s: %s",
                trace_id,
                exc,
            )
        recorder = getattr(self.tracer, "record_event", None)
        if not callable(recorder):
            return
        try:
            await self._call(
                recorder, trace_id, "CONTEXT_COMPACTED", payload
            )
        except Exception as exc:
            logger.warning(
                "context compaction trace event failed for trace %s: %s",
                trace_id,
                exc,
            )

    async def _check_llm(self, run_id: str, messages: list[dict]) -> None:
        # A pause/cancel flipped its control flag before this boundary: never
        # reserve new headroom for a call the loop is already abandoning.
        self._raise_if_stopped(run_id)
        if self.budget is None:
            return
        estimate = _estimate_tokens(messages)
        run = self._runs.get(run_id)
        previous_id = (
            run.get("llm_reservation_id") if run is not None else None
        )
        reservation_id = await self._call(
            self.budget.check_llm,
            run_id,
            estimate,
        )
        run = self._runs.get(run_id)
        if run is not None:
            # A guard that predates id-keyed reservations returns None; the
            # legacy release path still works and no id is tracked.
            new_id = (
                reservation_id
                if isinstance(reservation_id, str) and reservation_id
                else None
            )
            # Defensive: never overwrite an outstanding reservation without
            # releasing it first, or its headroom would leak forever.
            if previous_id and previous_id != new_id:
                await self._release_reservation(run_id, previous_id)
            run["llm_reservation_id"] = new_id
            run["llm_reserved"] = new_id is not None
            # A new reservation supersedes any remembered released id.
            run.pop("llm_released_reservation_id", None)
        # ``check_llm`` may run in a worker thread.  A cancel or barge-in can
        # land after the reservation was taken but before any child task was
        # registered, so the interrupt path released nothing.  Re-check now
        # and refund the exact id we just took.
        control = self._controls.get(run_id)
        stopped = control is not None and (control.cancel or control.pause)
        interrupted = False
        if not stopped:
            interrupted = await self._interrupt_pending(run_id)
        if stopped or interrupted:
            await self._release_pending_llm(run_id)
            if stopped:
                self._raise_if_stopped(run_id)
            return
        snapshot = await self._budget_snapshot(run_id)
        if snapshot is not None:
            payload = dict(snapshot)
            payload["estimated_tokens"] = estimate
            await self._append(run_id, "BUDGET_RESERVED", payload)

    async def _check_tool(self, run_id: str, call: dict) -> None:
        if self.budget is None:
            return
        await self._call(
            self.budget.check_tool,
            run_id,
            call["name"],
            call["arguments"],
        )

    async def _checkpoint_if_needed(
        self,
        run_id: str,
        run: dict[str, Any],
        call: dict,
        tool_specs: list[Any],
    ) -> None:
        spec = self._find_spec(tool_specs, call["name"])
        if spec is None:
            return
        if not (_get(spec, "side_effect", False) or _get(spec, "mutating", False)):
            return
        creator = getattr(self.workspace, "create_checkpoint", None)
        if not callable(creator):
            return
        if await self._interrupt_pending(run_id):
            return
        value = await self._call(creator, call["id"])
        # An interrupt that landed while the checkpoint backend was running must
        # not append a post-INTERRUPT_APPLIED CHECKPOINT_CREATED event.
        if await self._interrupt_pending(run_id):
            return
        # A pause/cancel also stops before the checkpoint event and tool request.
        self._raise_if_stopped(run_id)
        commit = _get(value, "commit_hash") or _get(value, "commit")
        if isinstance(commit, str) and commit:
            run["workspace_commit"] = commit
            run["workspace_commit_restored"] = False
        seq = await self._append_unless_interrupted(
            run_id,
            "CHECKPOINT_CREATED",
            {
                "step_id": call["id"],
                "tool": call["name"],
                "workspace_commit": commit,
                "step": int(run.get("step") or 0),
                "tool_calls": int(run.get("tool_calls") or 0),
                # Persist the pre-call conversation so a REWIND after a
                # control-plane restart can restore it (the in-memory
                # checkpoint map does not survive a new runtime instance).
                "messages": _json_safe(run["messages"]),
            },
        )
        if seq is None:
            # The workspace checkpoint side effect may exist, but it is not
            # recorded after an interrupt applied.  No tool request follows.
            return
        checkpoints = run.setdefault("checkpoints", {})
        order = run.setdefault("checkpoint_order", [])
        if call["id"] not in order:
            order.append(call["id"])
        # Keep the pre-call conversation so REWIND can restore the exact step.
        checkpoints[call["id"]] = {
            "commit": commit,
            "messages": _json_safe(run["messages"]),
            "tool_calls": int(run.get("tool_calls") or 0),
            "step": int(run.get("step") or 0),
            "seq": int(seq),
        }

    async def _execute_tool(
        self,
        run_id: str,
        trace_id: str,
        call: dict,
        tool_specs: list[Any],
    ) -> ToolResult:
        ctx = ToolContext(
            run_id=run_id,
            step_id=call["id"],
            workspace_id=self._runs[run_id]["workspace_id"],
            trace_id=trace_id,
        )
        spec = self._find_spec(tool_specs, call["name"])
        if spec is not None and not bool(_get(spec, "idempotent", False)):
            # Non-idempotent specs are routed through the idempotency wrapper,
            # whether the caller supplied one or the runtime builds one around
            # the plain registry.
            wrapper = self._idempotency_wrapper()
            kwargs: dict[str, Any] = {
                "run_id": run_id,
                "step_id": call["id"],
                "tool_name": call["name"],
                "args": call["arguments"],
                "idempotent": False,
            }
            try:
                parameters = inspect.signature(wrapper.execute).parameters
            except (TypeError, ValueError):
                parameters = {}
            if "ctx" in parameters:
                kwargs["ctx"] = ctx
            if "force" in parameters:
                kwargs["force"] = bool(call.get("force", False))
            return await self._call(wrapper.execute, **kwargs)

        # Idempotent specs and tools without specs always execute directly.
        executor = self._direct_executor()
        return await self._call(
            executor,
            call["name"],
            call["arguments"],
            ctx,
        )

    def _is_tool_wrapper(self, tools) -> bool:
        executor = getattr(tools, "execute", None)
        if not callable(executor):
            return False
        try:
            parameters = inspect.signature(executor).parameters
        except (TypeError, ValueError):
            return False
        return "tool_name" in parameters and "run_id" in parameters

    def _direct_executor(self):
        if self._is_tool_wrapper(self.tools):
            registry = getattr(self.tools, "registry", None)
            executor = getattr(registry, "execute", None)
        else:
            executor = getattr(self.tools, "execute", None)
        if not callable(executor):
            raise HarnessError(
                "tool_executor_missing", "tools.execute is missing"
            )
        return executor

    def _idempotency_wrapper(self):
        if self._is_tool_wrapper(self.tools):
            return self.tools
        if self._idempotent_wrapper is None:
            self._idempotent_wrapper = IdempotentToolWrapper(
                self.tools, self.store
            )
        return self._idempotent_wrapper

    # -- helpers -----------------------------------------------------------

    async def _record_llm_response(
        self,
        run_id: str,
        run: dict[str, Any],
        step_id: str,
        response: LLMResponse,
    ) -> None:
        usage = response.usage or {}
        total = usage.get("total_tokens")
        if total is None:
            total = int(usage.get("input_tokens") or 0) + int(
                usage.get("output_tokens") or 0
            )
        run["total_tokens"] += int(total or 0)
        summary = []
        for call in response.tool_calls:
            if isinstance(call, dict):
                summary.append(
                    {
                        "id": call.get("id"),
                        "name": call.get("name"),
                        "arguments": call.get("arguments"),
                    }
                )
        await self._append(
            run_id,
            "LLM_RESPONSE",
            {
                "step_id": step_id,
                "usage": usage,
                "content": response.content,
                "tool_calls": summary,
                "model": response.model,
            },
        )
        reservation_id = run.pop("llm_reservation_id", None)
        released_id = run.pop("llm_released_reservation_id", None)
        if not reservation_id:
            # The reservation was released at interruption time.  Passing the
            # released id lets the guard treat this delayed response as an
            # idempotent no-op (no extra consumption, no other pops).
            reservation_id = released_id
        if self.budget is not None:
            if reservation_id:
                await self._call(
                    self.budget.record_llm_usage,
                    run_id,
                    usage,
                    reservation_id=reservation_id,
                )
            else:
                await self._call(self.budget.record_llm_usage, run_id, usage)
        # The response (and therefore the actual usage correction) is now
        # persisted; there is no outstanding reservation to release.
        run["llm_reserved"] = False

    async def _load_run(self, run_id: str) -> dict[str, Any]:
        """Return the live run, restoring it from the event stream if needed.

        Used by ``pause``/``cancel`` so they also work from a different
        runtime instance (for example a control plane after a restart).
        Unknown runs raise ``run_not_found`` instead of inventing state.
        """
        run = self._runs.get(run_id)
        if run is not None:
            return run
        replay = await self._replay_state(run_id)
        run = replay["run"]
        self._runs[run_id] = run
        self._statuses[run_id] = run["status"]
        return run

    async def _wait_child_dead(
        self, run_id: str, task: asyncio.Task | None
    ) -> tuple[bool, Any]:
        """Wait briefly for an already-cancelled child and return its result.

        ``asyncio.wait`` (not ``wait_for``) is deliberate: ``wait_for`` waits
        for the cancellation to complete, so a child that suppresses
        cancellation would block the cancel path forever.  A timeout is
        reported as a warning and the caller continues without the result.
        """
        if task is None:
            return True, None
        done, _pending = await asyncio.wait(
            {task}, timeout=_CANCEL_CHILD_TIMEOUT
        )
        if not done:
            logger.warning(
                "active child for run %s did not stop within %.1fs after "
                "cancellation",
                run_id,
                _CANCEL_CHILD_TIMEOUT,
            )
            return False, None
        try:
            return True, task.result()
        except asyncio.CancelledError:
            return True, None
        except Exception as exc:
            # A child that already failed must not abort the cancel path and
            # leave the run without its CANCEL/FAILED/RUN_FINISHED trail.
            logger.warning(
                "active child for run %s failed while being cancelled: %s",
                run_id,
                exc,
            )
            return False, None

    async def _release_sandbox(
        self, run_id: str, run: dict[str, Any]
    ) -> None:
        """Kill the run's sandbox process group; never touch the workspace.

        Cancellation is terminal before this runs, so a failed release only
        means an orphaned process group; it must not make ``cancel`` raise or
        delete the workspace/volume, but it is logged for operators.
        """
        killer = getattr(self.sandbox, "kill_process_group", None)
        if not callable(killer):
            return
        sandbox_id = self._sandbox_id(run)
        if not sandbox_id:
            return
        try:
            await self._call(killer, sandbox_id, None)
        except Exception as exc:
            logger.warning(
                "sandbox release failed for run %s on sandbox %s: %s",
                run_id,
                sandbox_id,
                exc,
            )

    @staticmethod
    def _sandbox_id(run: dict[str, Any]) -> str | None:
        """Resolve the sandbox id from the task payload or run config."""
        task = run.get("task") or {}
        value = task.get("sandbox_id") if isinstance(task, dict) else None
        if not value and isinstance(task, dict):
            sandbox = task.get("sandbox")
            if isinstance(sandbox, dict):
                value = sandbox.get("sandbox_id") or sandbox.get("id")
        if not value:
            config = run.get("config") or {}
            if isinstance(config, dict):
                value = config.get("sandbox_id")
            else:
                value = getattr(config, "sandbox_id", None)
        return str(value) if value else None

    async def _run_exists(self, run_id: str) -> bool:
        if run_id in self._runs:
            return True
        events = await self._call(self.store.load_events, run_id)
        if events:
            return True
        runs = await self._call(self.store.list_runs)
        return any(row.get("run_id") == run_id for row in runs)

    @staticmethod
    def _resolve_workspace_id(
        task_payload: dict, config: RuntimeConfig, run_id: str
    ) -> str:
        workspace_id = task_payload.get("workspace_id")
        workspace = task_payload.get("workspace")
        if not workspace_id and isinstance(workspace, dict):
            workspace_id = workspace.get("id") or workspace.get("workspace_id")
        if not workspace_id:
            workspace_id = getattr(config, "workspace_id", None)
        if not workspace_id and isinstance(config, dict):
            workspace_id = config.get("workspace_id")
        return str(workspace_id or run_id)

    @staticmethod
    def _find_spec(tool_specs: list[Any], name: str) -> Any:
        for spec in tool_specs:
            spec_name = _get(spec, "name")
            if spec_name == name:
                return spec
        return None

    @staticmethod
    def _normalise_tool_calls(
        run_id: str,
        run: dict[str, Any],
        tool_calls: list[dict],
        completed_results: dict[str, dict] | None = None,
    ) -> list[dict]:
        calls: list[dict] = []
        base = int(run.get("tool_calls", 0))
        used: set[str] = run.setdefault("used_step_ids", set())
        completed = completed_results or {}
        for index, call in enumerate(tool_calls):
            if not isinstance(call, dict):
                raise HarnessError("invalid_tool_call", "tool call is not an object")
            name = call.get("name")
            if not isinstance(name, str) or not name:
                raise HarnessError("invalid_tool_call", "tool call has no name")
            args = call.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError as exc:
                    raise HarnessError(
                        "invalid_tool_arguments", "tool arguments are not JSON"
                    ) from exc
            if not isinstance(args, dict):
                raise HarnessError(
                    "invalid_tool_arguments", "tool arguments must be an object"
                )
            candidate = call.get("id")
            if not isinstance(candidate, str) or not candidate:
                candidate = f"{run_id}:{base + index + 1}"
            step_id = candidate
            if step_id in completed:
                # A resumed LLM may re-issue a step whose result is already in
                # the event stream.  Keep the id so the loop can record a
                # replay instead of executing the side effect again.
                calls.append(
                    {
                        "id": step_id,
                        "name": name,
                        "arguments": args,
                        "replayed": True,
                    }
                )
                used.add(step_id)
                continue
            # Crash-recovery approvals are matched on the original id before
            # any ``#1`` suffixing: a blocked/retried/skipped id must never be
            # rewritten into a new step that silently re-executes the tool.
            retry_ids = run.get("approval_retry_step_ids")
            if isinstance(retry_ids, set) and candidate in retry_ids:
                retry_ids.discard(candidate)
                used.add(candidate)
                calls.append(
                    {
                        "id": candidate,
                        "name": name,
                        "arguments": args,
                        "retry": True,
                        # A retry is an explicit human decision; bypass the
                        # stale idempotency record that named this step.
                        "force": True,
                    }
                )
                continue
            skipped_ids = run.get("approval_skipped_step_ids")
            if isinstance(skipped_ids, set) and candidate in skipped_ids:
                skipped_ids.discard(candidate)
                used.add(candidate)
                calls.append(
                    {
                        "id": candidate,
                        "name": name,
                        "arguments": args,
                        "skipped": True,
                    }
                )
                continue
            unresolved_ids = run.get("unresolved_tool_ids")
            consumed_ids = run.get("retry_consumed_step_ids")
            if (
                isinstance(unresolved_ids, set) and candidate in unresolved_ids
            ) or (
                isinstance(consumed_ids, set) and candidate in consumed_ids
            ):
                used.add(candidate)
                calls.append(
                    {
                        "id": candidate,
                        "name": name,
                        "arguments": args,
                        "blocked": True,
                    }
                )
                continue
            suffix = 1
            while step_id in used:
                step_id = f"{candidate}#{suffix}"
                suffix += 1
            used.add(step_id)
            entry: dict[str, Any] = {
                "id": step_id,
                "name": name,
                "arguments": args,
            }
            # Additive Task 5 seam: an explicitly forced retry is carried to
            # the idempotency wrapper instead of being silently dropped.
            forced = call.get("force") is True
            force_ids = run.get("rewind_force_step_ids")
            if isinstance(force_ids, set) and step_id in force_ids:
                # REWIND rolled this step back; its old idempotency record no
                # longer describes the workspace, so execute it again.
                force_ids.discard(step_id)
                forced = True
            if forced:
                entry["force"] = True
            calls.append(entry)
        return calls

    @staticmethod
    def _tool_content(result: ToolResult) -> str:
        data = _get(result, "data")
        if isinstance(data, str):
            return data
        if data is not None:
            return _canonical_json(data)
        error = _get(result, "error")
        if error is not None:
            return _canonical_json(error)
        error_code = _get(result, "error_code")
        return "" if error_code is None else str(error_code)

    @staticmethod
    def _tool_content_from_payload(payload: dict) -> str:
        result = payload.get("result")
        if isinstance(result, str):
            return result
        if result is not None:
            return _canonical_json(result)
        error = payload.get("error")
        if error is not None:
            return _canonical_json(error)
        error_code = payload.get("error_code")
        return "" if error_code is None else str(error_code)


    async def _call(self, fn, *args, **kwargs):
        """Await async seams; run sync seams in a worker thread."""
        if inspect.iscoroutinefunction(fn):
            return await fn(*args, **kwargs)
        value = await asyncio.to_thread(fn, *args, **kwargs)
        if inspect.isawaitable(value):
            return await value
        return value

    # -- trace annotation (spec §9.1/§9.3) --------------------------------

    async def _workspace_head(self) -> str | None:
        """Best-effort HEAD lookup; annotation must never fail the run."""
        head = getattr(self.workspace, "current_head", None)
        if not callable(head):
            return None
        try:
            value = await self._call(head)
        except Exception as exc:
            logger.warning(
                "trace annotation: workspace.current_head failed: %s", exc
            )
            return None
        return value if isinstance(value, str) and value else None

    def _annotate_llm_span(self, handle, response: LLMResponse) -> None:
        """Attach the recorded response to an LLM_CALL span (never raises)."""
        if handle is None:
            return
        try:
            handle.output = _json_safe(
                {
                    "content": response.content,
                    "tool_calls": response.tool_calls,
                    "usage": response.usage,
                    "model": response.model,
                    "raw": response.raw,
                }
            )
            usage = response.usage or None
            handle.token_usage = _json_safe(usage) if usage else None
        except Exception as exc:
            logger.warning(
                "trace annotation: llm span output failed: %s", exc
            )

    def _annotate_llm_interrupted(self, handle) -> None:
        """Mark an interrupted LLM attempt so replay skips it (never raises)."""
        if handle is None:
            return
        try:
            handle.status = "cancelled"
            handle.output = {"interrupted": True}
        except Exception as exc:
            logger.warning(
                "trace annotation: llm interrupted marker failed: %s", exc
            )

    def _annotate_tool_outcome(
        self,
        handle,
        call: dict,
        *,
        status: str,
        output: dict,
        commit_before: str | None,
        commit_after: str | None,
    ) -> None:
        """Annotate a non-replayable attempt (interrupted or raised)."""
        if handle is None:
            return
        try:
            attributes = dict(getattr(handle, "attributes", None) or {})
            attributes.update(
                {
                    "step_id": call.get("id"),
                    "args_hash": _args_hash(call.get("arguments")),
                }
            )
            handle.attributes = attributes
            handle.status = status
            handle.output = _json_safe(output)
            handle.workspace_commit_before = commit_before
            handle.workspace_commit_after = commit_after
        except Exception as exc:
            logger.warning(
                "trace annotation: tool outcome failed: %s", exc
            )

    def _annotate_tool_span(
        self,
        handle,
        call: dict,
        result: Any,
        *,
        commit_before: str | None,
        commit_after: str | None,
    ) -> None:
        """Attach the tool identity/output/commits to a TOOL_EXEC span."""
        if handle is None:
            return
        try:
            if isinstance(result, ToolResult):
                output = _json_safe(result.model_dump(mode="json"))
            else:
                output = _json_safe(result)
            attributes = dict(getattr(handle, "attributes", None) or {})
            attributes.update(
                {
                    "step_id": call.get("id"),
                    "args_hash": _args_hash(call.get("arguments")),
                }
            )
            handle.attributes = attributes
            handle.output = output
            handle.workspace_commit_before = commit_before
            handle.workspace_commit_after = commit_after
        except Exception as exc:
            logger.warning(
                "trace annotation: tool span output failed: %s", exc
            )

    @asynccontextmanager
    async def _span(
        self,
        trace_id: str,
        span_type: str,
        name: str,
        *,
        input: dict | None = None,
        parent_span_id: str | None = None,
    ):
        if self.tracer is None:
            yield None
            return
        has_trace = getattr(self.tracer, "has_trace", None)
        if callable(has_trace):
            try:
                trace_open = bool(has_trace(trace_id))
            except Exception as exc:
                logger.warning(
                    "trace_recorder_error: has_trace failed for trace %s: %s",
                    trace_id,
                    exc,
                )
                trace_open = False
            if not trace_open:
                logger.warning(
                    "trace_recorder_error: trace %s is not open; span %s skipped",
                    trace_id,
                    name,
                )
                yield None
                return

        try:
            manager = self.tracer.span(
                trace_id,
                span_type,
                name,
                parent_span_id=parent_span_id,
                input=input,
            )
            if inspect.isawaitable(manager):
                manager = await manager
            handle = await manager.__aenter__()
        except (KeyError, RuntimeError) as exc:
            logger.warning(
                "trace_recorder_error: recorder rejected span %s for trace %s: %s",
                name,
                trace_id,
                exc,
            )
            yield None
            return
        except Exception as exc:
            logger.warning(
                "trace_recorder_error: recorder span entry failed for %s: %s",
                trace_id,
                exc,
            )
            yield None
            return

        body_error: BaseException | None = None
        try:
            yield handle
        except BaseException as exc:
            body_error = exc
            raise
        finally:
            try:
                if body_error is None:
                    await manager.__aexit__(None, None, None)
                else:
                    await manager.__aexit__(
                        type(body_error),
                        body_error,
                        body_error.__traceback__,
                    )
            except asyncio.CancelledError:
                # Preserve the caller's original cancellation.  A recorder
                # exit cancellation must not replace a body error.
                if body_error is None:
                    raise
            except Exception as exc:
                logger.warning(
                    "trace_recorder_error: recorder span exit failed for %s: %s",
                    trace_id,
                    exc,
                )

    def _result(
        self,
        run_id: str,
        trace_id: str,
        status: RunState,
        started: datetime,
        *,
        final_output: str | None = None,
        error_code: str | None = None,
    ) -> RunResult:
        run = self._runs[run_id]
        return RunResult(
            run_id=run_id,
            trace_id=trace_id,
            status=status,
            final_output=final_output,
            error_code=error_code,
            tool_calls=int(run["tool_calls"]),
            total_tokens=int(run["total_tokens"]),
            started_at=started,
            finished_at=_utc_now() if status in _TERMINAL_STATES else None,
        )

    async def _fail(
        self,
        run_id: str,
        trace_id: str,
        started: datetime,
        exc: Exception,
    ) -> RunResult:
        code = getattr(exc, "code", None)
        if not isinstance(code, str) or not code:
            code = "runtime_error"
        await self._release_pending_llm(run_id)
        run = self._runs.get(run_id)
        if run is not None and run["status"] in _TERMINAL_STATES:
            # Never append a second RUN_FINISHED after a terminal state, and
            # never let a late run_terminal guard overwrite the persisted
            # outcome.  A concurrent cancel has already written
            # RUN_FINISHED(error_code="cancelled").
            if run["status"] == RunState.COMPLETED:
                error_code = None
            else:
                terminal_code = run.get("terminal_error_code")
                control = self._controls.get(run_id)
                if not isinstance(terminal_code, str) or not terminal_code:
                    terminal_code = (
                        "cancelled"
                        if control is not None and control.cancel
                        else code
                    )
                error_code = terminal_code
            return self._result(
                run_id,
                trace_id,
                run["status"],
                started,
                error_code=error_code,
            )
        if (
            code in _SUSPENSION_CODES
            and run is not None
            and not run.get("finished")
        ):
            # budget_exceeded / loop_detected are graceful suspensions, never
            # technical failures: park the run for human approval and keep the
            # workspace exactly as it is.
            await self._suspend_for_budget(run_id, exc)
            control = self._controls.get(run_id)
            if control is not None and control.cancel:
                # A concurrent cancel is already queued on the run lock.  Its
                # persisted outcome is FAILED(cancelled); never report a
                # fabricated WAITING_APPROVAL to the caller.
                return self._result(
                    run_id,
                    trace_id,
                    RunState.FAILED,
                    started,
                    error_code="cancelled",
                )
            status = run["status"]
            if status == RunState.WAITING_APPROVAL:
                result_code = code
            elif status == RunState.COMPLETED:
                result_code = None
            else:
                # A concurrent cancel/finish won the race while the suspension
                # lock was held; return the persisted outcome, not a fabricated
                # WAITING_APPROVAL.
                result_code = run.get("terminal_error_code") or code
            return self._result(
                run_id,
                trace_id,
                status,
                started,
                error_code=result_code,
            )
        if run is not None:
            try:
                await self._transition(run_id, RunState.FAILED)
                await self._finish(
                    run_id,
                    RunState.FAILED,
                    error_code=code,
                    error_type=type(exc).__name__,
                )
            except Exception:
                # A failing store must not turn a runtime error into a crash.
                pass
        return self._result(
            run_id,
            trace_id,
            RunState.FAILED,
            started,
            error_code=code,
        )


__all__ = ["HarnessRuntime"]
