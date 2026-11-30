"""设备接入探测编排：驱动调用、状态回写与探测记录。

服务层只负责编排与落库，事务提交交给路由层。所有对外的 ``AdapterError``
（含连接未配置、连接停用、协议未注册等配置类错误）统一经 ``to_app_error``
映射为 ``AppError``；``NotFound`` 由仓储以 ``AppError`` 子类自行抛出。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.base import AdapterError, Frame, ProbeResult
from app.adapters.policy import ensure_target_allowed
from app.adapters.registry import AdapterRegistry
from app.core.config import get_settings
from app.core.exceptions import (
    BadGateway,
    Conflict,
    GatewayTimeout,
    ServiceUnavailable,
    Unprocessable,
)
from app.models.device import Device
from app.models.device_link import DeviceProbeResult
from app.repositories.device_link_repo import DeviceLinkRepo

_ERROR_CLASSES = {
    409: Conflict,
    422: Unprocessable,
    502: BadGateway,
    503: ServiceUnavailable,
    504: GatewayTimeout,
}

# 能力门禁在发请求前拒绝，属于配置错误而非设备故障：不写探测记录、不计失败。
_CAPABILITY_NOT_SUPPORTED = "capability_not_supported"


def apply_probe_outcome(device: Device, *, ok: bool) -> None:
    """探测结果 → 设备状态（spec §5.11）。不 commit，由调用方统一提交。"""
    # 人工停用的设备不参与自动状态机，避免被探测结果拉回 online。
    if device.status == "disabled":
        return
    if ok:
        device.status = "online"
        device.last_seen_at = datetime.now(timezone.utc)
        device.fail_streak = 0
        return
    device.fail_streak = (device.fail_streak or 0) + 1
    if device.fail_streak >= 3:
        device.status = "offline"


def to_app_error(exc: AdapterError):
    """驱动错误 → 领域错误；错误码放进 detail，由统一信封落到 data。"""
    cls = _ERROR_CLASSES.get(exc.http_status, BadGateway)
    return cls(exc.message, detail={"error_code": exc.code})


class DeviceLinkService:
    def __init__(self, session: AsyncSession, registry: AdapterRegistry, storage_dir: str) -> None:
        self.session = session
        self.registry = registry
        self.repo = DeviceLinkRepo(session)
        self.storage_dir = storage_dir

    async def _device_and_driver(self, device_id: int):
        device = await self.repo.devices.get_or_404(device_id)
        connection, points = await self.repo.active_connection(device_id)
        cfg = self.repo.to_config(connection, points)
        settings = get_settings()
        # 出站边界统一在拿到连接后、调驱动前校验，避免绕过 API 直接探测任意网段。
        # getaddrinfo 是阻塞调用，必须放到线程里，否则会卡住整个事件循环。
        await asyncio.to_thread(
            ensure_target_allowed,
            cfg.endpoint,
            protocol=cfg.protocol,
            allowed_cidrs=settings.device_allowed_cidrs,
            allow_private=settings.device_adapter_allow_private,
        )
        return device, connection, cfg, self.registry.get(connection.protocol)

    async def probe(self, device_id: int) -> ProbeResult:
        try:
            device, connection, cfg, driver = await self._device_and_driver(device_id)
        except AdapterError as exc:
            raise to_app_error(exc) from exc
        try:
            result = await driver.probe(cfg)
        except AdapterError as exc:
            # 能力缺失是配置错误：不落探测记录、不推进状态机（AC5）。
            if exc.code == _CAPABILITY_NOT_SUPPORTED:
                raise to_app_error(exc) from exc
            await self._record(device, connection.id, ok=False, error=exc)
            raise to_app_error(exc) from exc
        await self._record(device, connection.id, ok=True, result=result)
        return result

    async def capture(self, device_id: int, at_ms: int | None = None) -> Frame:
        try:
            _, _, cfg, driver = await self._device_and_driver(device_id)
            return await driver.capture(cfg, at_ms)
        except AdapterError as exc:
            raise to_app_error(exc) from exc

    async def reconnect(self, device_id: int) -> ProbeResult:
        try:
            _, _, cfg, driver = await self._device_and_driver(device_id)
            await driver.reconnect(cfg)
        except AdapterError as exc:
            # 重连失败不进入探测状态机，避免把链路抖动记成设备故障。
            raise to_app_error(exc) from exc
        return await self.probe(device_id)

    async def capabilities(self, device_id: int) -> list[dict]:
        try:
            connection, _ = await self.repo.active_connection(device_id)
            driver = self.registry.get(connection.protocol)
        except AdapterError as exc:
            raise to_app_error(exc) from exc
        return [{"name": name, "available": driver.supports(name)}
                for name in (connection.capabilities or ())]

    async def _record(self, device: Device, connection_id: int, *, ok: bool,
                      result: ProbeResult | None = None,
                      error: AdapterError | None = None) -> None:
        self.session.add(DeviceProbeResult(
            tenant_id=device.tenant_id, device_id=device.id,
            connection_id=connection_id, capability="device.health",
            ok=ok, condition=(result.condition if result else "failure"),
            error_code=(error.code if error else None),
            error_message=(error.message[:512] if error else None),
            width=result.width if result else None, height=result.height if result else None,
            codec=result.codec if result else None, fps=result.fps if result else None,
            bitrate=result.bitrate if result else None,
            latency_ms=result.latency_ms if result else None,
            checked_at=datetime.now(timezone.utc),
        ))
        apply_probe_outcome(device, ok=ok)
        await self.session.flush()
