"""Budget accounting and loop detection (spec §8.5).

``BudgetGuard`` is the runtime's policy seam for three hard limits:

* token budget - every LLM call reserves ``reserve_tokens_per_llm`` before the
  call and is corrected to the actual ``usage`` afterwards (refund/supplement);
* wall-clock budget - measured from guard start with an injectable clock;
* tool-call budget - a hard count checked before a tool executes.

It also detects repeated tool calls: when the most recent consecutive calls all
target the same tool and their canonical-JSON arguments are at least
``similarity_threshold`` similar, the *next* call is refused with
``loop_detected``.  The guard only raises; the runtime decides how to suspend.

All public methods are thread-safe because ``HarnessRuntime`` invokes sync seams
through ``asyncio.to_thread``.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Callable

from pydantic import BaseModel

from .models import HarnessError

__all__ = ["BudgetConfig", "BudgetGuard"]


class BudgetConfig(BaseModel):
    """Hard caps for one run (spec §8.5)."""

    max_tokens: int = 60_000
    max_wall_time_sec: float = 300.0
    max_tool_calls: int = 50
    max_consecutive_same_tool: int = 3
    similarity_threshold: float = 0.90
    reserve_tokens_per_llm: int = 4_096


@dataclass
class _RunBudget:
    """Mutable per-run accounting; guarded by ``BudgetGuard._lock``."""

    consumed_tokens: int = 0
    reserved_tokens: int = 0
    reservations: list[int] = field(default_factory=list)
    tool_calls: int = 0
    history: list[tuple[str, str]] = field(default_factory=list)
    # Clock-domain timestamp for this run's wall-clock start.
    started_at: float | None = None


def _canonical_args(args: object) -> str:
    """Canonical, deterministic JSON used for similarity comparison."""
    try:
        return json.dumps(
            args,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError):
        return str(args)


def _usage_tokens(usage: dict | None) -> int:
    usage = usage or {}
    total = usage.get("total_tokens")
    if total is None:
        total = int(usage.get("input_tokens") or 0) + int(
            usage.get("output_tokens") or 0
        )
    return max(0, int(total or 0))


class BudgetGuard:
    """Enforce token, wall-clock, tool-count and repetition budgets.

    The run id is part of every call so one guard can account for several runs.
    Each run owns its wall-clock start (``start_run``) so a reused guard/runtime
    never charges one run for another run's elapsed time.  The guard is
    thread-safe because ``HarnessRuntime`` invokes sync seams through
    ``asyncio.to_thread``.
    """

    def __init__(
        self,
        config: BudgetConfig,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.clock = clock
        self.started = float(clock())
        self._lock = threading.RLock()
        self._runs: dict[str, _RunBudget] = {}

    # -- run lifecycle -----------------------------------------------------

    def start_run(
        self, run_id: str, started_at: float | None = None
    ) -> float:
        """Record this run's wall-clock start and return it.

        ``started_at`` is in the guard clock's domain.  The runtime persists
        the returned value and passes it back through ``restore`` so the
        original run start survives a fresh-runtime resume.
        """
        with self._lock:
            state = self._state(run_id)
            state.started_at = (
                float(started_at)
                if started_at is not None
                else float(self.clock())
            )
            return state.started_at

    def restore(
        self,
        run_id: str,
        *,
        consumed_tokens: int = 0,
        tool_calls: int = 0,
        started_at: float | None = None,
    ) -> None:
        """Rehydrate hard-cap counters from persisted runtime state.

        Outstanding reservations are never persisted as live state: an
        abandoned reservation is released before the suspension snapshot, and a
        crash mid-reservation must not keep headroom hostage.  The loop-history
        window restarts because it is observation state, not a hard cap.
        """
        with self._lock:
            state = self._state(run_id)
            state.consumed_tokens = max(0, int(consumed_tokens))
            state.tool_calls = max(0, int(tool_calls))
            state.reserved_tokens = 0
            state.reservations.clear()
            state.history.clear()
            if started_at is not None:
                state.started_at = float(started_at)
            elif state.started_at is None:
                state.started_at = float(self.started)

    def release_llm(self, run_id: str) -> int:
        """Release one outstanding LLM reservation.

        Used when an LLM call is abandoned (pause/cancel/error) after
        ``check_llm`` reserved headroom but before ``record_llm_usage``.
        Returns the number of tokens released; a no-op returns 0.
        """
        with self._lock:
            state = self._state(run_id)
            if not state.reservations:
                return 0
            released = state.reservations.pop(0)
            state.reserved_tokens = max(0, state.reserved_tokens - released)
            return released

    # -- LLM budget --------------------------------------------------------

    def check_llm(self, run_id: str, estimated_tokens: int = 0) -> None:
        """Reserve one LLM slot before calling the model.

        ``estimated_tokens`` is advisory: the spec's admission unit is
        ``reserve_tokens_per_llm``.  The reservation is atomically added so the
        next check cannot double-spend the same headroom.
        """
        with self._lock:
            state = self._state(run_id)
            self._check_wall_clock(run_id)
            reserve = max(0, int(self.config.reserve_tokens_per_llm))
            if (
                state.consumed_tokens + state.reserved_tokens + reserve
                > int(self.config.max_tokens)
            ):
                raise HarnessError(
                    "budget_exceeded",
                    "token budget exceeded",
                    detail={
                        "budget": "tokens",
                        "run_id": run_id,
                        "estimated_tokens": int(estimated_tokens or 0),
                        "consumed": state.consumed_tokens,
                        "reserved": state.reserved_tokens,
                        "max_tokens": int(self.config.max_tokens),
                    },
                )
            state.reserved_tokens += reserve
            state.reservations.append(reserve)

    def record_llm_usage(self, run_id: str, usage: dict) -> None:
        """Correct a reservation with the model's actual usage.

        The oldest outstanding reservation is released; the actual token count
        is then consumed.  Actual < reservation refunds headroom, actual >
        reservation supplements it.  A call without an outstanding reservation
        is treated as a pure supplement, so a late/duplicate usage report can
        never corrupt the accounting.
        """
        actual = _usage_tokens(usage)
        with self._lock:
            state = self._state(run_id)
            if state.reservations:
                released = state.reservations.pop(0)
                state.reserved_tokens = max(
                    0, state.reserved_tokens - released
                )
            state.consumed_tokens += actual

    # -- tool budget and loop guard ---------------------------------------

    def check_tool(self, run_id: str, tool_name: str, args: dict) -> None:
        """Admit one tool call or raise before any side effect happens.

        The repetition check looks at the calls already admitted.  After three
        consecutive similar calls to the same tool the *fourth* call is
        refused, so the blocked call never executes and never enters history.
        """
        canonical = _canonical_args(args)
        with self._lock:
            state = self._state(run_id)
            self._check_wall_clock(run_id)
            if self._is_loop(state, tool_name):
                raise HarnessError(
                    "loop_detected",
                    "similar tool calls detected",
                    detail={
                        "run_id": run_id,
                        "tool": tool_name,
                        "consecutive": int(
                            self.config.max_consecutive_same_tool
                        ),
                        "similarity_threshold": float(
                            self.config.similarity_threshold
                        ),
                    },
                )
            if state.tool_calls + 1 > int(self.config.max_tool_calls):
                raise HarnessError(
                    "budget_exceeded",
                    "tool call budget exceeded",
                    detail={
                        "budget": "tool_calls",
                        "run_id": run_id,
                        "tool_calls": state.tool_calls,
                        "max_tool_calls": int(self.config.max_tool_calls),
                    },
                )
            state.tool_calls += 1
            state.history.append((tool_name, canonical))

    # -- introspection -----------------------------------------------------

    def snapshot(self, run_id: str) -> dict:
        """Expose consumed/reserved/remaining budget for ``run_id``."""
        with self._lock:
            return self._snapshot_locked(run_id, self._state(run_id))

    # -- internals ---------------------------------------------------------

    def _state(self, run_id: str) -> _RunBudget:
        state = self._runs.get(run_id)
        if state is None:
            # Direct guard callers that never call start_run keep the old
            # guard-construction wall-clock origin.
            state = _RunBudget(started_at=self.started)
            self._runs[run_id] = state
        return state

    def _elapsed(self, run_id: str) -> float:
        state = self._state(run_id)
        start = state.started_at if state.started_at is not None else self.started
        return max(0.0, float(self.clock()) - float(start))

    def _check_wall_clock(self, run_id: str) -> None:
        elapsed = self._elapsed(run_id)
        if elapsed > float(self.config.max_wall_time_sec):
            raise HarnessError(
                "budget_exceeded",
                "wall clock budget exceeded",
                detail={
                    "budget": "wall_clock",
                    "run_id": run_id,
                    "elapsed_sec": elapsed,
                    "max_wall_time_sec": float(
                        self.config.max_wall_time_sec
                    ),
                },
            )

    def _is_loop(self, state: _RunBudget, tool_name: str) -> bool:
        threshold = int(self.config.max_consecutive_same_tool)
        if threshold <= 0 or not state.history:
            return False

        # Walk back over the most recent consecutive calls to this tool.  The
        # spec evaluates the calls already made, so the *next* same-tool call
        # is the one refused.
        block: list[str] = []
        for name, canonical in reversed(state.history):
            if name != tool_name:
                break
            block.append(canonical)
            if len(block) == threshold:
                break
        if len(block) < threshold:
            return False

        first = block[0]
        ratio_threshold = float(self.config.similarity_threshold)
        return all(
            SequenceMatcher(None, first, other).ratio() >= ratio_threshold
            for other in block[1:]
        )

    def _snapshot_locked(self, run_id: str, state: _RunBudget) -> dict:
        max_tokens = int(self.config.max_tokens)
        remaining = max(
            0, max_tokens - state.consumed_tokens - state.reserved_tokens
        )
        max_tool_calls = int(self.config.max_tool_calls)
        elapsed = self._elapsed(run_id)
        return {
            "run_id": run_id,
            "consumed": state.consumed_tokens,
            "reserved": state.reserved_tokens,
            "remaining": remaining,
            "max_tokens": max_tokens,
            "tool_calls": state.tool_calls,
            "tool_calls_remaining": max(0, max_tool_calls - state.tool_calls),
            "max_tool_calls": max_tool_calls,
            "started_at": state.started_at,
            "elapsed_sec": elapsed,
            "wall_time_remaining": max(
                0.0, float(self.config.max_wall_time_sec) - elapsed
            ),
            "max_wall_time_sec": float(self.config.max_wall_time_sec),
        }
