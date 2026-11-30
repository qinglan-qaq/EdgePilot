"""设备路由；读接口登录可用，写接口 admin/operator。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.base import AdapterError
from app.adapters.profile import validate_profile
from app.api.deps import get_current_user, require_role
from app.core.config import get_settings
from app.core.exceptions import AppError, Unprocessable
from app.core.pagination import PageParams, PageResult
from app.db import get_db
from app.models.user import User
from app.repositories.device_link_repo import DeviceLinkRepo
from app.schemas.common import ok
from app.schemas.device import (
    ConnectionOut,
    ConnectionUpsert,
    DeviceCreate,
    DeviceOut,
    DeviceUpdate,
    ProbeRecordOut,
    ProbeResultOut,
)
from app.services.audit_service import AuditService
from app.services.device_link_service import DeviceLinkService, to_app_error
from app.services.device_service import DeviceService

router = APIRouter(prefix="/devices", tags=["devices"])


def _storage_dir() -> str:
    return get_settings().storage_dir


def _registry():
    from app.adapters import build_default_registry

    return build_default_registry(_storage_dir())


def _service(session: AsyncSession) -> DeviceLinkService:
    return DeviceLinkService(session, _registry(), _storage_dir())


def _client_meta(request: Request) -> tuple[str | None, str | None]:
    ip = request.client.host if request.client else None
    return ip, request.headers.get("user-agent")


async def _audit_device(
    session: AsyncSession,
    request: Request,
    user: User,
    *,
    action: str,
    resource_id: int,
    detail: dict,
) -> None:
    """写设备审计；``commit=False`` 让路由把审计与业务改动一起提交。"""
    ip, user_agent = _client_meta(request)
    await AuditService.write(
        session,
        action=action,
        resource_type="device",
        resource_id=resource_id,
        detail=detail,
        user=user,
        ip=ip,
        user_agent=user_agent,
        commit=False,
    )


async def _active_protocol(repo: DeviceLinkRepo, device_id: int) -> str | None:
    try:
        connection, _ = await repo.active_connection(device_id)
    except AdapterError:
        return None
    return connection.protocol


def _conn_dict(row, points) -> dict:
    return {
        "id": row.id,
        "protocol": row.protocol,
        "endpoint": row.endpoint,
        "capabilities": list(row.capabilities),
        "params": row.params,
        "is_active": row.is_active,
        "has_secret": bool(row.auth_enc),
        "version": row.version,
        "points": points,
    }


@router.get("")
async def list_devices(
    params: PageParams = Depends(),
    node_id: int | None = None,
    status: str | None = None,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    rows, total = await DeviceService(session).list(
        params.page, params.size, node_id=node_id, status=status
    )
    page = PageResult[DeviceOut](
        items=[DeviceOut.model_validate(row) for row in rows],
        total=total,
        page=params.page,
        size=params.size,
    )
    return ok(page.model_dump())


@router.post("")
async def create_device(
    payload: DeviceCreate,
    _: User = Depends(require_role("admin", "operator")),
    session: AsyncSession = Depends(get_db),
) -> dict:
    row = await DeviceService(session).create(
        node_id=payload.node_id,
        name=payload.name,
        kind=payload.kind,
        config=payload.config,
        status=payload.status,
    )
    return ok(DeviceOut.model_validate(row).model_dump())


@router.patch("/{device_id}")
async def update_device(
    device_id: int,
    payload: DeviceUpdate,
    _: User = Depends(require_role("admin", "operator")),
    session: AsyncSession = Depends(get_db),
) -> dict:
    row = await DeviceService(session).update(
        device_id, **payload.model_dump(exclude_unset=True)
    )
    return ok(DeviceOut.model_validate(row).model_dump())


@router.delete("/{device_id}")
async def delete_device(
    device_id: int,
    _: User = Depends(require_role("admin", "operator")),
    session: AsyncSession = Depends(get_db),
) -> dict:
    await DeviceService(session).delete(device_id)
    return ok(None)


@router.put("/{device_id}/connections/{protocol}")
async def upsert_connection(
    device_id: int,
    protocol: str,
    body: ConnectionUpsert,
    request: Request,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("admin")),
) -> dict:
    try:
        profile = validate_profile(body.profile)
    except AdapterError as exc:
        raise to_app_error(exc) from exc
    if profile.protocol != protocol:
        raise Unprocessable("路径协议与画像不一致", detail={"error_code": "profile_invalid"})
    if body.secret:
        # PR1 只存储密文、不注入驱动（spec §5.6）；静默接受会让认证相机「配置成功但探测失败」。
        raise Unprocessable(
            "凭据注入尚未支持（PR2），请使用无认证端点",
            detail={"error_code": "profile_invalid"},
        )
    repo = DeviceLinkRepo(session)
    conn = await repo.upsert_connection(device_id, profile, secret=body.secret)
    points = await repo.points(conn.id)
    await _audit_device(
        session,
        request,
        user,
        action="device.connection.update",
        resource_id=device_id,
        detail={
            "protocol": conn.protocol,
            "endpoint": conn.endpoint,
            "version": conn.version,
            "has_secret": bool(conn.auth_enc),
        },
    )
    await session.commit()
    return ok(ConnectionOut(**_conn_dict(conn, points)))


@router.get("/{device_id}/connections")
async def list_connections(
    device_id: int,
    session: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_user),
) -> dict:
    repo = DeviceLinkRepo(session)
    await repo.devices.get_or_404(device_id)
    rows = await repo.list_connections(device_id)
    items = [
        ConnectionOut(**_conn_dict(row, await repo.points(row.id)))
        for row in rows
    ]
    return ok(items)


@router.delete("/{device_id}/connections/{protocol}")
async def disable_connection(
    device_id: int,
    protocol: str,
    request: Request,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("admin")),
) -> dict:
    repo = DeviceLinkRepo(session)
    await repo.devices.get_or_404(device_id)
    await repo.disable(device_id, protocol)
    await _audit_device(
        session,
        request,
        user,
        action="device.connection.disable",
        resource_id=device_id,
        detail={"protocol": protocol},
    )
    await session.commit()
    return ok(None)


@router.get("/{device_id}/capabilities")
async def device_capabilities(
    device_id: int,
    session: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_user),
) -> dict:
    await DeviceLinkRepo(session).devices.get_or_404(device_id)
    return ok(await _service(session).capabilities(device_id))


@router.post("/{device_id}/probe")
async def probe_device(
    device_id: int,
    request: Request,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("operator", "admin")),
) -> dict:
    repo = DeviceLinkRepo(session)
    await repo.devices.get_or_404(device_id)
    protocol = await _active_protocol(repo, device_id)
    # 探测失败时服务层已写入探测记录并 flush；路由必须在异常分支提交，
    # 否则失败记录与 fail_streak 会被回滚，「连续失败置 offline」永不生效。
    try:
        result = await _service(session).probe(device_id)
    except AppError as exc:
        await _audit_device(
            session,
            request,
            user,
            action="device.probe",
            resource_id=device_id,
            detail={
                "protocol": protocol,
                "ok": False,
                "error_code": (exc.detail or {}).get("error_code"),
                "latency_ms": None,
            },
        )
        await session.commit()
        raise
    await _audit_device(
        session,
        request,
        user,
        action="device.probe",
        resource_id=device_id,
        detail={
            "protocol": protocol,
            "ok": True,
            "error_code": None,
            "latency_ms": result.latency_ms,
        },
    )
    await session.commit()
    return ok(ProbeResultOut(**result.__dict__))


@router.post("/{device_id}/capture")
async def capture_device(
    device_id: int,
    at_ms: int | None = None,
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_role("operator", "admin")),
):
    frame = await _service(session).capture(device_id, at_ms)
    return Response(
        content=frame.data,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/{device_id}/reconnect")
async def reconnect_device(
    device_id: int,
    request: Request,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_role("operator", "admin")),
) -> dict:
    repo = DeviceLinkRepo(session)
    await repo.devices.get_or_404(device_id)
    protocol = await _active_protocol(repo, device_id)
    # reconnect 内部会走 probe，并落一条探测记录；失败分支同样要提交，
    # 审计与 probe 端点保持同一 action，额外标记 reconnect=True。
    try:
        result = await _service(session).reconnect(device_id)
    except AppError as exc:
        await _audit_device(
            session,
            request,
            user,
            action="device.probe",
            resource_id=device_id,
            detail={
                "protocol": protocol,
                "ok": False,
                "error_code": (exc.detail or {}).get("error_code"),
                "latency_ms": None,
                "reconnect": True,
            },
        )
        await session.commit()
        raise
    await _audit_device(
        session,
        request,
        user,
        action="device.probe",
        resource_id=device_id,
        detail={
            "protocol": protocol,
            "ok": True,
            "error_code": None,
            "latency_ms": result.latency_ms,
            "reconnect": True,
        },
    )
    await session.commit()
    return ok(ProbeResultOut(**result.__dict__))


@router.get("/{device_id}/probes")
async def list_probes(
    device_id: int,
    size: int = Query(10, ge=1, le=50),
    session: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_user),
) -> dict:
    repo = DeviceLinkRepo(session)
    await repo.devices.get_or_404(device_id)
    rows = await repo.recent_probes(device_id, limit=size)
    return ok({"items": [ProbeRecordOut.model_validate(row) for row in rows]})
