"""Boundary fakes for runtime state-machine tests (spec §5.11).

The fakes live at the LLM/tool/workspace seams only.  They record what the
runtime handed them and never reach into runtime internals.
"""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from typing import Any

from runtime.models import LLMResponse, ToolResult, ToolSpec


class ScriptedLLM:
    """LLM boundary fake returning queued responses in order."""

    def __init__(
        self,
        responses: list[LLMResponse],
        *,
        fail_with: BaseException | None = None,
    ) -> None:
        self.responses = list(responses)
        self.calls: list[list[dict]] = []
        self.tools_seen: list[list[Any]] = []
        self.step_ids: list[str] = []
        self.fail_with = fail_with

    async def complete(
        self,
        messages,
        tools,
        *,
        run_id: str,
        step_id: str,
    ) -> LLMResponse:
        self.calls.append(deepcopy(list(messages)))
        self.tools_seen.append(list(tools))
        self.step_ids.append(step_id)
        if self.fail_with is not None:
            raise self.fail_with
        if not self.responses:
            raise RuntimeError("scripted LLM exhausted")
        return self.responses.pop(0)


class FakeTools:
    """Tool registry boundary fake."""

    def __init__(
        self,
        *,
        specs: list[ToolSpec] | None = None,
        fail_with: BaseException | None = None,
    ) -> None:
        self.calls: list[str] = []
        self.ctxs: list[dict] = []
        self.args_seen: list[dict] = []
        self.specs = list(specs or [])
        self.fail_with = fail_with

    async def list_tools(self, agent_tools=None):
        return list(self.specs)

    async def execute(self, name: str, args: dict, ctx):
        self.calls.append(name)
        self.ctxs.append(ctx)
        self.args_seen.append(dict(args))
        if self.fail_with is not None:
            raise self.fail_with
        return ToolResult(ok=True, data={"name": name, "args": args})


class FakeWorkspace:
    """Workspace boundary fake with a deterministic HEAD."""

    def __init__(self) -> None:
        self.head = "base-commit"
        self.checkpoints: list[str] = []

    def current_head(self) -> str:
        return self.head

    def create_checkpoint(self, step_id: str, metadata: dict | None = None):
        self.checkpoints.append(step_id)
        self.head = f"checkpoint-{step_id}"
        return SimpleNamespace(commit_hash=self.head, step_id=step_id)


class RecordingBudget:
    """Budget boundary fake recording reserve/usage/admission calls."""

    def __init__(self, *, fail_check_tool: BaseException | None = None) -> None:
        self.llm_checks: list[tuple[str, int]] = []
        self.llm_usage: list[tuple[str, dict]] = []
        self.tool_checks: list[tuple[str, str, dict]] = []
        self.fail_check_tool = fail_check_tool

    def check_llm(self, run_id: str, estimated_tokens: int) -> None:
        self.llm_checks.append((run_id, estimated_tokens))

    def record_llm_usage(self, run_id: str, usage: dict) -> None:
        self.llm_usage.append((run_id, dict(usage)))

    def check_tool(self, run_id: str, tool_name: str, args: dict) -> None:
        self.tool_checks.append((run_id, tool_name, dict(args)))
        if self.fail_check_tool is not None:
            raise self.fail_check_tool


class RecordingCompactor:
    """Context compactor boundary fake; returns messages unchanged."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    async def compact(self, run_id: str, messages: list[dict]):
        self.calls.append((run_id, len(messages)))
        return SimpleNamespace(
            tokens_before=100,
            tokens_after=90,
            messages=list(messages),
        )
