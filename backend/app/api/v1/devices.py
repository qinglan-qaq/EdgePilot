"""设备路由；读接口登录可用，写接口 admin/operator。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Response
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


def _conn_dict(row) -> dict:
    return {
        "id": row.id,
        "protocol": row.protocol,
        "endpoint": row.endpoint,
        "capabilities": list(row.capabilities),
        "params": row.params,
        "is_active": row.is_active,
        "has_secret": bool(row.auth_enc),
        "version": row.version,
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
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_role("admin")),
) -> dict:
    try:
        profile = validate_profile(body.profile)
    except AdapterError as exc:
        raise to_app_error(exc) from exc
    if profile.protocol != protocol:
        raise Unprocessable("路径协议与画像不一致")
    conn = await DeviceLinkRepo(session).upsert_connection(
        device_id, profile, secret=body.secret
    )
    await session.commit()
    return ok(ConnectionOut(**_conn_dict(conn)))


@router.get("/{device_id}/connections")
async def list_connections(
    device_id: int,
    session: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_user),
) -> dict:
    rows = await DeviceLinkRepo(session).list_connections(device_id)
    return ok([ConnectionOut(**_conn_dict(row)) for row in rows])


@router.get("/{device_id}/capabilities")
async def device_capabilities(
    device_id: int,
    session: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_user),
) -> dict:
    return ok(await _service(session).capabilities(device_id))


@router.post("/{device_id}/probe")
async def probe_device(
    device_id: int,
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_role("operator", "admin")),
) -> dict:
    # 探测失败时服务层已写入探测记录并 flush；路由必须在异常分支提交，
    # 否则失败记录与 fail_streak 会被回滚，「连续失败置 offline」永不生效。
    try:
        result = await _service(session).probe(device_id)
    except AppError:
        await session.commit()
        raise
    await session.commit()
    return ok(ProbeResultOut(**result.__dict__))


@router.post("/{device_id}/capture")
async def capture_device(
    device_id: int,
    at_ms: int | None = None,
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_role("operator", "admin")),
):
    try:
        frame = await _service(session).capture(device_id, at_ms)
    except AppError:
        await session.commit()
        raise
    await session.commit()
    return Response(
        content=frame.data,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/{device_id}/reconnect")
async def reconnect_device(
    device_id: int,
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_role("operator", "admin")),
) -> dict:
    # reconnect 内部会走 probe；失败分支同样要提交已 flush 的探测记录。
    try:
        result = await _service(session).reconnect(device_id)
    except AppError:
        await session.commit()
        raise
    await session.commit()
    return ok(ProbeResultOut(**result.__dict__))


@router.get("/{device_id}/probes")
async def list_probes(
    device_id: int,
    size: int = 10,
    session: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_user),
) -> dict:
    rows = await DeviceLinkRepo(session).recent_probes(device_id, limit=min(size, 50))
    return ok({"items": [ProbeRecordOut.model_validate(row) for row in rows]})
