"""FastAPI control plane (spec §10.2).

Authentication is a Bearer token; only ``/health`` is anonymous.  Every error
uses the ``{code, message, detail, trace_id}`` envelope, including body
validation failures (422).
"""

from __future__ import annotations

import hmac
import logging
import os
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from runtime.barge_in import InterruptRequest
from runtime.models import HarnessError
from workspace.models import HarnessError as WorkspaceHarnessError

from .models import (
    CheckpointRequest,
    CreateRunRequest,
    ReplayRequest,
    ResumeRequest,
    RollbackRequest,
    RunView,
    TraceView,
)
from .service import HarnessControlService

logger = logging.getLogger(__name__)

_STATUS_BY_CODE = {
    "run_not_found": 404,
    "run_terminal": 409,
    "run_exists": 409,
    "conflict": 409,
    "interrupt_conflict": 409,
    "trace_not_found": 404,
    "auth_failed": 401,
    "conflict_not_found": 404,
    "invalid_argument": 422,
    "invalid_config": 422,
    "trace_corrupt": 500,
    "workspace_ops_unavailable": 503,
    "replay_unavailable": 503,
    "internal_error": 500,
}


class AuthError(Exception):
    """Raised when the Bearer token is missing or does not match."""


def _error(
    status_code: int,
    code: str,
    message: str,
    *,
    detail: Any = None,
    trace_id: str | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "code": code,
            "message": message,
            "detail": detail if detail is not None else {},
            "trace_id": trace_id,
        },
    )


def _status_for(code: str) -> int:
    return _STATUS_BY_CODE.get(code, 409)


