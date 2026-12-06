"""Evaluation and trace recording primitives for OmniHarness."""

from __future__ import annotations

from .models import SpanRecord
from .recorder import SpanHandle, TraceRecorder, TraceRecorderError, redact
from .regression import RegressionReport, RegressionRunner
from .replayer import ReplayMode, ReplayResult, TrajectoryReplayer

__all__ = [
    "RegressionReport",
    "RegressionRunner",
    "ReplayMode",
    "ReplayResult",
    "SpanHandle",
    "SpanRecord",
    "TraceRecorder",
    "TraceRecorderError",
    "TrajectoryReplayer",
    "redact",
]
