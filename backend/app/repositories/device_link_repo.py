"""设备接入连接与点位仓储。

租户一律通过 ``get_tenant_id()`` 获取：读查询走 ``BaseRepository.select`` 的
自动租户过滤，插入行时显式写入 ``tenant_id``。
"""

from __future__ import annotations

from cryptography.fernet import InvalidToken
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.base import AdapterError, ConnectionConfig, PointConfig
from app.adapters.profile import ValidatedProfile
from app.core.crypto import decrypt_key, encrypt_key
from app.core.tenancy import get_tenant_id
from app.models.device_link import DeviceConnection, DevicePoint, DeviceProbeResult
from app.repositories.base import BaseRepository
from app.repositories.device_repo import DeviceRepo

# 省略 secret 与显式传 None 语义不同：前者保留旧凭据，后者要求清空。
_UNSET = object()


class DeviceLinkRepo(BaseRepository[DeviceConnection]):
    """连接与点位的读写入口；``devices`` 供服务层复用设备租户内查找。"""

    model = DeviceConnection

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)
        self.devices = DeviceRepo(session)

    async def upsert_connection(
        self, device_id: int, profile: ValidatedProfile, *, secret: str | None | object = _UNSET
    ) -> DeviceConnection:
        """按 ``(device_id, protocol)`` 新建或更新连接，并整体替换点位。

        PUT 语义：调用本方法即视为「配置并启用」，因此 ``is_active`` 一律置
        ``True``；更新时 ``version`` 自增。``secret`` 省略时保留已有
        ``auth_enc``（新建则保持 None），显式传 ``None`` / 空串表示清空凭据，
        传字符串则加密后写入。

        upsert 前先用 ``self.devices.get_or_404`` 校验设备存在且属于当前租户，
        避免产生孤儿或跨租户连接。整个过程只 flush，提交时机由调用方决定。
        """
        await self.devices.get_or_404(device_id)
        row = await self.session.scalar(
            self.select(
                DeviceConnection.device_id == device_id,
                DeviceConnection.protocol == profile.protocol,
            )
        )
        payload = {
            "endpoint": profile.endpoint,
            "params": profile.params,
            "capabilities": sorted(profile.capabilities),
            "is_active": True,
        }
        # 只有显式提供 secret 时才改写 auth_enc，否则保留原值（新建行即为 None）。
        if secret is not _UNSET:
            payload["auth_enc"] = encrypt_key(secret) if secret else None
        if row is None:
            row = DeviceConnection(
                tenant_id=get_tenant_id(),
                device_id=device_id,
                protocol=profile.protocol,
                **payload,
            )
            self.session.add(row)
        else:
            for key, value in payload.items():
                setattr(row, key, value)
            row.version += 1
            await self.session.execute(
                delete(DevicePoint).where(
                    DevicePoint.connection_id == row.id,
                    DevicePoint.tenant_id == get_tenant_id(),
                )
            )
        await self.session.flush()

        for point in profile.points:
            self.session.add(
                DevicePoint(
                    tenant_id=get_tenant_id(),
                    connection_id=row.id,
                    key=point.key,
                    direction=point.direction,
                    address=point.address,
                    data_type=point.data_type,
                    unit=point.unit,
                    scale=point.scale,
                    deadband=point.deadband,
                    enabled=point.enabled,
                )
            )
        await self.session.flush()
        return row

    async def active_connection(
        self, device_id: int
    ) -> tuple[DeviceConnection, list[DevicePoint]]:
        """取设备当前启用的连接及点位。

        完全没有连接记录与「有记录但全部停用」需要区分错误码，前者说明设备
        尚未配置接入，后者说明接入被显式停用。
        """
        row = await self.session.scalar(
            self.select(
                DeviceConnection.device_id == device_id,
                DeviceConnection.is_active.is_(True),
            )
            .order_by(DeviceConnection.id)
            .limit(1)
        )
        if row is not None:
            return row, await self.points(row.id)
        if await self.count(DeviceConnection.device_id == device_id) == 0:
            raise AdapterError("connection_not_configured", "设备未配置连接")
        raise AdapterError("connection_disabled", "设备连接已停用")

    async def list_connections(self, device_id: int) -> list[DeviceConnection]:
        """列出设备名下全部连接（含已停用），按创建顺序返回。"""
        rows = await self.session.scalars(
            self.select(DeviceConnection.device_id == device_id).order_by(DeviceConnection.id)
        )
        return list(rows.all())

    async def recent_probes(self, device_id: int, limit: int = 10) -> list[DeviceProbeResult]:
        """按探测时间倒序返回设备最近的探测记录。"""
        rows = await self.session.scalars(
            select(DeviceProbeResult)
            .where(
                DeviceProbeResult.tenant_id == get_tenant_id(),
                DeviceProbeResult.device_id == device_id,
            )
            .order_by(DeviceProbeResult.checked_at.desc(), DeviceProbeResult.id.desc())
            .limit(limit)
        )
        return list(rows.all())

    async def points(self, connection_id: int) -> list[DevicePoint]:
        """按连接取点位，顺序与画像声明一致（自增 id 升序）。"""
        rows = await self.session.scalars(
            select(DevicePoint)
            .where(
                DevicePoint.tenant_id == get_tenant_id(),
                DevicePoint.connection_id == connection_id,
            )
            .order_by(DevicePoint.id)
        )
        return list(rows.all())

    async def disable(self, device_id: int, protocol: str) -> None:
        """停用指定协议的连接；不存在时静默返回，由查询侧报错。"""
        row = await self.session.scalar(
            self.select(
                DeviceConnection.device_id == device_id,
                DeviceConnection.protocol == protocol,
            )
        )
        if row is None:
            return
        row.is_active = False
        await self.session.flush()

    def to_config(
        self, connection: DeviceConnection, points: list[DevicePoint]
    ) -> ConnectionConfig:
        """把库内连接与点位装配成驱动可用的 ``ConnectionConfig``。"""
        secret = None
        if connection.auth_enc:
            try:
                secret = decrypt_key(connection.auth_enc)
            except InvalidToken as exc:
                # 密钥轮换/密文损坏属于配置错误，不能静默降级为匿名访问。
                raise AdapterError("connection_not_configured", "连接凭据解密失败") from exc
        return ConnectionConfig(
            device_id=connection.device_id,
            protocol=connection.protocol,
            endpoint=connection.endpoint,
            secret=secret,
            params=connection.params,
            points=tuple(
                PointConfig(
                    key=point.key,
                    direction=point.direction,
                    address=point.address,
                    data_type=point.data_type,
                    unit=point.unit,
                    scale=point.scale,
                    deadband=point.deadband,
                    enabled=point.enabled,
                )
                for point in points
            ),
            capabilities=frozenset(connection.capabilities or ()),
        )
