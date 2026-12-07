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

import hashlib
import inspect
import json
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field

from .models import HarnessError

__all__ = [
    "BudgetConfig",
    "BudgetGuard",
    "CompactResult",
    "ContextCompactor",
]

logger = logging.getLogger(__name__)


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
    """Mutable per-run accounting; guarded by ``BudgetGuard._lock``.

    ``reservations`` is the single source of truth for outstanding LLM
    headroom: ``reservation_id -> reserved tokens``.  ``reserved_tokens`` is
    derived from it so the counter and the id set can never diverge.
    """

    consumed_tokens: int = 0
    reservations: dict[str, int] = field(default_factory=dict)
    tool_calls: int = 0
    history: list[tuple[str, str]] = field(default_factory=list)
    # Clock-domain timestamp for this run's wall-clock start.
    started_at: float | None = None

    @property
    def reserved_tokens(self) -> int:
        return sum(self.reservations.values())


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
            state.reservations.clear()
            state.history.clear()
            if started_at is not None:
                state.started_at = float(started_at)
            elif state.started_at is None:
                state.started_at = float(self.started)

    def release_llm(
        self, run_id: str, reservation_id: str | None = None
    ) -> int:
        """Release one outstanding LLM reservation and return its token count.

        Used when an LLM call is abandoned (pause/cancel/error) after
        ``check_llm`` reserved headroom but before ``record_llm_usage``.
        Releasing a specific id is idempotent: a delayed duplicate returns 0
        and never touches another reservation.  Without an id the oldest
        outstanding reservation is released (backward-compatible callers).
        """
        with self._lock:
            state = self._state(run_id)
            if reservation_id is not None:
                return int(state.reservations.pop(reservation_id, 0))
            if not state.reservations:
                return 0
            oldest = next(iter(state.reservations))
            return int(state.reservations.pop(oldest))

    # -- LLM budget --------------------------------------------------------

    def check_llm(
        self,
        run_id: str,
        estimated_tokens: int = 0,
        reservation_id: str | None = None,
    ) -> str:
        """Reserve one LLM slot before calling the model and return its id.

        ``estimated_tokens`` is advisory: the spec's admission unit is
        ``reserve_tokens_per_llm``.  The reservation is atomically added so the
        next check cannot double-spend the same headroom.  The returned
        reservation id is the only handle ``release_llm`` /
        ``record_llm_usage`` need; callers that ignore it keep working.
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
            rid = str(reservation_id) if reservation_id else uuid.uuid4().hex
            while rid in state.reservations:
                rid = uuid.uuid4().hex
            state.reservations[rid] = reserve
            return rid

    def record_llm_usage(
        self,
        run_id: str,
        usage: dict,
        reservation_id: str | None = None,
    ) -> None:
        """Correct a reservation with the model's actual usage.

        With a ``reservation_id`` the matching reservation is released and the
        actual token count consumed.  An id that is already gone (a delayed or
        duplicate response after an interrupt released it) is a no-op: it
        neither consumes tokens nor pops somebody else's reservation.  Without
        an id the oldest outstanding reservation is released (legacy callers),
        and usage without any reservation is a pure supplement.
        """
        actual = _usage_tokens(usage)
        with self._lock:
            state = self._state(run_id)
            if reservation_id is not None:
                if reservation_id not in state.reservations:
                    return
                state.reservations.pop(reservation_id, None)
            elif state.reservations:
                oldest = next(iter(state.reservations))
                state.reservations.pop(oldest)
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


# -- context compaction (spec §8.6) ----------------------------------------

# Deterministic, implementation-independent token estimate: four characters of
# message content per token.  This deliberately avoids tiktoken (whose counts
# depend on an installed model encoding) so a compaction decision can be
# replayed on another machine.
_CHARS_PER_TOKEN = 4

# A middle tool output longer than the head + tail window is summarized (when a
# summarizer is supplied) or deterministically truncated.  The limits are byte
# based per §8.6.
_HEAD_BYTES = 2 * 1024
_TAIL_BYTES = 2 * 1024
_LONG_OUTPUT_BYTES = _HEAD_BYTES + _TAIL_BYTES

_SAFE_COMPONENT_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _content_text(value: Any) -> str:
    """Return a message's content as text without inventing content."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError):
        return str(value)


