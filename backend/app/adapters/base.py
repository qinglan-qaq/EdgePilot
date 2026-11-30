from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import ClassVar, Literal

ERROR_HTTP_STATUS = {
    "capability_not_supported": 409,
    "connection_not_configured": 409,
    "connection_disabled": 409,
    "profile_invalid": 422,
    "point_not_found": 422,
    "value_out_of_range": 422,
    "probe_auth_failed": 502,
    "codec_unsupported": 502,
    "capture_failed": 502,
    "protocol_error": 502,
    "write_rejected": 502,
    "probe_unreachable": 504,
    "probe_timeout": 504,
    "circuit_open": 503,
}

# 超时预算按动作类型换算成对应错误码；捕获类超时归入 capture_failed（spec §5.4 未单列 capture_timeout）。
TIMEOUT_CODES = {"probe": "probe_timeout", "capture": "capture_failed",
                 "read": "protocol_error", "write": "write_rejected"}
DEFAULT_TIMEOUT_MS = {"probe": 5000, "capture": 8000, "read": 3000, "write": 5000}

QUALITIES = ("good", "uncertain", "bad")
CONDITIONS = ("ok", "failure", "check", "out_of_spec", "maintenance")


class AdapterError(Exception):
    def __init__(self, code: str, message: str | None = None) -> None:
        if code not in ERROR_HTTP_STATUS:
            raise ValueError(f"未知错误码: {code}")
        self.code = code
        self.message = message or code
        self.http_status = ERROR_HTTP_STATUS[code]
        super().__init__(self.message)


@dataclass(frozen=True)
class Reading:
    point: str
    value: float | int | str | bool
    quality: Literal["good", "uncertain", "bad"]
    unit: str | None
    observed_at: datetime
    seq: int | None = None

    def __post_init__(self) -> None:
        if self.quality not in QUALITIES:
            raise ValueError(f"quality 非法: {self.quality}")
        if self.observed_at.tzinfo is None:
            raise ValueError("observed_at 必须带时区")


@dataclass(frozen=True)
class Frame:
    data: bytes
    captured_at: datetime
    width: int | None = None
    height: int | None = None


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    condition: str = "ok"
    error_code: str | None = None
    width: int | None = None
    height: int | None = None
    codec: str | None = None
    fps: float | None = None
    bitrate: int | None = None
    latency_ms: int | None = None


@dataclass(frozen=True)
class PointConfig:
    key: str
    direction: Literal["read", "write"] = "read"
    address: dict = field(default_factory=dict)
    data_type: str | None = None
    unit: str | None = None
    scale: float = 1.0
    deadband: float = 0.0
    enabled: bool = True


@dataclass(frozen=True)
class ConnectionConfig:
    device_id: int
    protocol: str
    endpoint: str
    secret: str | None
    params: dict
    points: tuple[PointConfig, ...]
    capabilities: frozenset[str]

    def timeout_s(self, kind: str) -> float:
        raw = self.params.get(f"{kind}_timeout_ms", DEFAULT_TIMEOUT_MS[kind])
        return float(raw) / 1000.0


