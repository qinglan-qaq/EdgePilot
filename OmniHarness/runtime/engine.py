"""Event-sourced five-step execution loop (spec §8.1, §8.2, §8.7).

``HarnessRuntime`` owns one run at a time::

    INIT -> PLANNING -> EXECUTING_TOOL -> OBSERVING -> PLANNING -> ...
                                                       -> COMPLETED

Every transition and every LLM/tool boundary call is appended to the
``StateStore`` event stream.  Snapshots are written on each transition and
every ``SNAPSHOT_EVERY`` events so crash recovery (Task 3) can replay a run
without re-reading the complete event log.

Optional seams (budget, compactor, tracer and workspace checkpoints) are
duck-typed.  Phase 3 Tasks 5-8 can pass their implementations without this
module importing them.
"""

from __future__ import annotations

import inspect
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from .models import (
    HarnessError,
    LLMResponse,
    RunResult,
    RunState,
    RuntimeConfig,
    ToolResult,
)
from .state_store import StateStore

_TERMINAL_STATES = frozenset({RunState.COMPLETED, RunState.FAILED})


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
    ``tools`` may be a plain ``ToolRegistryProtocol`` or an
    ``IdempotentToolWrapper``; the wrapper is detected from its ``execute``
    signature.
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
        """Return the in-memory state, else the persisted projection."""
        current = self._statuses.get(run_id)
        if current is not None:
            return current

        try:
            events = self.store.load_events(run_id)
        except Exception:
            return RunState.INIT
        persisted = self._status_from_events(events)
        if persisted is not None:
            return persisted

        try:
            snapshot = self.store.load_latest_snapshot(run_id)
        except Exception:
            snapshot = None
        if isinstance(snapshot, dict):
            persisted = _coerce_state(snapshot.get("state") or snapshot.get("status"))
            if persisted is not None:
                return persisted

        try:
            runs = self.store.list_runs()
        except Exception:
            runs = []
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
        run_id = run_id or str(uuid.uuid4())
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
            "workspace_commit": None,
        }
        self._runs[run_id] = run
        self._statuses[run_id] = RunState.INIT

        try:
            seq = self._append(
                run_id,
                "RUN_CREATED",
                {
                    "task": task_payload,
                    "config": run["config"],
                    "status": RunState.INIT.value,
                },
            )
            self._save_snapshot(run_id, seq)
            self._transition(run_id, RunState.PLANNING)

            tool_specs = await self._load_tool_specs()
            for step_index in range(cfg.max_steps):
                run["step"] = step_index
                messages = run["messages"]
                await self._compact_context(run_id, messages)
                await self._check_llm(run_id, messages)

                llm_step_id = f"{run_id}:plan-{step_index}"
                self._append(
                    run_id,
                    "LLM_REQUEST",
                    {"step_id": llm_step_id, "message_count": len(messages)},
                )
                response = await self.llm.complete(
                    messages,
                    tool_specs,
                    run_id=run_id,
                    step_id=llm_step_id,
                )
                await self._record_llm_response(run_id, run, llm_step_id, response)

                if not response.tool_calls:
                    output = response.content
                    self._transition(run_id, RunState.COMPLETED)
                    self._append(
                        run_id,
                        "RUN_FINISHED",
                        {
                            "status": RunState.COMPLETED.value,
                            "final_output": output,
                        },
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

                for call in calls:
                    step_id = call["id"]
                    self._transition(run_id, RunState.EXECUTING_TOOL)
                    await self._check_tool(run_id, call)
                    await self._checkpoint_if_needed(
                        run_id, run, call, tool_specs
                    )
                    self._append(
                        run_id,
                        "TOOL_REQUEST",
                        {
                            "step_id": step_id,
                            "name": call["name"],
                            "arguments": call["arguments"],
                        },
                    )
                    result = await self._execute_tool(
                        run_id, trace_id, call, tool_specs
                    )
                    run["tool_calls"] += 1
                    self._append(
                        run_id,
                        "TOOL_RESULT",
                        {
                            "step_id": step_id,
                            "name": call["name"],
                            "ok": bool(_get(result, "ok", False)),
                            "result": _get(result, "data"),
                            "error_code": _get(result, "error_code"),
                        },
                    )
                    run["messages"].append(
                        {
                            "role": "tool",
                            "tool_call_id": step_id,
                            "content": self._tool_content(result),
                        }
                    )
                    self._transition(run_id, RunState.OBSERVING)

                self._transition(run_id, RunState.PLANNING)

            self._transition(run_id, RunState.FAILED)
            self._append(
                run_id,
                "RUN_FINISHED",
                {"status": RunState.FAILED.value, "error_code": "max_steps"},
            )
            return self._result(
                run_id,
                trace_id,
                RunState.FAILED,
                started,
                error_code="max_steps",
            )
        except Exception as exc:  # keep the run result machine-readable
            return self._fail(run_id, trace_id, started, exc)

    # -- events and snapshots ---------------------------------------------

    def _append(self, run_id: str, event_type: str, payload: dict) -> int:
        seq = self.store.append_event(run_id, event_type, _json_safe(payload))
        if self.SNAPSHOT_EVERY > 0 and seq % self.SNAPSHOT_EVERY == 0:
            self._save_snapshot(run_id, seq)
        return seq

    def _transition(self, run_id: str, target: RunState) -> None:
        run = self._runs[run_id]
        if run["status"] == target:
            return
        previous = run["status"]
        run["status"] = target
        self._statuses[run_id] = target
        seq = self._append(
            run_id,
            "STATE_CHANGED",
            {"from": previous.value, "to": target.value},
        )
        self._save_snapshot(run_id, seq)

    def _save_snapshot(self, run_id: str, seq: int) -> None:
        run = self._runs.get(run_id)
        if run is None:
            return
        status: RunState = run["status"]
        commit = run.get("workspace_commit")
        head = getattr(self.workspace, "current_head", None)
        if callable(head):
            try:
                value = head()
                if isinstance(value, str) and value:
                    commit = value
            except Exception:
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
        }
        self.store.save_snapshot(run_id, seq, _json_safe(state), commit)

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
            value = lister()
            if inspect.isawaitable(value):
                value = await value
            return list(value or [])
        except HarnessError:
            raise
        except Exception as exc:
            raise HarnessError("tool_list_failed", str(exc)) from exc

    async def _compact_context(self, run_id: str, messages: list[dict]) -> None:
        if self.compactor is None:
            return
        value = self.compactor.compact(run_id, messages)
        if inspect.isawaitable(value):
            value = await value
        compacted = _get(value, "messages")
        if compacted is None and isinstance(value, list):
            compacted = value
        if compacted is not None:
            messages[:] = list(compacted)
        self._append(
            run_id,
            "CONTEXT_COMPACTED",
            {
                "tokens_before": _get(value, "tokens_before"),
                "tokens_after": _get(value, "tokens_after"),
                "message_count": len(messages),
            },
        )

    async def _check_llm(self, run_id: str, messages: list[dict]) -> None:
        if self.budget is None:
            return
        value = self.budget.check_llm(run_id, _estimate_tokens(messages))
        if inspect.isawaitable(value):
            await value

    async def _check_tool(self, run_id: str, call: dict) -> None:
        if self.budget is None:
            return
        value = self.budget.check_tool(run_id, call["name"], call["arguments"])
        if inspect.isawaitable(value):
            await value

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
        value = creator(call["id"])
        if inspect.isawaitable(value):
            value = await value
        commit = _get(value, "commit_hash") or _get(value, "commit")
        if isinstance(commit, str) and commit:
            run["workspace_commit"] = commit
        self._append(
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
        try:
            parameters = inspect.signature(executor).parameters
        except (TypeError, ValueError):
            parameters = {}
        if "tool_name" in parameters:
            # IdempotentToolWrapper seam (Task 5); no import required here.
            spec = self._find_spec(tool_specs, call["name"])
            idempotent = bool(_get(spec, "idempotent", False))
            value = executor(
                run_id=run_id,
                step_id=call["id"],
                tool_name=call["name"],
                args=call["arguments"],
                idempotent=idempotent,
            )
        else:
            ctx = {"run_id": run_id, "step_id": call["id"], "trace_id": trace_id}
            value = executor(call["name"], call["arguments"], ctx)
        if inspect.isawaitable(value):
            value = await value
        return value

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
        self._append(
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
            value = self.budget.record_llm_usage(run_id, usage)
            if inspect.isawaitable(value):
                await value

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
            call_id = call.get("id")
            if not isinstance(call_id, str) or not call_id:
                call_id = f"{run_id}:{base + index + 1}"
            calls.append({"id": call_id, "name": name, "arguments": args})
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

    def _fail(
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
        if run is not None:
            try:
                if run["status"] not in _TERMINAL_STATES:
                    self._transition(run_id, RunState.FAILED)
                self._append(
                    run_id,
                    "RUN_FINISHED",
                    {
                        "status": RunState.FAILED.value,
                        "error_code": code,
                        "error_type": type(exc).__name__,
                    },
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