def _estimate_tokens(messages: list[dict]) -> int:
    """Estimate tokens as ``sum(len(content)) // 4`` (documented above)."""
    chars = sum(
        len(_content_text(message.get("content")))
        for message in messages
        if isinstance(message, dict)
    )
    return chars // _CHARS_PER_TOKEN


def _safe_component(value: Any, fallback: str) -> str:
    """Make one path component safe and deterministic.

    Run/step/span ids may contain ``:``, ``/`` or ``..``.  Unsafe runs are
    replaced with ``_`` and the result may never escape ``log_dir``.  Long ids
    keep a stable readable prefix plus a deterministic digest.
    """
    text = _SAFE_COMPONENT_RE.sub("_", str(value or "")).strip("._-")
    if not text:
        return fallback
    if len(text) > 120:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
        text = f"{text[:100]}-{digest}"
    return text


def _message_span_id(run_id: str, index: int, message: dict) -> str:
    """Resolve a deterministic span id for a message.

    Explicit ``span_id``/``id`` wins.  Tool results use their ``tool_call_id``
    (the runtime's step id).  Everything else falls back to the message index,
    so two runs over the same message list produce the same ids.
    """
    explicit = message.get("span_id") or message.get("id")
    if isinstance(explicit, str) and explicit:
        return explicit
    if message.get("role") == "tool":
        tool_call_id = message.get("tool_call_id")
        if isinstance(tool_call_id, str) and tool_call_id:
            return tool_call_id
    return f"{run_id}:msg-{index:04d}"


def _message_step_id(span_id: str, message: dict) -> str:
    """Resolve the step id used in the raw log file name."""
    explicit = message.get("step_id") or message.get("tool_call_id")
    if isinstance(explicit, str) and explicit:
        return explicit
    if message.get("role") == "assistant":
        calls = message.get("tool_calls")
        if isinstance(calls, list) and len(calls) == 1:
            call = calls[0]
            if isinstance(call, dict):
                call_id = call.get("id")
                if isinstance(call_id, str) and call_id:
                    return call_id
    return span_id


def _truncate_output(content: str) -> tuple[str, int]:
    """Return a head/tail snippet and the actual number of dropped bytes.

    Slicing UTF-8 bytes can split a multi-byte character.  ``decode(...,
    "ignore")`` drops only the partial character at each cut, so the marker
    counts ``len(raw) - len(head.encode()) - len(tail.encode())`` rather than
    blindly assuming 4096 bytes were kept.
    """
    raw = content.encode("utf-8")
    head = raw[:_HEAD_BYTES].decode("utf-8", "ignore")
    tail = raw[-_TAIL_BYTES:].decode("utf-8", "ignore")
    kept = len(head.encode("utf-8")) + len(tail.encode("utf-8"))
    removed = max(0, len(raw) - kept)
    body = f"{head}\n...[truncated {removed} bytes]...\n{tail}"
    return body, removed


class CompactResult(BaseModel):
    """Outcome of one compaction pass (spec §8.6).

    ``summary_span_ids`` names the original tool outputs that were compressed
    into the summary; ``dropped_span_ids`` names the messages removed from the
    live context.  Raw logs for compressed tool outputs keep their full text.
    """

    model_config = ConfigDict(extra="forbid")

    tokens_before: int
    tokens_after: int
    messages: list[dict]
    dropped_span_ids: list[str] = Field(default_factory=list)
    summary_span_ids: list[str] = Field(default_factory=list)


