"""Event-sourced five-step execution loop (spec §8.1, §8.2, §8.7).

``HarnessRuntime`` owns one run at a time::

    INIT -> PLANNING -> EXECUTING_TOOL -> OBSERVING -> PLANNING -> ...
                                                       -> COMPLETED

Every transition and every LLM/tool boundary call is appended to the
``StateStore`` event stream.  A snapshot is written on each transition and
when ``SNAPSHOT_EVERY`` events have accumulated since the previous snapshot.
Snapshots are only taken at settled boundaries: after the messages, tool-call
count, token count and workspace HEAD for the triggering event are final.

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


def _get(value: object, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


class HarnessRuntime:
    """Five-step event-sourced runtime.

    ``budget`` is expected to expose ``check_llm``, ``record_llm_usage`` and
    ``check_tool``.  ``compactor`` exposes ``compact(run_id, messages)``.
    ``tracer`` exposes ``span(trace_id, type, name, **kwargs)`` returning an
    async context manager.  ``tools`` may be a plain ``ToolRegistryProtocol``
    or an ``IdempotentToolWrapper``; the wrapper is detected from its
    ``execute`` signature.
    """

    SNAPSHOT_EVERY = 20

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
            "events_since_snapshot": 0,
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
                },
            )
            await self._save_snapshot(run_id)
            await self._transition(run_id, RunState.PLANNING)

            tool_specs = await self._load_tool_specs()
            for step_index in range(cfg.max_steps):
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
                await self._maybe_snapshot(run_id)
                async with self._span(
                    trace_id, "llm", llm_step_id, run_id=run_id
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

                calls = self._normalise_tool_calls(run_id, run, response.tool_calls)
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
                    await self._check_tool(run_id, call)
                    await self._checkpoint_if_needed(
                        run_id, run, call, tool_specs
                    )
                    await self._append(
                        run_id,
                        "TOOL_REQUEST",
                        {
                            "step_id": call["id"],
                            "name": call["name"],
                            "arguments": call["arguments"],
                        },
                    )
                    await self._maybe_snapshot(run_id)
                    async with self._span(
                        trace_id,
                        "tool",
                        call["name"],
                        run_id=run_id,
                        step_id=call["id"],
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
                            "error_code": _get(result, "error_code"),
                        },
                    )
                    await self._maybe_snapshot(run_id)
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
        except Exception as exc:  # keep the run result machine-readable
            return await self._fail(run_id, trace_id, started, exc)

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
            run["events_since_snapshot"] += 1
        return int(seq)

    async def _maybe_snapshot(self, run_id: str) -> None:
        run = self._runs.get(run_id)
        if run is None:
            return
        if (
            self.SNAPSHOT_EVERY > 0
            and run["events_since_snapshot"] >= self.SNAPSHOT_EVERY
        ):
            await self._save_snapshot(run_id)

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
        if callable(head):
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
        run["events_since_snapshot"] = 0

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
        await self._maybe_snapshot(run_id)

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
        await self._maybe_snapshot(run_id)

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
        await self._append(
            run_id,
            "CHECKPOINT_CREATED",
            {
                "step_id": call["id"],
                "tool": call["name"],
                "workspace_commit": commit,
            },
        )
        await self._maybe_snapshot(run_id)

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
        await self._maybe_snapshot(run_id)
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
        run_id: str, run: dict[str, Any], tool_calls: list[dict]
    ) -> list[dict]:
        calls: list[dict] = []
        base = int(run.get("tool_calls", 0))
        used: set[str] = run.setdefault("used_step_ids", set())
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

    async def _call(self, fn, *args, **kwargs):
        """Await async seams; run sync seams in a worker thread."""
        if inspect.iscoroutinefunction(fn):
            return await fn(*args, **kwargs)
        value = await asyncio.to_thread(fn, *args, **kwargs)
        if inspect.isawaitable(value):
            return await value
        return value

    @asynccontextmanager
    async def _span(self, trace_id: str, span_type: str, name: str, **attributes):
        if self.tracer is None:
            yield None
            return
        manager = self.tracer.span(trace_id, span_type, name, **attributes)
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
