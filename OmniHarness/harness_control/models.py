"""Control-plane request/response models (spec §10.2)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from eval.models import SpanStatus, SpanType
from eval.replayer import ReplayMode
from runtime.models import RunState

WORKSPACE_ID_PATTERN = r"^[a-zA-Z0-9_-]{1,64}$"


class CreateRunRequest(BaseModel):
    """Body of ``POST /api/v1/runs``."""

    model_config = ConfigDict(extra="forbid")

    task: dict[str, Any]
    workspace_id: str = Field(pattern=WORKSPACE_ID_PATTERN)
    tools: list[str] = Field(default_factory=list)
    config: dict[str, Any] | None = None
    workflow_run_id: str | None = None


class RunView(BaseModel):
    """Public projection of one control-plane run."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    trace_id: str
    status: RunState
    current_step_id: str | None = None
    budget: dict[str, Any] = Field(default_factory=dict)
    workspace_commit: str | None = None
    updated_at: datetime


class ResumeRequest(BaseModel):
    """Optional body of ``POST /api/v1/runs/{run_id}/resume``."""

    model_config = ConfigDict(extra="forbid")

    human_input: str | None = None


class ReplayRequest(BaseModel):
    """Body of ``POST /api/v1/runs/{run_id}/replay``."""

    model_config = ConfigDict(extra="forbid")

    mode: ReplayMode
    llm_mode: Literal["live", "recorded"] = "recorded"


class CheckpointRequest(BaseModel):
    """Body of ``POST /api/v1/workspaces/{workspace_id}/checkpoints``."""

    model_config = ConfigDict(extra="forbid")

    step_id: str = Field(min_length=1, max_length=128)


class RollbackRequest(BaseModel):
    """Body of ``POST /api/v1/workspaces/{workspace_id}/rollback``."""

    model_config = ConfigDict(extra="forbid")

    step_id: str = Field(min_length=1)


class SpanNode(BaseModel):
    """One node in the parent/child span tree."""

    model_config = ConfigDict(extra="forbid")

    span_id: str
    parent_span_id: str | None = None
    type: SpanType
    name: str
    status: SpanStatus
    start_time: datetime
    end_time: datetime
    workspace_commit_before: str | None = None
    workspace_commit_after: str | None = None
    children: list["SpanNode"] = Field(default_factory=list)


class TraceView(BaseModel):
    """Manifest plus the span tree for one trace."""

    model_config = ConfigDict(extra="forbid")

    trace_id: str
    manifest: dict[str, Any]
    tree: list[SpanNode]


__all__ = [
    "WORKSPACE_ID_PATTERN",
    "CheckpointRequest",
    "CreateRunRequest",
    "ReplayRequest",
    "ResumeRequest",
    "RollbackRequest",
    "RunView",
    "SpanNode",
    "TraceView",
]