class ContextCompactor:
    """Keep the system prompt and recent turns, compressing older context.

    Compaction only runs when the deterministic token estimate exceeds
    ``context_window_tokens * watermark``.  Otherwise the caller's exact message
    list object is returned unchanged and both token counts are equal.

    Retention is the leading system prompt, the last ``keep_last_turns`` turns
    and the current assistant-tool-call turn (including its tool results).
    Everything between them is replaced by one system summary message.  Long
    middle tool outputs are summarized by the optional ``summarizer`` (an
    ``LLMProtocol``-shaped object) or deterministically truncated to a 2 KiB
    head, a 2 KiB tail and a ``...[truncated N bytes]`` marker.  Every middle
    tool output is written verbatim (UTF-8 bytes, no newline translation) under
    ``<log_dir>/<run_id>/<step_id>-<span_id>.log`` first; summaries reference
    the raw file and line 1.  A summarizer is only shown existing content and
    never asked to invent a tool result.

    A summary that does not make the deterministic estimate strictly smaller is
    discarded and the original message list is returned unchanged.  The
    deterministic fallback re-embeds dropped user/assistant text (including the
    original task goal), so text is never reduced to a generic header alone.

    Summarizer token usage is outside ``ContextCompactor``'s ownership: it has
    no ``BudgetGuard``.  The runtime owns admission/reservation for the primary
    LLM call; a budget-aware summarizer is deferred to a later integration task.
    """

    def __init__(
        self,
        *,
        log_dir,
        context_window_tokens: int = 32_000,
        watermark: float = 0.75,
        keep_last_turns: int = 6,
        summarizer=None,
    ) -> None:
        self.log_dir = Path(log_dir)
        self.context_window_tokens = int(context_window_tokens)
        self.watermark = float(watermark)
        self.limit = int(self.context_window_tokens * self.watermark)
        self.keep_last_turns = max(0, int(keep_last_turns))
        self.summarizer = summarizer

    async def compact(
        self, run_id: str, messages: list[dict]
    ) -> CompactResult:
        """Return the compacted message list and the drops/summaries made."""
        before = _estimate_tokens(messages)
        if before <= self.limit:
            # Preserve object identity: callers can cheaply detect a no-op.
            return CompactResult.model_construct(
                tokens_before=before,
                tokens_after=before,
                messages=messages,
                dropped_span_ids=[],
                summary_span_ids=[],
            )

        prefix_end = 0
        while (
            prefix_end < len(messages)
            and isinstance(messages[prefix_end], dict)
            and messages[prefix_end].get("role") == "system"
        ):
            prefix_end += 1
        prefix = list(messages[:prefix_end])
        core = list(messages[prefix_end:])
        groups = self._groups(core)
        if not groups:
            return self._no_op(before, messages)

        retained = set(
            range(max(0, len(groups) - self.keep_last_turns), len(groups))
        )
        current = self._current_tool_group(core, groups)
        if current is not None:
            retained.add(current)

        middle: set[int] = set()
        for group_index, group in enumerate(groups):
            if group_index not in retained:
                middle.update(group)
        if not middle:
            return self._no_op(before, messages)

        first_middle = min(middle)
        dropped: list[str] = []
        summarized: list[str] = []
        parts: list[str] = []
        refs: list[str] = []
        for local_index in sorted(middle):
            message = core[local_index]
            global_index = prefix_end + local_index
            span_id = _message_span_id(run_id, global_index, message)
            content = _content_text(message.get("content"))
            log_ref: str | None = None
            if message.get("role") == "tool":
                log_ref = self._write_raw_log(
                    run_id, message, span_id, content, global_index
                )
            if (
                message.get("role") == "tool"
                and len(content.encode("utf-8")) > _LONG_OUTPUT_BYTES
            ):
                assert log_ref is not None
                block, _ = _truncate_output(content)
                parts.append(
                    f"[tool output {span_id}; raw:{log_ref}]\n{block}"
                )
                summarized.append(span_id)
                refs.append(log_ref)
            elif message.get("role") in {"user", "assistant"} and content:
                # Deterministic compaction must not silently lose instructions
                # or reasoning: re-embed dropped user/assistant text verbatim.
                parts.append(f"[{message.get('role')} {span_id}]\n{content}")
                dropped.append(span_id)
            else:
                dropped.append(span_id)

        summary_text = None
        if self.summarizer is not None:
            summary_text = await self._summarize(
                run_id,
                core,
                middle,
                prefix_end,
                first_middle,
            )
        if summary_text:
            summary = "[context summary of existing messages]\n" + summary_text
            if refs:
                summary += "\nRaw logs: " + ", ".join(refs)
        else:
            summary = (
                "[context compacted: dropped "
                f"{len(dropped)} messages, summarized "
                f"{len(summarized)} tool outputs]"
            )
            if parts:
                summary += "\n" + "\n\n".join(parts)

        compacted: list[dict] = list(prefix)
        inserted = False
        for local_index, message in enumerate(core):
            if local_index in middle:
                if not inserted:
                    compacted.append({"role": "system", "content": summary})
                    inserted = True
                continue
            compacted.append(message)

        after = _estimate_tokens(compacted)
        if after >= before:
            # Compaction must never increase the context or replace live text
            # with overhead.  Keep the exact original list in that case.
            return self._no_op(before, messages)

        return CompactResult(
            tokens_before=before,
            tokens_after=after,
            messages=compacted,
            dropped_span_ids=dropped,
            summary_span_ids=summarized,
        )

    # -- internals ---------------------------------------------------------

    @staticmethod
    def _no_op(before: int, messages: list[dict]) -> CompactResult:
        return CompactResult.model_construct(
            tokens_before=before,
            tokens_after=before,
            messages=messages,
            dropped_span_ids=[],
            summary_span_ids=[],
        )

    @staticmethod
    def _groups(core: list[dict]) -> list[list[int]]:
        """Group each assistant turn with the tool results that follow it.

        A standalone tool message (one without a preceding assistant turn) is
        its own turn.  This keeps ``keep_last_turns`` meaningful for synthetic
        message lists as well as the runtime's assistant/tool history.
        """
        groups: list[list[int]] = []
        for index, message in enumerate(core):
            role = message.get("role") if isinstance(message, dict) else None
            if role == "tool" and groups:
                first = core[groups[-1][0]]
                if first.get("role") == "assistant":
                    groups[-1].append(index)
                    continue
            groups.append([index])
        return groups

    @staticmethod
    def _current_tool_group(
        core: list[dict], groups: list[list[int]]
    ) -> int | None:
        """Find the newest assistant turn that issued tool calls."""
        for group_index in range(len(groups) - 1, -1, -1):
            for message_index in groups[group_index]:
                message = core[message_index]
                if message.get("role") != "assistant":
                    continue
                calls = message.get("tool_calls")
                if isinstance(calls, list) and calls:
                    return group_index
        return None

    def _write_raw_log(
        self,
        run_id: str,
        message: dict,
        span_id: str,
        content: str,
        index: int,
    ) -> str:
        """Write one middle tool output byte-for-byte and return ``path:line``."""
        run_dir = self.log_dir / _safe_component(run_id, "run")
        run_dir.mkdir(parents=True, exist_ok=True)
        step_id = _message_step_id(span_id, message)
        base = (
            f"{_safe_component(step_id, 'step')}-"
            f"{_safe_component(span_id, 'span')}"
        )
        raw = content.encode("utf-8")
        path = run_dir / f"{base}.log"
        suffix = 0
        while path.exists():
            try:
                existing = path.read_bytes()
            except OSError:
                existing = None
            if existing == raw:
                break
            # Two different messages produced the same safe name.  Keep
            # looping until an unused deterministic filename is found instead
            # of overwriting raw data.
            suffix += 1
            path = run_dir / f"{base}-{index:04d}-{suffix}.log"
        # write_bytes avoids Windows newline translation: CRLF tool output is
        # preserved exactly.
        path.write_bytes(raw)
        return f"{path}:1"

    async def _summarize(
        self,
        run_id: str,
        core: list[dict],
        middle: set[int],
        prefix_end: int,
        first_middle: int,
    ) -> str | None:
        """Ask the summarizer to compress only content that already exists."""
        chunks: list[str] = []
        for local_index in sorted(middle):
            message = core[local_index]
            global_index = prefix_end + local_index
            span_id = _message_span_id(run_id, global_index, message)
            role = message.get("role")
            chunks.append(
                f"[{span_id}] role={role}\n"
                f"{_content_text(message.get('content'))}"
            )
        prompt = [
            {
                "role": "system",
                "content": (
                    "Summarize the following existing agent context. Do not "
                    "invent tool results, commands, outputs or outcomes. "
                    "Preserve error codes, file paths and identifiers."
                ),
            },
            {
                "role": "user",
                "content": (
                    "Existing context to compress:\n\n" + "\n\n".join(chunks)
                ),
            },
        ]
        step_id = f"{run_id}:compact-{prefix_end + first_middle:04d}"
        try:
            value = self.summarizer.complete(
                prompt,
                [],
                run_id=run_id,
                step_id=step_id,
            )
            if inspect.isawaitable(value):
                value = await value
            content = (
                value.get("content")
                if isinstance(value, dict)
                else getattr(value, "content", None)
            )
        except Exception as exc:  # pragma: no cover - defensive fallback
            logger.warning("context summarizer failed for %s: %s", run_id, exc)
            return None
        if not isinstance(content, str) or not content.strip():
            return None
        return content.strip()

