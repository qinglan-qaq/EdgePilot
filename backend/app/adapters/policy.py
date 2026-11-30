"""设备目标地址的出站策略。

只做「目标是否允许」这一个判断，不触碰网络：DNS 解析仅用于把主机名落到 IP，
便于和 ``device_allowed_cidrs`` 比对。策略 fail closed：白名单为空且未显式
允许内网时，任何可解析主机名都会被拒绝。
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

from app.adapters.base import AdapterError

_IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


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


def _is_private(ip: _IPAddress) -> bool:
    return ip.is_loopback or ip.is_private


def _allowed_by_networks(ip: _IPAddress, networks: list[_IPNetwork]) -> bool:
    return any(ip.version == net.version and ip in net for net in networks)


def ensure_target_allowed(endpoint: str, *, allowed_cidrs: str, allow_private: bool) -> None:
    """拒绝不在允许网段内的探测目标。

    - 没有 hostname 的 endpoint（file 绝对路径）与 simulated 直接放行；
    - ``allow_private=True`` 时 loopback/private 地址放行；
    - 其余 host 必须解析为 IP 且全部落在 ``allowed_cidrs`` 内；
    - 白名单为空且未允许内网时一律拒绝（fail closed）。
    """
    parts = urlsplit(endpoint)
    if parts.scheme.lower() == "simulated":
        return
    host = parts.hostname
    if not host:
        return

    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        raise AdapterError("probe_unreachable", "主机名无法解析") from None

    addresses: list[_IPAddress] = []
    for info in infos:
        try:
            addresses.append(ipaddress.ip_address(info[4][0]))
        except ValueError:
            continue
    if not addresses:
        raise AdapterError("probe_unreachable", "主机名无法解析")

    networks = _parse_allowed(allowed_cidrs)
    for ip in addresses:
        if allow_private and _is_private(ip):
            continue
        if _allowed_by_networks(ip, networks):
            continue
        if not networks:
            raise AdapterError(
                "profile_invalid",
                "目标地址不在允许网段（device_allowed_cidrs 为空即拒绝）",
            )
        raise AdapterError("profile_invalid", f"目标地址不在允许网段: {ip}")
