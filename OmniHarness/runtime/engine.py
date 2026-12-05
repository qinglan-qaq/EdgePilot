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
import inspect
import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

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
    ``check_tool``.  ``compactor`` exposes ``compact(run_id, messages)``.
    ``tracer`` exposes ``span(trace_id, type, name, *, parent_span_id=None,
    input=None)`` returning an async context manager.  Runtime fields such as
    ``run_id`` and ``step_id`` travel inside ``input``.  ``tools`` may be a plain ``ToolRegistryProtocol``
    or an ``IdempotentToolWrapper``; the wrapper is detected from its
    ``execute`` signature.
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
    ) -> None:
        self.store = store
        self.llm = llm
        self.tools = tools
        self.workspace = workspace
        self.sandbox = sandbox
        self.budget = budget
        self.compactor = compactor
        self.tracer = tracer
        self._runs: dict[str, dict[str, Any]] = {}
        self._statuses: dict[str, RunState] = {}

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

    async def start(
        self,
        task: dict,
        config: RuntimeConfig | None = None,
        *,
        run_id: str | None = None,
    ) -> RunResult:
        """Execute one task through the five-step loop and persist every step."""
        cfg = config or RuntimeConfig()
        if run_id is None:
            run_id = str(uuid.uuid4())
        elif await self._run_exists(run_id):
            raise HarnessError("run_exists", f"run already exists: {run_id}")

        trace_id = uuid.uuid4().hex
        started = _utc_now()
        task_payload = task if isinstance(task, dict) else {"goal": str(task)}
        goal = task_payload.get("goal", "")
        run: dict[str, Any] = {
            "status": RunState.INIT,
            "messages": [{"role": "user", "content": goal}],
            "tool_calls": 0,
            "total_tokens": 0,
            "config": cfg.model_dump(mode="json"),
            "task": task_payload,
            "step": 0,
            "workspace_id": self._resolve_workspace_id(task_payload, cfg, run_id),
            "workspace_commit": None,
            "used_step_ids": set(),
            "last_seq": 0,
            "finished": False,
        }
        self._runs[run_id] = run
        self._statuses[run_id] = RunState.INIT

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
                },
            )
            await self._transition(run_id, RunState.PLANNING)
            return await self._continue(run_id, trace_id, started)
        except Exception as exc:  # keep the run result machine-readable
            return await self._fail(run_id, trace_id, started, exc)

    async def resume(
        self, run_id: str, human_input: str | None = None
    ) -> RunResult:
        """Rebuild ``run_id`` from its snapshot/event stream and continue it.

        The latest snapshot is restored and only events after its ``seq`` are
        replayed.  A missing or non-contiguous event sequence is corruption:
        the runtime refuses to guess which side effects already happened.
        Settled tool results are never executed again.  Terminal runs return
        their persisted result without calling the LLM or any tool.
        """
        replay = await self._replay_state(run_id)
        run = replay["run"]
        self._runs[run_id] = run
        self._statuses[run_id] = run["status"]

        if run["status"] in _TERMINAL_STATES:
            return self._replay_result(run, replay)

        # Settle requests that crashed mid-tool as interrupted results before
        # any new planning happens.  They are recorded once, never executed.
        for interrupted in replay["interrupted_results"]:
            await self._append(run_id, "TOOL_RESULT", interrupted)

        trace_id = replay["trace_id"]
        started = replay["started_at"]
        try:
            if run["status"] == RunState.INTERRUPTED:
                # Task 4 owns pause semantics; Task 3 only has to tolerate the
                # PAUSE event and return to the recorded previous state.
                previous = replay["previous_state"] or RunState.PLANNING
                if previous == RunState.INIT:
                    previous = RunState.PLANNING
                await self._transition(run_id, previous)
            return await self._continue(
                run_id,
                trace_id,
                started,
                start_step=replay["next_step"],
                human_input=human_input,
                completed_results=replay["completed_results"],
            )
        except Exception as exc:  # keep the run result machine-readable
            return await self._fail(run_id, trace_id, started, exc)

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
        completed = dict(completed_results or {})

        if human_input is not None:
            run["messages"].append(
                {"role": "user", "content": str(human_input)}
            )

        await self._ensure_planning(run_id)
        tool_specs = await self._load_tool_specs()
        for step_index in range(int(start_step), cfg.max_steps):
            run["step"] = step_index
            messages = run["messages"]
            await self._compact_context(run_id, messages)
            await self._check_llm(run_id, messages)

            llm_step_id = f"{run_id}:plan-{step_index}"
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
                },
            ):
                response = await self._call(
                    self.llm.complete,
                    messages,
                    tool_specs,
                    run_id=run_id,
                    step_id=llm_step_id,
                )
            await self._record_llm_response(run_id, run, llm_step_id, response)

            if not response.tool_calls:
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

            for index, call in enumerate(calls):
                if index > 0:
                    # OBSERVING -> PLANNING -> EXECUTING_TOOL is the legal
                    # path for a second call in the same LLM response.
                    await self._transition(run_id, RunState.PLANNING)
                await self._transition(run_id, RunState.EXECUTING_TOOL)

                if call.get("replayed"):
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
                            "replayed": True,
                            "stale": False,
                        },
                    )
                    await self._transition(run_id, RunState.OBSERVING)
                    continue

                await self._check_tool(run_id, call)
                await self._checkpoint_if_needed(run_id, run, call, tool_specs)
                await self._append(
                    run_id,
                    "TOOL_REQUEST",
                    {
                        "step_id": call["id"],
                        "name": call["name"],
                        "arguments": call["arguments"],
                    },
                )
                async with self._span(
                    trace_id,
                    "tool",
                    call["name"],
                    input={
                        "run_id": run_id,
                        "step_id": call["id"],
                        "tool": call["name"],
                        "arguments": call["arguments"],
                    },
                ):
                    result = await self._execute_tool(
                        run_id, trace_id, call, tool_specs
                    )
                run["tool_calls"] += 1
                run["messages"].append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": self._tool_content(result),
                    }
                )
                await self._append(
                    run_id,
                    "TOOL_RESULT",
                    {
                        "step_id": call["id"],
                        "name": call["name"],
                        "ok": bool(_get(result, "ok", False)),
                        "result": _get(result, "data"),
                        "error": _get(result, "error"),
                        "error_code": _get(result, "error_code"),
                    },
                )
                await self._transition(run_id, RunState.OBSERVING)

            if calls:
                await self._transition(run_id, RunState.PLANNING)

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

    async def _append(self, run_id: str, event_type: str, payload: dict) -> int:
        seq = await self._call(
            self.store.append_event,
            run_id,
            event_type,
            _json_safe(payload),
        )
        run = self._runs.get(run_id)
        if run is not None:
            run["last_seq"] = int(seq)
        return int(seq)

    async def _transition(self, run_id: str, target: RunState) -> None:
        run = self._runs[run_id]
        previous = run["status"]
        if previous == target:
            return
        allowed = _LEGAL_TRANSITIONS.get(previous, frozenset())
        if target not in allowed:
            raise HarnessError(
                "illegal_state_transition",
                f"illegal transition {previous.value} -> {target.value}",
                detail={"from": previous.value, "to": target.value},
            )
        run["status"] = target
        self._statuses[run_id] = target
        await self._append(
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
            "workspace_id": run["workspace_id"],
            "workspace_commit": commit,
            "step_ids": sorted(run["used_step_ids"]),
        }
        await self._call(
            self.store.save_snapshot,
            run_id,
            int(run.get("last_seq", 0)),
            _json_safe(state),
            commit,
        )

    async def _finish(self, run_id: str, status: RunState, **payload: Any) -> None:
        run = self._runs[run_id]
        if run.get("finished"):
            return
        await self._append(
            run_id,
            "RUN_FINISHED",
            {"status": status.value, **payload},
        )
        run["finished"] = True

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
            workspace_id = snapshot.get("workspace_id")
            workspace_commit = snapshot.get("workspace_commit")
            used_step_ids = {
                str(value)
                for value in (snapshot.get("step_ids") or [])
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
            workspace_id = None
            workspace_commit = None
            used_step_ids = set()

        cfg = RuntimeConfig.model_validate(config)
        if not workspace_id:
            workspace_id = self._resolve_workspace_id(task, cfg, run_id)

        # Seed ids from the whole stream (not only the tail): snapshot step_ids
        # may already cover everything before snapshot_seq.
        completed_results: dict[str, dict] = {}
        previous_state: RunState | None = None
        for event in events:
            event_type = event["type"]
            payload = event.get("payload") or {}
            if event_type in {"TOOL_REQUEST", "TOOL_RESULT"}:
                step_id = payload.get("step_id")
                if isinstance(step_id, str) and step_id:
                    used_step_ids.add(step_id)
            if event_type == "TOOL_RESULT":
                step_id = payload.get("step_id")
                # Stale interrupt results never entered state (Task 8 owns the
                # full barge-in cleanup path).
                if (
                    isinstance(step_id, str)
                    and step_id
                    and not payload.get("stale")
                ):
                    completed_results[step_id] = payload
            elif event_type == "PAUSE":
                previous = _coerce_state(payload.get("previous_state"))
                if previous is not None:
                    previous_state = previous

        finished = False
        finish_payload: dict | None = None
        last_final_output: str | None = None
        interrupted_results: list[dict] = []

        # A request without a result in the replay window crashed inside the
        # tool: the call is ambiguous but must not leave a dangling assistant
        # tool_calls message.  Synthesize a failed, non-executed result instead
        # of re-running the side effect.
        resolved_requests = {
            str((event.get("payload") or {}).get("step_id"))
            for event in tail
            if event["type"] == "TOOL_RESULT"
            and (event.get("payload") or {}).get("step_id")
            # A stale result never entered state, so it does not settle the
            # request.  The request still needs an interrupted result to keep
            # the assistant tool_calls block valid.
            and not (event.get("payload") or {}).get("stale")
        }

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
                if step_id and step_id not in resolved_requests:
                    interrupted = {
                        "step_id": step_id,
                        "name": payload.get("name"),
                        "ok": False,
                        "result": None,
                        "error": None,
                        "error_code": "interrupted",
                    }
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
            elif event_type == "TOOL_RESULT":
                step_id = payload.get("step_id")
                if payload.get("stale"):
                    # Do not reconstruct discarded interrupt results; Task 8
                    # handles the full stale-result semantics.
                    continue
                if step_id and not payload.get("replayed"):
                    tool_calls += 1
                if step_id:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": step_id,
                            "content": self._tool_content_from_payload(payload),
                        }
                    )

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

        next_step = sum(1 for event in events if event["type"] == "LLM_RESPONSE")
        started = _parse_datetime(created.get("started_at")) or _utc_now()
        run: dict[str, Any] = {
            "status": status,
            "messages": messages,
            "tool_calls": tool_calls,
            "total_tokens": total_tokens,
            "config": config,
            "task": task,
            "step": max(int(next_step) - 1, 0),
            "workspace_id": workspace_id,
            "workspace_commit": workspace_commit,
            "used_step_ids": used_step_ids,
            "last_seq": seqs[-1],
            "finished": finished,
            # A restored HEAD is the authoritative recovery point until a new
            # checkpoint supersedes it.
            "workspace_commit_restored": workspace_commit is not None,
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

    async def _compact_context(self, run_id: str, messages: list[dict]) -> None:
        if self.compactor is None:
            return
        value = await self._call(self.compactor.compact, run_id, messages)
        compacted = _get(value, "messages")
        if compacted is None and isinstance(value, list):
            compacted = value
        if compacted is not None:
            messages[:] = list(compacted)
        await self._append(
            run_id,
            "CONTEXT_COMPACTED",
            {
                "tokens_before": _get(value, "tokens_before"),
                "tokens_after": _get(value, "tokens_after"),
                "dropped_span_ids": _get(value, "dropped_span_ids") or [],
                "summary_span_ids": _get(value, "summary_span_ids") or [],
                "message_count": len(messages),
            },
        )

    async def _check_llm(self, run_id: str, messages: list[dict]) -> None:
        if self.budget is None:
            return
        await self._call(
            self.budget.check_llm,
            run_id,
            _estimate_tokens(messages),
        )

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
        value = await self._call(creator, call["id"])
        commit = _get(value, "commit_hash") or _get(value, "commit")
        if isinstance(commit, str) and commit:
            run["workspace_commit"] = commit
            run["workspace_commit_restored"] = False
        await self._append(
            run_id,
            "CHECKPOINT_CREATED",
            {
                "step_id": call["id"],
                "tool": call["name"],
                "workspace_commit": commit,
            },
        )

    async def _execute_tool(
        self,
        run_id: str,
        trace_id: str,
        call: dict,
        tool_specs: list[Any],
    ) -> ToolResult:
        executor = getattr(self.tools, "execute", None)
        if not callable(executor):
            raise HarnessError("tool_executor_missing", "tools.execute is missing")
        ctx = ToolContext(
            run_id=run_id,
            step_id=call["id"],
            workspace_id=self._runs[run_id]["workspace_id"],
            trace_id=trace_id,
        )
        try:
            parameters = inspect.signature(executor).parameters
        except (TypeError, ValueError):
            parameters = {}
        if "tool_name" in parameters:
            # IdempotentToolWrapper seam (Task 5); no import required here.
            spec = self._find_spec(tool_specs, call["name"])
            kwargs: dict[str, Any] = {
                "run_id": run_id,
                "step_id": call["id"],
                "tool_name": call["name"],
                "args": call["arguments"],
                "idempotent": bool(_get(spec, "idempotent", False)),
            }
            if "ctx" in parameters:
                kwargs["ctx"] = ctx
            return await self._call(executor, **kwargs)
        return await self._call(
            executor,
            call["name"],
            call["arguments"],
            ctx,
        )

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
        if self.budget is not None:
            await self._call(self.budget.record_llm_usage, run_id, usage)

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
            suffix = 1
            while step_id in used:
                step_id = f"{candidate}#{suffix}"
                suffix += 1
            used.add(step_id)
            calls.append({"id": step_id, "name": name, "arguments": args})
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
        manager = self.tracer.span(
            trace_id,
            span_type,
            name,
            parent_span_id=parent_span_id,
            input=input,
        )
        if inspect.isawaitable(manager):
            manager = await manager
        async with manager as handle:
            yield handle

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
            finished_at=_utc_now(),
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
        run = self._runs.get(run_id)
        if run is not None and run["status"] in _TERMINAL_STATES:
            # Never append a second RUN_FINISHED after a terminal state.
            return self._result(
                run_id,
                trace_id,
                run["status"],
                started,
                error_code=None if run["status"] == RunState.COMPLETED else code,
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
