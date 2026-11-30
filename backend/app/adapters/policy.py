"""设备目标地址的出站策略。

只做「目标是否允许」这一个判断。DNS 解析仅用于把主机名落到 IP，便于和
``device_allowed_cidrs`` 比对；函数保持同步，调用方在 async 路径上应放进
``asyncio.to_thread``，避免阻塞事件循环。策略 fail closed：白名单为空且未
显式允许内网时，任何可解析主机名都会被拒绝。
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

from app.adapters.base import AdapterError

_IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

# 需要解析主机的协议；其余（file/simulated/mqtt）不建立设备网络连接。
_NETWORK_PROTOCOLS = frozenset({"rtsp", "rtsps", "http_json", "modbus_tcp"})

# allow_private 只放行明确的私有范围：RFC1918、loopback、IPv6 ULA。
_PRIVATE_NETWORKS: tuple[_IPNetwork, ...] = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
)
# 链路本地（含云元数据 169.254.169.254）无论白名单如何都拒绝。
_FORBIDDEN_NETWORKS: tuple[_IPNetwork, ...] = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
)


def _parse_allowed(allowed_cidrs: str) -> list[_IPNetwork]:
    networks: list[_IPNetwork] = []
    for raw in allowed_cidrs.split(","):
        item = raw.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            # 非法条目不能放宽策略：忽略后仍按「未匹配即拒绝」处理。
            continue
    return networks


def _in_networks(ip: _IPAddress, networks: tuple[_IPNetwork, ...] | list[_IPNetwork]) -> bool:
    return any(ip.version == net.version and ip in net for net in networks)


def _forbidden(ip: _IPAddress) -> bool:
    return (
        ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
        or _in_networks(ip, _FORBIDDEN_NETWORKS)
    )


def _extract_host(endpoint: str) -> str | None:
    """先按完整 URL 解析；无 scheme 的 host:port 再用 // 前缀兜底。"""
    try:
        host = urlsplit(endpoint).hostname
        if host:
            return host
        return urlsplit("//" + endpoint).hostname
    except ValueError:
        return None


def _deny(ip: _IPAddress, networks: list[_IPNetwork]) -> None:
    if not networks:
        raise AdapterError(
            "profile_invalid",
            "目标地址不在允许网段（device_allowed_cidrs 为空即拒绝）",
        )
    raise AdapterError("profile_invalid", f"目标地址不在允许网段: {ip}")


def ensure_target_allowed(
    endpoint: str, *, protocol: str, allowed_cidrs: str, allow_private: bool
) -> None:
    """拒绝不在允许网段内的探测目标。

    - file/simulated/mqtt 跳过网络校验；
    - rtsp/http_json/modbus_tcp 必须有可解析 host（无 scheme 的 host:port 自动兜底）；
    - ``allow_private=True`` 只放行 RFC1918/loopback/ULA，云元数据与链路本地始终拒绝；
    - 其余解析结果必须全部落在 ``allowed_cidrs`` 内；白名单为空即拒绝（fail closed）。
    """
    if protocol not in _NETWORK_PROTOCOLS:
        return

    host = _extract_host(endpoint)
    if not host:
        raise AdapterError("profile_invalid", "目标地址缺少主机名")

    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        raise AdapterError("probe_unreachable", "主机名无法解析") from None

    addresses: list[_IPAddress] = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        # IPv4-mapped IPv6 先归一，避免绕过链路本地/私有判断。
        addresses.append(getattr(ip, "ipv4_mapped", None) or ip)
    if not addresses:
        raise AdapterError("probe_unreachable", "主机名无法解析")

    networks = _parse_allowed(allowed_cidrs)
    for ip in addresses:
        if _forbidden(ip):
            _deny(ip, networks)
        if allow_private and _in_networks(ip, _PRIVATE_NETWORKS):
            continue
        if _in_networks(ip, networks):
            continue
        _deny(ip, networks)
