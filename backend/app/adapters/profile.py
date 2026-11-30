from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from app.adapters.base import AdapterError, PointConfig

PROTOCOLS = frozenset({"rtsp", "file", "mqtt", "http_json", "modbus_tcp", "simulated"})
CAPABILITIES = frozenset({
    "device.describe", "device.health", "video.frame", "video.stream", "video.ptz",
    "telemetry.read", "telemetry.subscribe", "actuator.write", "alarm.notify",
})
# 词表保留但本轮不实现的能力；画像声明这些能力会被拒绝。
RESERVED_CAPABILITIES = frozenset({"video.ptz"})
DIRECTIONS = frozenset({"read", "write"})


@dataclass(frozen=True)
class ValidatedProfile:
    protocol: str
    endpoint: str
    capabilities: frozenset[str]
    points: tuple[PointConfig, ...]
    params: dict

    def timeout_ms(self, kind: str) -> int | None:
        raw = self.params.get(f"{kind}_timeout_ms")
        return int(raw) if raw is not None else None


def _fail(field: str, reason: str) -> AdapterError:
    # 错误消息统一为「字段路径: 原因」，便于前端定位到具体字段。
    return AdapterError("profile_invalid", f"{field}: {reason}")


def validate_profile(profile: dict) -> ValidatedProfile:
    if not isinstance(profile, dict):
        raise _fail("profile", "必须是对象")
    if profile.get("schema_version") != 1:
        raise _fail("schema_version", "必须为 1")

    protocol = profile.get("protocol")
    if protocol not in PROTOCOLS:
        raise _fail("protocol", f"不支持 {protocol!r}")

    endpoint = profile.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise _fail("endpoint", "不能为空")
    parts = urlsplit(endpoint)
    # 凭据只能放在 auth_enc 中，不允许出现在 endpoint 里。
    if parts.username or parts.password:
        raise _fail("endpoint", "禁止内嵌凭据，请使用 auth_enc")

    declared = profile.get("capabilities", [])
    if not isinstance(declared, list) or not all(isinstance(c, str) for c in declared):
        raise _fail("capabilities", "必须是字符串数组")
    unknown = [c for c in declared if c not in CAPABILITIES]
    if unknown:
        raise _fail("capabilities", f"未知能力 {unknown[0]!r}")
    reserved = [c for c in declared if c in RESERVED_CAPABILITIES]
    if reserved:
        raise _fail("capabilities", f"能力仅词表保留，本轮不实现 {reserved[0]!r}")

    params = profile.get("params", {})
    if not isinstance(params, dict):
        raise _fail("params", "必须是对象")

    raw_points = profile.get("points", [])
    if not isinstance(raw_points, list):
        raise _fail("points", "必须是数组")
    seen: set[str] = set()
    points: list[PointConfig] = []
    for index, item in enumerate(raw_points):
        key = item.get("key") if isinstance(item, dict) else None
        if not isinstance(key, str) or not key:
            raise _fail(f"points[{index}].key", "不能为空")
        if key in seen:
            raise _fail(f"points[{index}].key", "重复点位")
        seen.add(key)
        direction = item.get("direction", "read")
        if direction not in DIRECTIONS:
            raise _fail(f"points[{index}].direction", "只能是 read/write")
        address = item.get("address", {})
        if not isinstance(address, dict):
            raise _fail(f"points[{index}].address", "必须是对象")
        points.append(PointConfig(
            key=key, direction=direction, address=address,
            data_type=item.get("data_type"), unit=item.get("unit"),
            scale=float(item.get("scale", 1.0)), deadband=float(item.get("deadband", 0.0)),
            enabled=bool(item.get("enabled", True)),
        ))

    return ValidatedProfile(protocol=protocol, endpoint=endpoint.strip(),
                            capabilities=frozenset(declared),
                            points=tuple(points), params=dict(params))
