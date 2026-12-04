"""Small, injectable retry helper for external calls (Docker, Git is not retried)."""

from __future__ import annotations

import time
from typing import Callable, TypeVar

T = TypeVar("T")

DEFAULT_DELAYS = (0.2, 0.6, 1.8)  # spec §6.2.2: 200/600/1800 ms


def exception_status_code(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)
    if status is None:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def is_retryable(exc: BaseException) -> bool:
    """Retry 429/5xx and transport errors; never retry 4xx or missing objects."""
    if isinstance(exc, (KeyError, ValueError, TypeError)):
        return False
    if exc.__class__.__name__ == "NotFound":
        return False
    status = exception_status_code(exc)
    if status is None:
        return True
    return status == 429 or status >= 500


def call_with_retry(
    func: Callable[[], T],
    *,
    delays: tuple[float, ...] = DEFAULT_DELAYS,
    sleep: Callable[[float], None] = time.sleep,
    retry_if: Callable[[BaseException], bool] = is_retryable,
) -> T:
    """Run ``func`` with at most ``len(delays)`` retries."""
    attempt = 0
    while True:
        try:
            return func()
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            if attempt >= len(delays) or not retry_if(exc):
                raise
            sleep(delays[attempt])
            attempt += 1
