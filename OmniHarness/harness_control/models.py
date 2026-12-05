"""Control-plane request/response models (spec §10.2)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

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


__all__ = [
    "WORKSPACE_ID_PATTERN",
    "CreateRunRequest",
    "ResumeRequest",
    "RunView",
]

