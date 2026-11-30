from __future__ import annotations

import asyncio
from pathlib import Path
from typing import ClassVar

from app.adapters.base import AdapterError, BaseDriver, ConnectionConfig, Frame, ProbeResult
from app.adapters.ffmpeg import Runner, capture_frame, probe_stream, run_process


class FileDriver(BaseDriver):
    """把已落盘的视频文件当作设备；路径必须位于 storage_dir 内。"""

    protocol: ClassVar[str] = "file"
    # 与 rtsp 保持一致：文件可探测、可抓帧，但没有实时流（video.stream）
    capabilities: ClassVar[frozenset[str]] = frozenset({"device.health", "video.frame"})

    def __init__(
        self,
        storage_dir: str,
        runner: Runner | None = None,
        *,
        ffprobe_binary: str = "ffprobe",
        ffmpeg_binary: str = "ffmpeg",
    ) -> None:
        self._root = Path(storage_dir).resolve()
        # 测试注入假 Runner，生产环境走真实 ffprobe/ffmpeg；可执行文件名由 settings 注入。
        self._run = runner or run_process
        self._ffprobe_binary = ffprobe_binary
        self._ffmpeg_binary = ffmpeg_binary

    def _resolve(self, endpoint: str) -> str:
        path = Path(endpoint).resolve()
        try:
            path.relative_to(self._root)
        except ValueError as exc:
            raise AdapterError("profile_invalid", "文件不在 storage_dir 内") from exc
        if not path.is_file():
            raise AdapterError("probe_unreachable", f"文件不存在: {path.name}")
        return str(path)

    async def _probe(self, cfg: ConnectionConfig) -> ProbeResult:
        target = self._resolve(cfg.endpoint)
        # 同步子进程放到线程执行，避免阻塞事件循环
        return await asyncio.to_thread(
            probe_stream, self._run, target, binary=self._ffprobe_binary)

    async def _capture(self, cfg: ConnectionConfig, at_ms: int | None) -> Frame:
        target = self._resolve(cfg.endpoint)
        return await asyncio.to_thread(
            capture_frame, self._run, target, at_ms, binary=self._ffmpeg_binary)
