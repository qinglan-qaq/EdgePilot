"""Evaluation and trace recording primitives for OmniHarness."""

from __future__ import annotations

from .models import SpanRecord
from .recorder import SpanHandle, TraceRecorder

__all__ = ["SpanHandle", "SpanRecord", "TraceRecorder"]
