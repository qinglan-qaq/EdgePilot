"""Idempotent tool-call wrapper (spec §8.3, §8.7).

``IdempotentToolWrapper`` sits between ``HarnessRuntime`` and a
``ToolRegistryProtocol``.  Calls explicitly marked ``idempotent=True`` are
executed directly.  Non-idempotent calls are keyed by::

    sha256(run_id + step_id + tool_name + canonical_json(args))

and persisted through the ``StateStore`` idempotency side table:

* ``succeeded`` - the stored result is returned with
  ``idempotent_reused=True`` and the side effect is not repeated;
* ``running`` - another attempt owns the key.  Waiters poll the store for up
  to ``in_flight_timeout`` seconds and then return ``tool_in_flight``;
* ``failed`` - the stored failure is returned and never retried implicitly.
  ``force=True`` starts a new attempt and records ``forced=true`` in the
  persisted record and on the returned ``ToolResult``.

Within one wrapper instance a per-key ``asyncio.Lock`` protects only the claim
decision and the settlement.  The lock is released before the tool runs, so a
same-wrapper contender observes ``running`` and polls with the same bounded
timeout instead of blocking indefinitely behind the lock.  Cross-instance
concurrency is resolved by the store's atomic ``claim_idempotent`` INSERT /
conditional UPDATE.

The hash covers only the request identity, never the implementation's output.
The §8.3 formula concatenates its four parts without delimiters, so distinct
tuples can share a key (for example ``run_id="ab", step_id="c"`` and
``run_id="a", step_id="bc"``).  This ambiguity is mandated by the spec; the
formula must not be changed, and the collision is characterized by a test.

Persisted ``result_json`` layout for an attempt::

    {"ok": bool, "data": Any, "error": dict | None,
     "error_code": str | None, "attempts": int, "forced": bool}

``attempts`` is carried through cached results and incremented for a forced
attempt (``previous_attempts + 1``, or the tool's larger count).
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from .models import HarnessError, ToolContext, ToolResult

logger = logging.getLogger(__name__)

_RUNNING = "running"
_SUCCEEDED = "succeeded"
_FAILED = "failed"

_DONE = "done"
_WAIT = "wait"
_EXECUTE = "execute"


def _canonical_json(value: Any) -> str:
    """Canonical form used for the idempotency key.

    Matches the engine's canonical JSON: ``ensure_ascii=False`` keeps unicode
    arguments stable between the key computation and the event payloads.
    """
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _json_safe(value: Any) -> Any:
    """Return a JSON-round-trippable copy so the SQLite side table can store it."""
    if value is None:
        return None
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return str(value)


class IdempotentToolWrapper:
    """Execute tools at most once per non-idempotent request identity."""

    def __init__(
        self,
        registry,
        store,
        *,
        in_flight_timeout: float = 30.0,
        poll_interval: float = 0.05,
        lease_ttl: float = 30.0,
    ) -> None:
        self.registry = registry
        self.store = store
        self.in_flight_timeout = max(float(in_flight_timeout), 0.0)
        self.poll_interval = max(float(poll_interval), 0.0)
        self.lease_ttl = max(float(lease_ttl), 0.0)
        self._locks: dict[str, asyncio.Lock] = {}

    # -- public API --------------------------------------------------------

    async def execute(
        self,
        *,
        run_id: str,
        step_id: str,
        tool_name: str,
        args: dict,
        idempotent: bool,
        force: bool = False,
        ctx: ToolContext | None = None,
    ) -> ToolResult:
        """Execute ``tool_name`` once per §8.3 key unless it is idempotent.

        ``ctx`` is an optional extra seam used by ``HarnessRuntime`` to pass
        its workspace/trace context through unchanged; direct callers get a
        context derived from ``run_id``/``step_id``.
        """
        if idempotent:
            result = await self._invoke(
                run_id, step_id, tool_name, args, ctx
            )
            return result.model_copy(
                update={"idempotent_reused": False, "forced": False}
            )

        key = self._key(run_id, step_id, tool_name, args)
        owner_token = uuid.uuid4().hex
        outcome, payload = await self._claim_or_reuse(
            key=key,
            run_id=run_id,
            step_id=step_id,
            force=force,
            owner_token=owner_token,
        )
        if outcome == _DONE:
            return payload
        if outcome == _WAIT:
            return await self._wait_for_settled(
                key, tool_name, run_id=run_id, step_id=step_id
            )

        attempt, forced = payload
        try:
            result = await self._invoke(
                run_id, step_id, tool_name, args, ctx
            )
        except BaseException as exc:
            # Record the failed attempt before surfacing the error (including
            # cancellation).  Overwriting ``running`` is the "always clear
            # running" step; a stale owner's late write is rejected by the
            # store's owner-token settlement guard.
            error_code = getattr(exc, "code", None) or "tool_error"
            await self._settle(
                key,
                run_id,
                step_id,
                _FAILED,
                {
                    "ok": False,
                    "data": None,
                    "error": _json_safe(
                        {"message": str(exc), "type": type(exc).__name__}
                    ),
                    "error_code": error_code,
                    "attempts": attempt,
                    "forced": forced,
                },
                owner_token=owner_token,
            )
            raise

        attempts = max(int(result.attempts or 1), attempt)
        record = {
            "ok": bool(result.ok),
            "data": _json_safe(result.data),
            "error": _json_safe(result.error),
            "error_code": result.error_code,
            "attempts": attempts,
            "forced": forced,
        }
        await self._settle(
            key,
            run_id,
            step_id,
            _SUCCEEDED if result.ok else _FAILED,
            record,
            owner_token=owner_token,
        )
        return result.model_copy(
            update={
                "attempts": attempts,
                "idempotent_reused": False,
                "forced": forced,
            }
        )

    async def list_tools(self, agent_tools=None) -> list[Any]:
        """Delegate tool discovery to the wrapped registry when available."""
        lister = getattr(self.registry, "list_tools", None)
        if not callable(lister):
            return []
        value = lister(agent_tools) if agent_tools is not None else lister()
        if inspect.isawaitable(value):
            value = await value
        return list(value or [])

    # -- claim / settle ----------------------------------------------------

    async def _claim_or_reuse(
        self,
        *,
        key: str,
        run_id: str,
        step_id: str,
        force: bool,
        owner_token: str,
    ) -> tuple[str, Any]:
        """Decide under the per-key lock, then release it before executing.

        Returns ``(_DONE, ToolResult)`` for a cached result, ``(_WAIT, None)``
        when another attempt owns the key, or ``(_EXECUTE, (attempt, forced))``
        after this caller atomically claimed the key.
        """
        async with self._lock_for(key):
            while True:
                attempt = 1
                forced = bool(force)
                expected_status: str | None = None
                cached = self.store.get_idempotent(key)

                if cached is not None:
                    status = cached.get("status")
                    record = _record_payload(cached)
                    if status == _SUCCEEDED:
                        # A completed side effect is never repeated, even with
                        # force.
                        return _DONE, _result_from_record(record, ok=True)
                    if status == _FAILED:
                        if not force:
                            return _DONE, _result_from_record(record, ok=False)
                        attempt = int(record.get("attempts") or 1) + 1
                        forced = True
                        expected_status = _FAILED
                    else:
                        # ``running`` owned by another attempt; only take over
                        # when its lease has expired.
                        if not self._lease_expired(key):
                            return _WAIT, None
                        expected_status = _RUNNING

                if self.store.claim_idempotent(
                    key,
                    run_id,
                    step_id,
                    {"attempts": attempt, "forced": forced},
                    expected_status=expected_status,
                    owner_token=owner_token,
                    lease_seconds=self.lease_ttl,
                ):
                    return _EXECUTE, (attempt, forced)
                # Lost an atomic claim race; re-read and decide again.

    def _lease_expired(self, key: str) -> bool:
        reader = getattr(self.store, "get_idempotent_lease", None)
        if not callable(reader):
            # Stores without lease metadata fall back to never expiring.
            return False
        row = reader(key)
        if row is None:
            return False
        expires = row.get("lease_expires_at")
        if not isinstance(expires, str) or not expires:
            return False
        try:
            deadline = datetime.fromisoformat(
                expires.replace("Z", "+00:00")
            )
        except ValueError:
            return False
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        return deadline <= datetime.now(timezone.utc)

    async def _settle(
        self,
        key: str,
        run_id: str,
        step_id: str,
        status: str,
        record: dict,
        *,
        owner_token: str,
    ) -> None:
        """Settle ``running`` only while this owner still holds the lease."""
        async with self._lock_for(key):
            settler = getattr(self.store, "settle_idempotent", None)
            if callable(settler):
                settled = settler(
                    key,
                    run_id,
                    step_id,
                    status,
                    record,
                    owner_token=owner_token,
                )
                if not settled:
                    logger.warning(
                        "idempotency_stale_owner: settlement rejected for %s",
                        key,
                    )
                return
            self.store.put_idempotent(
                key, run_id, step_id, status, record
            )

    async def _wait_for_settled(
        self, key: str, tool_name: str, *, run_id: str, step_id: str
    ) -> ToolResult:
        """Bounded polling for an in-flight owner of ``key``."""
        deadline = time.monotonic() + self.in_flight_timeout
        while True:
            cached = self.store.get_idempotent(key)
            if cached is not None:
                status = cached.get("status")
                record = _record_payload(cached)
                if status == _SUCCEEDED:
                    return _result_from_record(record, ok=True)
                if status == _FAILED:
                    return _result_from_record(record, ok=False)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return ToolResult(
                    ok=False,
                    error_code="tool_in_flight",
                    error={
                        "message": f"tool {tool_name} is still in flight",
                        "run_id": run_id,
                        "step_id": step_id,
                        "key": key,
                    },
                    attempts=0,
                )
            delay = self.poll_interval if self.poll_interval > 0 else remaining
            await asyncio.sleep(min(delay, remaining))

    async def _invoke(
        self,
        run_id: str,
        step_id: str,
        tool_name: str,
        args: dict,
        ctx: ToolContext | None,
    ) -> ToolResult:
        executor = getattr(self.registry, "execute", None)
        if not callable(executor):
            raise HarnessError(
                "tool_executor_missing", "registry.execute is missing"
            )
        context = ctx or ToolContext(
            run_id=run_id,
            step_id=step_id,
            workspace_id=run_id,
        )
        value = executor(tool_name, args, context)
        if inspect.isawaitable(value):
            value = await value
        return value

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _key(
        run_id: str, step_id: str, tool_name: str, args: dict
    ) -> str:
        raw = run_id + step_id + tool_name + _canonical_json(args)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _lock_for(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock


def _record_payload(cached: dict) -> dict:
    """Normalize a persisted result payload (new envelope or legacy value)."""
    status = cached.get("status")
    payload = cached.get("result")
    if (
        isinstance(payload, dict)
        and "ok" in payload
        and "attempts" in payload
    ):
        return payload
    # Legacy/manual rows stored a bare result value; treat it as the data of a
    # successful attempt or the error of a failed one.
    if status == _FAILED:
        return {
            "ok": False,
            "data": None,
            "error": _json_safe(payload),
            "error_code": None,
            "attempts": 1,
            "forced": False,
        }
    return {
        "ok": True,
        "data": payload,
        "error": None,
        "error_code": None,
        "attempts": 1,
        "forced": False,
    }


def _result_from_record(record: dict, *, ok: bool) -> ToolResult:
    return ToolResult(
        ok=ok,
        data=record.get("data"),
        error=record.get("error"),
        error_code=record.get("error_code"),
        attempts=int(record.get("attempts") or 1),
        idempotent_reused=True,
        forced=bool(record.get("forced", False)),
    )


__all__ = ["IdempotentToolWrapper"]
