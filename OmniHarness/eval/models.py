"""Trace data models shared by recording and replay.

The durable span schema is intentionally strict: unknown fields are rejected so
a future writer cannot silently add keys that older replayers do not
understand.  Optional fields use ``None`` rather than fabricated defaults; in
particular missing token/cost data is stored as ``None`` and is never
estimated.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


SpanType = Literal[
    "LLM_CALL",
    "TOOL_EXEC",
    "STATE_TRANSITION",
    "SYNC_EVENT",
    "INTERRUPT",
    "MERGE_VERIFY",
]

SpanStatus = Literal["ok", "error", "cancelled"]


class SpanRecord(BaseModel):
    """One line in ``spans.jsonl``."""

    model_config = ConfigDict(extra="forbid")

    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    type: SpanType
    name: str
    start_time: datetime
    end_time: datetime
    duration_ms: int
    status: SpanStatus = "ok"
    input: dict | None = None
    output: dict | None = None
    token_usage: dict | None = None
    context_tokens_before: int | None = None
    context_tokens_after: int | None = None
    workspace_commit_before: str | None = None
    workspace_commit_after: str | None = None
    attributes: dict = Field(default_factory=dict)


def normalize_artifacts(value):
    """Replace artifact markers with a stable, path-free representation.

    Recorder artifact extraction stores a marker dict containing the artifact
    path, byte count and possibly a truncated preview.  The path differs between
    the LLM output and the tool input that carried the same argument, so hashing
    must compare only the fact that a value was externalized and how large it
    was.
    """
    if isinstance(value, dict):
        if "artifact" in value and "bytes" in value:
            return {"artifact": "[ARTIFACT]", "bytes": value.get("bytes")}
        return {
            key: normalize_artifacts(child) for key, child in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [normalize_artifacts(child) for child in value]
    return value
