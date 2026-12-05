"""Boundary fakes for runtime state-machine tests (spec §5.11).

The fakes live at the LLM/tool/workspace seams only.  They deliberately do not
expose call-history lists: tests assert the persisted event stream, snapshots
and public results instead of fake call order.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from runtime.models import LLMResponse, ToolContext, ToolResult, ToolSpec


class ScriptedLLM:
    """LLM boundary fake returning queued responses in order."""

    def __init__(
        self,
        responses: list[LLMResponse],
        *,
        fail_with: BaseException | None = None,
    ) -> None:
        self.responses = list(responses)
        self.fail_with = fail_with

    async def complete(
        self,
        messages,
        tools,
        *,
        run_id: str,
        step_id: str,
    ) -> LLMResponse:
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
        self.specs = list(specs or [])
        self.fail_with = fail_with

    async def list_tools(self, agent_tools=None):
        return list(self.specs)

    async def execute(self, name: str, args: dict, ctx: ToolContext):
        assert isinstance(ctx, ToolContext)
        if self.fail_with is not None:
            raise self.fail_with
        return ToolResult(
            ok=True,
            data={
                "name": name,
                "args": args,
                "run_id": ctx.run_id,
                "step_id": ctx.step_id,
                "workspace_id": ctx.workspace_id,
                "trace_id": ctx.trace_id,
            },
        )


class FakeWorkspace:
    """Workspace boundary fake with a deterministic HEAD."""

    def __init__(self) -> None:
        self.head = "base-commit"

    def current_head(self) -> str:
        return self.head

    def create_checkpoint(self, step_id: str, metadata: dict | None = None):
        self.head = f"checkpoint-{step_id}"
        return SimpleNamespace(commit_hash=self.head, step_id=step_id)


class RecordingBudget:
    """Budget boundary fake; records nothing, only admits or rejects."""

    def __init__(self, *, fail_check_tool: BaseException | None = None) -> None:
        self.fail_check_tool = fail_check_tool

    def check_llm(self, run_id: str, estimated_tokens: int) -> None:
        return None

    def record_llm_usage(self, run_id: str, usage: dict) -> None:
        return None

    def check_tool(self, run_id: str, tool_name: str, args: dict) -> None:
        if self.fail_check_tool is not None:
            raise self.fail_check_tool


class RecordingCompactor:
    """Context compactor boundary fake; returns messages unchanged."""

    async def compact(self, run_id: str, messages: list[dict]):
        return SimpleNamespace(
            tokens_before=100,
            tokens_after=90,
            dropped_span_ids=["span-old"],
            summary_span_ids=["span-summary"],
            messages=list(messages),
        )
