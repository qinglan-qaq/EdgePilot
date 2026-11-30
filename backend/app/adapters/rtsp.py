from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from typing import ClassVar
from urllib.parse import urlsplit, urlunsplit

from app.adapters.base import BaseDriver, ConnectionConfig, Frame, ProbeResult
from app.adapters.ffmpeg import Runner, capture_frame, probe_stream, run_process


def safe_endpoint(endpoint: str) -> str:
    """会话信息只返回 scheme/host/path：userinfo、查询串、fragment 一律丢弃，避免凭据泄漏。"""
    parts = urlsplit(endpoint)
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):  # IPv6 字面量需要方括号
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


class RtspDriver(BaseDriver):
    protocol: ClassVar[str] = "rtsp"
    capabilities: ClassVar[frozenset[str]] = frozenset(
        {"device.health", "video.frame", "video.stream"})

    def __init__(
        self,
        runner: Runner | None = None,
        *,
        ffprobe_binary: str = "ffprobe",
        ffmpeg_binary: str = "ffmpeg",
    ) -> None:
        # 测试注入假 Runner，生产环境走真实 ffprobe/ffmpeg；可执行文件名由 settings 注入。
        self._run = runner or run_process
        self._ffprobe_binary = ffprobe_binary
        self._ffmpeg_binary = ffmpeg_binary

    async def _probe(self, cfg: ConnectionConfig) -> ProbeResult:
        started = time.perf_counter()
        # 同步子进程放到线程执行，避免阻塞事件循环
        result = await asyncio.to_thread(
            probe_stream, self._run, cfg.endpoint, binary=self._ffprobe_binary)
        latency_ms = int((time.perf_counter() - started) * 1000)
        return replace(result, latency_ms=latency_ms)

    async def _capture(self, cfg: ConnectionConfig, at_ms: int | None) -> Frame:
        return await asyncio.to_thread(
            capture_frame, self._run, cfg.endpoint, at_ms, binary=self._ffmpeg_binary)

    async def _stream(self, cfg: ConnectionConfig) -> dict:
        # RTSP 不在此建立长连接，只返回可复用的会话描述；endpoint 必须脱敏。
        return {"protocol": self.protocol, "endpoint": safe_endpoint(cfg.endpoint)}
