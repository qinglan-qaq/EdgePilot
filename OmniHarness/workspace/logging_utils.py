"""JSON structured logging for workspace-engine (spec §5.4)."""

from __future__ import annotations

import contextvars
import json
import logging
import sys
from datetime import datetime, timezone
from typing import Any, Iterator
from contextlib import contextmanager

_CONTEXT: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar("harness_log_context", default={})
_REQUIRED = ("ts", "level", "service", "event")


def bind_context(**fields: Any) -> contextvars.Token:
    current = dict(_CONTEXT.get())
    current.update({key: value for key, value in fields.items() if value is not None})
    return _CONTEXT.set(current)


def reset_context(token: contextvars.Token) -> None:
    _CONTEXT.reset(token)


@contextmanager
def log_context(**fields: Any) -> Iterator[None]:
    token = bind_context(**fields)
    try:
        yield
    finally:
        reset_context(token)


class JsonFormatter(logging.Formatter):
    service = "workspace-engine"

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname.lower(),
            "service": getattr(record, "service", self.service),
            "event": getattr(record, "event", record.getMessage()),
        }
        payload.update(_CONTEXT.get())
        for key in (
            "trace_id",
            "run_id",
            "workspace_id",
            "sandbox_id",
            "step_id",
            "duration_ms",
            "error_code",
        ):
            value = getattr(record, key, None)
            payload.setdefault(key, value)
        if record.exc_info:
            payload["error"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def configure_logging(level: int = logging.INFO, stream: Any = None) -> logging.Logger:
    logger = logging.getLogger("workspace")
    if stream is not None:
        logger.handlers.clear()
    if not any(isinstance(handler.formatter, JsonFormatter) for handler in logger.handlers):
        handler = logging.StreamHandler(stream or sys.stderr)
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False
    return logger
