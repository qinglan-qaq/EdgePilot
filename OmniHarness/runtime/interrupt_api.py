"""Minimal HTTP contract for duplex interrupts (spec §8.4, §8.8, §10.2).

The route exposes exactly ``InterruptRequest`` as its request body and delegates
to ``runtime.interrupt(run_id, request)``.  ``create_app`` is the only public
entry point and has no module-level side effects, so Phase 5 can mount/reuse it
without importing a pre-built global app.

HTTP mapping:
- ``200``: the controller returned a structured ``applied`` (or waiting)
  outcome; the body is that outcome unchanged.
- ``404``: the run does not exist (``run_not_found``).
- ``409``: the runtime rejected the interrupt without raising, e.g. a terminal
  run (``run_terminal``) or another state conflict; the structured outcome is
  available under ``data``.
- ``422``: request-body validation failed.
"""

from __future__ import annotations

import inspect
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .barge_in import InterruptRequest
from .models import HarnessError

_ROUTE = "/api/v1/harness/runs/{run_id}/interrupt"


def _error(
    status_code: int,
    code: str,
    message: str,
    *,
    data: Any = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"code": code, "message": message, "data": data},
    )


def _status_for_code(code: str) -> int:
    if code == "run_not_found":
        return 404
    if code in {"run_terminal", "conflict", "interrupt_conflict"}:
        return 409
    if code in {"state_store_corrupt", "internal_error"}:
        return 500
    return 409


async def _resolve(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def create_app(runtime) -> FastAPI:
    """Build the interrupt API around a ``HarnessRuntime``-shaped object.

    ``runtime`` must expose ``async interrupt(run_id, request) -> dict``.  When
    it also exposes ``run_exists(run_id)``, the route uses it to return 404
    before any interrupt event can be written for a run that never existed.
    """
    application = FastAPI(
        title="OmniHarness runtime interrupt API",
        version="0.1.0",
    )
    application.state.runtime = runtime

    @application.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return _error(
            422,
            "invalid_argument",
            "request validation failed",
            data={"errors": jsonable_encoder(exc.errors())},
        )

    @application.post(_ROUTE)
    async def interrupt_run(
        run_id: str, body: InterruptRequest
    ) -> JSONResponse:
        exists = getattr(runtime, "run_exists", None)
        if callable(exists):
            try:
                known = bool(await _resolve(exists(run_id)))
            except HarnessError as exc:
                return _error(
                    _status_for_code(exc.code), exc.code, exc.message
                )
            if not known:
                return _error(
                    404,
                    "run_not_found",
                    f"run {run_id} not found",
                )

        try:
            outcome = await _resolve(runtime.interrupt(run_id, body))
        except HarnessError as exc:
            return _error(
                _status_for_code(exc.code), exc.code, exc.message
            )

        if not isinstance(outcome, dict):
            return _error(
                500,
                "internal_error",
                "runtime interrupt returned a non-structured outcome",
            )
        if outcome.get("status") == "rejected":
            code = str(outcome.get("reason") or "interrupt_rejected")
            return _error(
                _status_for_code(code),
                code,
                f"interrupt rejected: {code}",
                data=outcome,
            )
        return JSONResponse(status_code=200, content=outcome)

    return application


__all__ = ["create_app"]
