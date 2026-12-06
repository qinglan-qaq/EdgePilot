"""Harness API：EdgePilot 对 ``harness-control`` 的租户内代理。

``HARNESS_ENABLED=false`` 时依赖门禁直接 404 ``harness_disabled``，不构造任何
HTTP 客户端；读接口任意登录角色可用，写接口限 admin/operator。
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, Path, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_role
from app.core.config import get_settings
from app.core.exceptions import NotFound
from app.db import get_db
from app.harness.client import HarnessControlClient
from app.schemas.common import ok
from app.schemas.harness import (
    WORKSPACE_ID_PATTERN,
    CreateRunRequest,
    InterruptRequest,
    ReplayRequest,
    ResumeRequest,
    RollbackWorkspaceRequest,
)
from app.services.harness_service import HarnessService

router = APIRouter(prefix="/harness", tags=["harness"])

WRITE_ROLES = ("admin", "operator")


def _client_meta(request: Request) -> tuple[str | None, str | None]:
    ip = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")
    # audit_logs.user_agent 是 String(255)；截断避免审计写入失败回滚会话。
    return ip, user_agent[:255] if user_agent else None


async def get_harness_client() -> AsyncIterator[HarnessControlClient]:
    """按请求构造控制面客户端；关闭开关时绝不触碰 httpx。"""
    settings = get_settings()
    if not settings.harness_enabled:
        raise NotFound("harness_disabled")
    client = HarnessControlClient(
        settings.harness_control_url,
        settings.harness_control_token,
        settings.harness_control_timeout_s,
    )
    try:
        yield client
    finally:
        await client.close()


def _dump(status) -> dict:
    return status.model_dump(mode="json")


@router.post("/runs")
async def create_run(
    payload: CreateRunRequest,
    request: Request,
    user=Depends(require_role(*WRITE_ROLES)),
    session: AsyncSession = Depends(get_db),
    client=Depends(get_harness_client),
) -> dict:
    ip, user_agent = _client_meta(request)
    row, data = await HarnessService(session, client).create(
        payload, user=user, ip=ip, user_agent=user_agent
    )
    return ok(_dump(HarnessService._status_response(row, data)))


@router.get("/runs")
async def list_runs(
    limit: int = Query(20, ge=1, le=100),
    _=Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
    client=Depends(get_harness_client),
) -> dict:
    statuses = await HarnessService(session, client).list(limit=limit)
    return ok([_dump(item) for item in statuses])


@router.get("/runs/{run_id}")
async def get_run(
    run_id: str,
    _=Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
    client=Depends(get_harness_client),
) -> dict:
    status = await HarnessService(session, client).get(run_id)
    return ok(_dump(status))


@router.post("/runs/{run_id}/pause")
async def pause_run(
    run_id: str,
    request: Request,
    user=Depends(require_role(*WRITE_ROLES)),
    session: AsyncSession = Depends(get_db),
    client=Depends(get_harness_client),
) -> dict:
    ip, user_agent = _client_meta(request)
    status = await HarnessService(session, client).pause(
        run_id, user=user, ip=ip, user_agent=user_agent
    )
    return ok(_dump(status))


@router.post("/runs/{run_id}/resume")
async def resume_run(
    run_id: str,
    request: Request,
    payload: ResumeRequest | None = None,
    user=Depends(require_role(*WRITE_ROLES)),
    session: AsyncSession = Depends(get_db),
    client=Depends(get_harness_client),
) -> dict:
    ip, user_agent = _client_meta(request)
    human_input = payload.human_input if payload is not None else None
    status = await HarnessService(session, client).resume(
        run_id,
        human_input,
        user=user,
        ip=ip,
        user_agent=user_agent,
    )
    return ok(_dump(status))


@router.post("/runs/{run_id}/cancel")
async def cancel_run(
    run_id: str,
    request: Request,
    user=Depends(require_role(*WRITE_ROLES)),
    session: AsyncSession = Depends(get_db),
    client=Depends(get_harness_client),
) -> dict:
    ip, user_agent = _client_meta(request)
    status = await HarnessService(session, client).cancel(
        run_id, user=user, ip=ip, user_agent=user_agent
    )
    return ok(_dump(status))


@router.post("/runs/{run_id}/interrupt")
async def interrupt_run(
    run_id: str,
    payload: InterruptRequest,
    request: Request,
    user=Depends(require_role(*WRITE_ROLES)),
    session: AsyncSession = Depends(get_db),
    client=Depends(get_harness_client),
) -> dict:
    ip, user_agent = _client_meta(request)
    data = await HarnessService(session, client).interrupt(
        run_id, payload, user=user, ip=ip, user_agent=user_agent
    )
    return ok(data)


@router.get("/runs/{run_id}/trace")
async def get_trace(
    run_id: str,
    _=Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
    client=Depends(get_harness_client),
) -> dict:
    return ok(await HarnessService(session, client).trace(run_id))


@router.get("/runs/{run_id}/workspace/diff")
async def get_diff(
    run_id: str,
    from_hash: str = Query(..., min_length=1),
    to_hash: str = Query(..., min_length=1),
    _=Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
    client=Depends(get_harness_client),
) -> dict:
    return ok(
        await HarnessService(session, client).diff(run_id, from_hash, to_hash)
    )


@router.post("/runs/{run_id}/replay")
async def replay_run(
    run_id: str,
    payload: ReplayRequest,
    request: Request,
    user=Depends(require_role(*WRITE_ROLES)),
    session: AsyncSession = Depends(get_db),
    client=Depends(get_harness_client),
) -> dict:
    ip, user_agent = _client_meta(request)
    return ok(
        await HarnessService(session, client).replay(
            run_id, payload, user=user, ip=ip, user_agent=user_agent
        )
    )


@router.get("/workspaces/{workspace_id}/checkpoints")
async def get_checkpoints(
    workspace_id: str = Path(..., pattern=WORKSPACE_ID_PATTERN),
    _=Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
    client=Depends(get_harness_client),
) -> dict:
    return ok(
        await HarnessService(session, client).checkpoints(workspace_id)
    )


@router.post("/workspaces/{workspace_id}/rollback")
async def rollback_workspace(
    payload: RollbackWorkspaceRequest,
    request: Request,
    workspace_id: str = Path(..., pattern=WORKSPACE_ID_PATTERN),
    user=Depends(require_role(*WRITE_ROLES)),
    session: AsyncSession = Depends(get_db),
    client=Depends(get_harness_client),
) -> dict:
    ip, user_agent = _client_meta(request)
    return ok(
        await HarnessService(session, client).rollback(
            workspace_id,
            payload.step_id,
            user=user,
            ip=ip,
            user_agent=user_agent,
        )
    )
