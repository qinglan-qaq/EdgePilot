"""Runtime state and boundary models (spec §8.1, §8.2, §8.7)."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class HarnessError(Exception):
    """Error carrying a stable machine-readable code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        detail: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.detail = detail or {}


class RunState(str, Enum):
    INIT = "INIT"
    PLANNING = "PLANNING"
    EXECUTING_TOOL = "EXECUTING_TOOL"
    OBSERVING = "OBSERVING"
    INTERRUPTED = "INTERRUPTED"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user", "assistant", "tool"]
    content: str | list[dict]
    tool_call_id: str | None = None


class ToolSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""
    input_schema: dict = Field(default_factory=dict)
    idempotent: bool = False
    side_effect: bool = False
    mutating: bool = False


class ToolContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    step_id: str
    workspace_id: str
    branch_id: str | None = None
    trace_id: str | None = None


class LLMResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str | None = None
    tool_calls: list[dict] = Field(default_factory=list)
    usage: dict = Field(default_factory=dict)
    raw: dict | None = None
    model: str = ""


class ToolResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    data: Any = None
    error_code: str | None = None
    error: dict | None = None
    attempts: int = 1
    idempotent_reused: bool = False
    forced: bool = False


class RuntimeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_steps: int = 100
    approval_required: bool = False
    budget: dict | None = None


class RunResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    trace_id: str
    status: RunState
    final_output: str | None = None
    error_code: str | None = None
    tool_calls: int = 0
    total_tokens: int = 0
    started_at: datetime
    finished_at: datetime | None = None


__all__ = [
    "HarnessError",
    "LLMResponse",
    "Message",
    "RunResult",
    "RunState",
    "RuntimeConfig",
    "ToolContext",
    "ToolResult",
    "ToolSpec",
]