class BaseDriver(ABC):
    protocol: ClassVar[str]
    capabilities: ClassVar[frozenset[str]] = frozenset()

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def require(self, capability: str) -> None:
        if not self.supports(capability):
            raise AdapterError("capability_not_supported", capability)

    def _require_declared(self, cfg: ConnectionConfig, capability: str) -> None:
        # 设备实际能力 = 协议支持能力 ∩ 画像声明能力（spec §5.2）：
        # 驱动支持但设备画像未声明的能力同样拒绝，不做猜测与降级。
        # 这是调用前的路由校验（返回 409），不代表设备故障，不应计入 fail_streak。
        if not self.supports(capability) or capability not in cfg.capabilities:
            raise AdapterError("capability_not_supported", capability)

    async def describe(self) -> dict:
        return {"protocol": self.protocol, "capabilities": sorted(self.capabilities)}

    async def probe(self, cfg: ConnectionConfig) -> ProbeResult:
        self._require_declared(cfg, "device.health")
        return await self._guard(cfg, "probe", self._probe)

    async def capture(self, cfg: ConnectionConfig, at_ms: int | None = None) -> Frame:
        self._require_declared(cfg, "video.frame")
        return await self._guard(cfg, "capture", lambda c: self._capture(c, at_ms))

    # 以下入口与 probe/capture 同构：先做「协议能力 ∩ 画像声明」门禁（409），
    # 再进 _guard 统一超时与错误分类；子类只实现对应的 _xxx 钩子。

    async def stream(self, cfg: ConnectionConfig) -> dict:
        self._require_declared(cfg, "video.stream")
        return await self._guard(cfg, "read", self._stream)  # type: ignore[return-value]

    async def read(self, cfg: ConnectionConfig, points: list[str]) -> list[Reading]:
        self._require_declared(cfg, "telemetry.read")
        return await self._guard(  # type: ignore[return-value]
            cfg, "read", lambda c: self._read(c, points))

    async def subscribe(self, cfg: ConnectionConfig, points: list[str]) -> AsyncIterator[Reading]:
        # 订阅是采样流而不是单次请求：保持异步生成器签名，调用方用 async for 消费。
        self._require_declared(cfg, "telemetry.subscribe")
        async for reading in self._subscribe(cfg, points):
            yield reading

    async def write(self, cfg: ConnectionConfig, point: str, value: object) -> dict:
        self._require_declared(cfg, "actuator.write")
        return await self._guard(  # type: ignore[return-value]
            cfg, "write", lambda c: self._write(c, point, value))

    async def notify(self, cfg: ConnectionConfig, payload: dict) -> dict:
        self._require_declared(cfg, "alarm.notify")
        return await self._guard(  # type: ignore[return-value]
            cfg, "write", lambda c: self._notify(c, payload))

    async def reconnect(self, cfg: ConnectionConfig) -> None:
        return None

    async def _guard(self, cfg: ConnectionConfig, kind: str,
                     call: Callable[[ConnectionConfig], object]):
        cm = asyncio.timeout(cfg.timeout_s(kind))
        try:
            async with cm:
                return await call(cfg)  # type: ignore[misc]
        except TimeoutError as exc:
            # 内建 TimeoutError 也可能来自驱动内部（如 socket 超时），
            # 只有预算到期才归为对应动作的超时码，其余按协议错误处理。
            if cm.expired():
                raise AdapterError(TIMEOUT_CODES[kind], f"{kind} 超时") from exc
            raise AdapterError("protocol_error", str(exc)) from exc
        except AdapterError:
            raise
        except ValueError as exc:
            raise AdapterError("protocol_error", str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - 驱动内部异常统一分类
            raise AdapterError("protocol_error", str(exc)) from exc

    @abstractmethod
    async def _probe(self, cfg: ConnectionConfig) -> ProbeResult: ...

    async def _capture(self, cfg: ConnectionConfig, at_ms: int | None) -> Frame:
        raise AdapterError("capability_not_supported", "video.frame")

    async def _stream(self, cfg: ConnectionConfig) -> dict:
        raise AdapterError("capability_not_supported", "video.stream")

    async def _read(self, cfg: ConnectionConfig, points: list[str]) -> list[Reading]:
        raise AdapterError("capability_not_supported", "telemetry.read")

    async def _subscribe(self, cfg: ConnectionConfig,
                         points: list[str]) -> AsyncIterator[Reading]:
        # 不可达 yield 让本方法成为异步生成器；否则 async for 无法消费协程。
        if False:  # pragma: no cover
            yield
        raise AdapterError("capability_not_supported", "telemetry.subscribe")

    async def _write(self, cfg: ConnectionConfig, point: str, value: object) -> dict:
        raise AdapterError("capability_not_supported", "actuator.write")

    async def _notify(self, cfg: ConnectionConfig, payload: dict) -> dict:
        raise AdapterError("capability_not_supported", "alarm.notify")