def create_app(
    service: HarnessControlService, token: str | None = None
) -> FastAPI:
    """Build the control-plane app around ``service``.

    ``token`` falls back to ``HARNESS_CONTROL_TOKEN``.  An unset token fails
    closed: every authenticated route answers 401.
    """
    expected_token = (
        token
        if token is not None
        else os.environ.get("HARNESS_CONTROL_TOKEN", "")
    )
    application = FastAPI(title="OmniHarness control plane", version="0.1.0")
    application.state.service = service
    application.state.token = expected_token

    async def require_auth(
        authorization: Annotated[
            str | None, Header(alias="Authorization")
        ] = None,
    ) -> None:
        scheme, _, value = (authorization or "").partition(" ")
        try:
            matched = bool(value) and hmac.compare_digest(
                value.encode("utf-8"), expected_token.encode("utf-8")
            )
        except (UnicodeEncodeError, TypeError):
            matched = False
        if scheme.lower() != "bearer" or not matched:
            raise AuthError("invalid or missing bearer token")

    @application.exception_handler(AuthError)
    async def auth_error_handler(
        request: Request, exc: AuthError
    ) -> JSONResponse:
        return _error(401, "unauthorized", str(exc))

    @application.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return _error(
            422,
            "invalid_argument",
            "request validation failed",
            detail={"errors": jsonable_encoder(exc.errors())},
        )

    @application.exception_handler(HarnessError)
    async def harness_error_handler(
        request: Request, exc: HarnessError
    ) -> JSONResponse:
        run_id = (exc.detail or {}).get("run_id")
        if not isinstance(run_id, str):
            path_run_id = request.path_params.get("run_id")
            run_id = path_run_id if isinstance(path_run_id, str) else None
        trace_id = (
            service.trace_id_for(run_id) if isinstance(run_id, str) else None
        )
        status_code = _status_for(exc.code)
        if request.url.path.startswith(("/internal/", "/ws/sync/")):
            # Co-hosted sync gateway: keep the standalone gateway's status
            # semantics (e.g. *_not_found -> 404, quota_exceeded -> 413).
            from workspace.sync_server import sync_http_status

            status_code = sync_http_status(exc.code)
        return _error(
            status_code,
            exc.code,
            exc.message,
            detail=exc.detail,
            trace_id=trace_id,
        )

    # The sync gateway raises ``workspace.models.HarnessError``, which is a
    # distinct class from the runtime one above.  Without this handler a mounted
    # sync route would fall through to the catch-all 500.
    @application.exception_handler(WorkspaceHarnessError)
    async def sync_harness_error_handler(
        request: Request, exc: WorkspaceHarnessError
    ) -> JSONResponse:
        status_code = _status_for(exc.code)
        if request.url.path.startswith(("/internal/", "/ws/sync/")):
            from workspace.sync_server import sync_http_status

            status_code = sync_http_status(exc.code)
        return _error(
            status_code,
            exc.code,
            exc.message,
            detail=exc.detail,
        )

    @application.exception_handler(Exception)
    async def unhandled_error_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        logger.exception("unhandled control-plane error")
        run_id = request.path_params.get("run_id")
        trace_id = (
            service.trace_id_for(run_id) if isinstance(run_id, str) else None
        )
        return _error(
            500,
            "internal_error",
            "internal server error",
            trace_id=trace_id,
        )

    @application.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.post(
        "/api/v1/runs",
        response_model=RunView,
        status_code=202,
        dependencies=[Depends(require_auth)],
    )
    async def create_run(body: CreateRunRequest) -> RunView:
        return await service.create(body)

    @application.get(
        "/api/v1/runs",
        response_model=list[RunView],
        dependencies=[Depends(require_auth)],
    )
    async def list_runs(
        limit: int = Query(200, ge=1, le=1000),
    ) -> list[RunView]:
        return await service.list(limit)

    @application.get(
        "/api/v1/runs/{run_id}/trace",
        response_model=TraceView,
        dependencies=[Depends(require_auth)],
    )
    async def get_run_trace(run_id: str) -> TraceView:
        return await service.trace(run_id)

    @application.get(
        "/api/v1/runs/{run_id}/workspace/diff",
        dependencies=[Depends(require_auth)],
    )
    async def get_run_diff(
        run_id: str, from_hash: str, to_hash: str
    ) -> dict[str, Any]:
        return await service.diff(run_id, from_hash, to_hash)

    @application.get(
        "/api/v1/workspaces/{workspace_id}/checkpoints",
        dependencies=[Depends(require_auth)],
    )
    async def list_checkpoints(workspace_id: str) -> Any:
        data = await service.checkpoints(workspace_id)
        if isinstance(data, dict):
            return data
        return {"checkpoints": data}

    @application.post(
        "/api/v1/workspaces/{workspace_id}/checkpoints",
        dependencies=[Depends(require_auth)],
    )
    async def create_checkpoint(
        workspace_id: str, body: CheckpointRequest
    ) -> Any:
        return await service.checkpoint(workspace_id, body.step_id)

    @application.post(
        "/api/v1/workspaces/{workspace_id}/rollback",
        dependencies=[Depends(require_auth)],
    )
    async def rollback_workspace(
        workspace_id: str, body: RollbackRequest
    ) -> Any:
        return await service.rollback(workspace_id, body.step_id)

    @application.post(
        "/api/v1/runs/{run_id}/replay",
        dependencies=[Depends(require_auth)],
    )
    async def replay_run(run_id: str, body: ReplayRequest) -> dict[str, Any]:
        return await service.replay(run_id, body.mode, body.llm_mode)

    @application.get(
        "/api/v1/runs/{run_id}",
        response_model=RunView,
        dependencies=[Depends(require_auth)],
    )
    async def get_run(run_id: str) -> RunView:
        return await service.get(run_id)

    @application.post(
        "/api/v1/runs/{run_id}/pause",
        response_model=RunView,
        dependencies=[Depends(require_auth)],
    )
    async def pause_run(run_id: str) -> RunView:
        return await service.pause(run_id)

    @application.post(
        "/api/v1/runs/{run_id}/resume",
        response_model=RunView,
        dependencies=[Depends(require_auth)],
    )
    async def resume_run(
        run_id: str, body: ResumeRequest | None = None
    ) -> RunView:
        human_input = body.human_input if body is not None else None
        return await service.resume(run_id, human_input)

    @application.post(
        "/api/v1/runs/{run_id}/cancel",
        response_model=RunView,
        dependencies=[Depends(require_auth)],
    )
    async def cancel_run(run_id: str) -> RunView:
        return await service.cancel(run_id)

    @application.post(
        "/api/v1/runs/{run_id}/interrupt",
        dependencies=[Depends(require_auth)],
    )
    async def interrupt_run(
        run_id: str, body: InterruptRequest
    ) -> JSONResponse:
        outcome = await service.interrupt(run_id, body)
        if not isinstance(outcome, dict):
            return _error(
                500,
                "internal_error",
                "runtime interrupt returned a non-structured outcome",
                trace_id=service.trace_id_for(run_id),
            )
        if outcome.get("status") == "rejected":
            code = str(outcome.get("reason") or "interrupt_rejected")
            return _error(
                _status_for(code),
                code,
                f"interrupt rejected: {code}",
                detail=outcome,
                trace_id=service.trace_id_for(run_id),
            )
        return JSONResponse(status_code=200, content=outcome)

    return application


__all__ = ["AuthError", "create_app"]
