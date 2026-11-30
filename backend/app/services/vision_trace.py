"""视觉任务链路 Trace：一条 trace，四段 span。

时间全部取自任务行与远端状态；OBS 关闭时 Tracer 返回 NullTrace，
``trace_id`` 为空，调用方不落库、前端隐藏入口。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.observability import get_tracer

UPLOAD = "vision.upload"
INFERENCE = "vision.inference"
EVENTS = "vision.events"
TRIGGER = "vision.trigger"


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


class VisionTaskTrace:
    """把一次视觉任务的四个阶段补记到既有 Trace 体系。"""

    def __init__(self, task, remote_state: dict[str, Any]) -> None:
        self.task = task
        self.remote = remote_state or {}
        self._trace = None
        self._created = _as_datetime(getattr(task, "created_at", None)) or datetime.now(
            timezone.utc
        )
        self._inference_start = (
            _as_datetime(self.remote.get("started_at"))
            or _as_datetime(getattr(task, "started_at", None))
            or self._created
        )
        self._inference_end = (
            _as_datetime(self.remote.get("finished_at"))
            or _as_datetime(getattr(task, "finished_at", None))
            or self._inference_start
        )

    @property
    def trace_id(self) -> str | None:
        return (getattr(self._trace, "trace_id", "") or "") or None

    def start(self) -> str | None:
        self._trace = get_tracer().start_trace(
            f"vision.task.{self.task.task_uid}",
            source="vision_task",
            start_time=self._created,
            span_type="vision",
            input={
                "task_uid": self.task.task_uid,
                "video_filename": self.task.video_filename,
                "file_size_bytes": self.task.file_size_bytes,
            },
        )
        trace_id = self.trace_id
        if trace_id is None:
            return None
        self.task.trace_id = trace_id
        self.stage(
            UPLOAD,
            self._created,
            _as_datetime(getattr(self.task, "dispatched_at", None)) or self._inference_start,
            output={
                "video_filename": self.task.video_filename,
                "file_size_bytes": self.task.file_size_bytes,
                "video_sha256": self.task.video_sha256,
            },
        )
        model = self.remote.get("model") or {}
        summary = self.remote.get("summary") or {}
        inference_ms = summary.get("inference_ms")
        if inference_ms is None:
            inference_ms = getattr(self.task, "inference_ms", None)
        self.stage(
            INFERENCE,
            self._inference_start,
            self._inference_end,
            output={
                "processed_frames": self.remote.get("processed_frames"),
                "detection_count": self.remote.get("detection_count"),
                "inference_ms": inference_ms,
                "model_version": model.get("model_version"),
                "device": model.get("device"),
            },
        )
        return trace_id

    def stage(
        self,
        name: str,
        start: datetime,
        end: datetime,
        *,
        output: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        if self.trace_id is None:
            return
        span = get_tracer().start_span(name, "vision", start_time=start)
        if output is not None:
            span.set_output(output)
        if meta:
            span.set_meta(**meta)
        if error is not None:
            span.set_error("vision_stage_failed", error)
        span.finish("failed" if error is not None else "succeeded", end_time=end)

    def close(self, status: str = "succeeded") -> None:
        if self._trace is None:
            return
        self._trace.close(status, end_time=datetime.now(timezone.utc))
