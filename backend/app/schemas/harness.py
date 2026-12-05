"""Harness API 请求 / 响应模型（Pydantic v2，``extra="forbid"``）。

状态字符串与控制面 ``runtime.models.RunState`` 完全一致，后端不另造枚举。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

WORKSPACE_ID_PATTERN = r"^[a-zA-Z0-9_-]{1,64}$"

RunStateName = Literal[
    "INIT",
    "PLANNING",
    "EXECUTING_TOOL",
    "OBSERVING",
    "INTERRUPTED",
    "WAITING_APPROVAL",
    "COMPLETED",
    "FAILED",
]

InterruptMode = Literal["APPEND_CONSTRAINT", "REWIND_AND_BRANCH"]
ReplayMode = Literal["DETERMINISTIC_MOCK", "SANDBOX_LIVE"]


class CreateRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: dict[str, Any]
    workspace_id: str = Field(pattern=WORKSPACE_ID_PATTERN)
    tools: list[str] = Field(default_factory=list)
    config: dict[str, Any] | None = None
    workflow_run_id: str | None = None


class RunStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    workspace_id: str
    trace_id: str
    status: RunStateName
    current_step_id: str | None = None
    budget: dict[str, Any] = Field(default_factory=dict)
    workspace_commit: str | None = None
    updated_at: datetime


class ResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    human_input: str | None = None


class InterruptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instruction: str = Field(min_length=1)
    source: Literal["text", "voice_barge_in"] = "text"
    mode: InterruptMode | None = None
    target_step_id: str | None = Field(default=None, min_length=1)
    transcript_confidence: float | None = Field(default=None, ge=0.0, le=1.0)


class RollbackWorkspaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_id: str = Field(min_length=1, max_length=128)


class ReplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: ReplayMode
    llm_mode: Literal["live", "recorded"] = "recorded"
