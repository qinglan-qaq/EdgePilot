from __future__ import annotations

import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.adapters.base import AdapterError, PointConfig

PROTOCOLS = frozenset({"rtsp", "file", "mqtt", "http_json", "modbus_tcp", "simulated"})
CAPABILITIES = frozenset({
    "device.describe", "device.health", "video.frame", "video.stream", "video.ptz",
    "telemetry.read", "telemetry.subscribe", "actuator.write", "alarm.notify",
})
DIRECTIONS = frozenset({"read", "write"})

# 无 scheme 的 endpoint（如 mqtt/modbus）会被 urlsplit 误判，需要正则兜底识别 userinfo。
CREDENTIAL_USERINFO = re.compile(r"[^/@\s:]+:[^/@\s]+@")
# 查询串里的明文凭据同样不允许。
CREDENTIAL_QUERY = re.compile(r"(?i)(password|passwd|pwd|token|secret)\s*=")
# params 内嵌凭据与 endpoint 明文凭据同罪：PR1 只允许无认证端点。
CREDENTIAL_KEYS = frozenset({"password", "passwd", "pwd", "token", "secret"})


@dataclass(frozen=True)
class ValidatedProfile:
    protocol: str
    endpoint: str
    capabilities: frozenset[str]
    points: tuple[PointConfig, ...]
    params: dict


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
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        raise _fail("endpoint", "URL 格式非法") from None
    # 凭据只能放在 auth_enc 中，不允许出现在 endpoint 里。
    if (parts.username or parts.password
            or CREDENTIAL_USERINFO.search(endpoint)
            or CREDENTIAL_QUERY.search(endpoint)):
        raise _fail("endpoint", "禁止内嵌凭据，请使用 auth_enc")

    # PR1 的 scheme 白名单：rtsp/file 严格校验，simulated 不校验，
    # 其余协议只要求非空（PR2/PR3 再细化各自的连接串格式）。
    scheme = parts.scheme.lower()
    if protocol == "rtsp":
        if scheme not in {"rtsp", "rtsps"} or not parts.hostname:
            raise _fail("endpoint", "rtsp 协议要求 rtsp:// 或 rtsps:// 且包含主机名")
    elif protocol == "file":
        if "://" in endpoint or not os.path.isabs(endpoint):
            raise _fail("endpoint", "file 协议要求绝对路径且不能包含 ://")

    declared = profile.get("capabilities", [])
    if not isinstance(declared, list) or not all(isinstance(c, str) for c in declared):
        raise _fail("capabilities", "必须是字符串数组")
    unknown = [c for c in declared if c not in CAPABILITIES]
    if unknown:
        raise _fail("capabilities", f"未知能力 {unknown[0]!r}")

    params = profile.get("params", {})
    if not isinstance(params, dict):
        raise _fail("params", "必须是对象")
    if any(str(key).lower() in CREDENTIAL_KEYS for key in params):
        raise AdapterError("profile_invalid", "params: 禁止内嵌凭据")
    # 超时预算直接参与 float() 换算，非数字/非正数会导致运行期 500 或负超时。
    for key, value in params.items():
        if key.endswith("_timeout_ms"):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise _fail(key, "必须是正数")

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
        scale = item.get("scale", 1.0)
        if isinstance(scale, bool) or not isinstance(scale, (int, float)):
            raise _fail(f"points[{index}].scale", "必须是数字")
        deadband = item.get("deadband", 0.0)
        if isinstance(deadband, bool) or not isinstance(deadband, (int, float)):
            raise _fail(f"points[{index}].deadband", "必须是数字")
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            raise _fail(f"points[{index}].enabled", "必须是布尔值")
        points.append(PointConfig(
            key=key, direction=direction, address=address,
            data_type=item.get("data_type"), unit=item.get("unit"),
            scale=float(scale), deadband=float(deadband), enabled=enabled,
        ))

    return ValidatedProfile(protocol=protocol, endpoint=endpoint.strip(),
                            capabilities=frozenset(declared),
                            points=tuple(points), params=dict(params))
