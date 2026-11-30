from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from typing import ClassVar

from app.adapters.base import BaseDriver, ConnectionConfig, Frame, ProbeResult
from app.adapters.ffmpeg import Runner, capture_frame, probe_stream, run_process


class RtspDriver(BaseDriver):
    protocol: ClassVar[str] = "rtsp"
    capabilities: ClassVar[frozenset[str]] = frozenset(
        {"device.health", "video.frame", "video.stream"})

    def __init__(self, runner: Runner | None = None) -> None:
        # 测试注入假 Runner，生产环境走真实 ffprobe/ffmpeg
        self._run = runner or run_process

    async def _probe(self, cfg: ConnectionConfig) -> ProbeResult:
        started = time.perf_counter()
        # 同步子进程放到线程执行，避免阻塞事件循环
        result = await asyncio.to_thread(probe_stream, self._run, cfg.endpoint)
        latency_ms = int((time.perf_counter() - started) * 1000)
        return replace(result, latency_ms=latency_ms)

    async def _capture(self, cfg: ConnectionConfig, at_ms: int | None) -> Frame:
        return await asyncio.to_thread(capture_frame, self._run, cfg.endpoint, at_ms)
