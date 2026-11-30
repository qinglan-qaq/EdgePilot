from __future__ import annotations

from datetime import datetime, timezone
from typing import ClassVar

from app.adapters.base import BaseDriver, ConnectionConfig, Frame, ProbeResult, Reading


class SimulatedDriver(BaseDriver):
    """纯内存驱动：契约测试与离线演示使用；不读磁盘、不发网络请求。"""

    protocol: ClassVar[str] = "simulated"
    capabilities: ClassVar[frozenset[str]] = frozenset({
        "device.health", "video.frame", "telemetry.read", "actuator.write",
    })

    # 内置 1x1 JPEG：足以通过抓帧的 JPEG 魔数与尾部校验，且不依赖 Pillow 等额外依赖。
    _JPEG: ClassVar[bytes] = (
        b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
        b"\xff\xdb\x00C\x00\x08\x06\x06\x07\x06\x05\x08\x07\x07\x07\t\t\x08\n\x0c"
        b"\x14\r\x0c\x0b\x0b\x0c\x19\x12\x13\x0f\x14\x1d\x1a\x1f\x1e\x1d\x1a\x1c"
        b"\x1c $.\" \x1c\x1c(7),01444\x1f'9=82<.342\xff\xc0\x00\x0b\x08\x00\x01"
        b"\x00\x01\x01\x01\x11\x00\xff\xc4\x00\x14\x00\x01\x00\x00\x00\x00\x00"
        b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\xff\xda\x00\x08\x01\x01"
        b"\x00\x00?\x00\xd2\xcf \xff\xd9"
    )

    async def _probe(self, cfg: ConnectionConfig) -> ProbeResult:
        return ProbeResult(ok=True, condition="ok", width=1280, height=720,
                           codec="h264", fps=25.0, bitrate=2_000_000, latency_ms=1)

    async def _capture(self, cfg: ConnectionConfig, at_ms: int | None) -> Frame:
        return Frame(data=self._JPEG, captured_at=datetime.now(timezone.utc),
                     width=1, height=1)

    async def read(self, cfg: ConnectionConfig, points: list[str]) -> list[Reading]:
        # 驱动级门禁：确保协议确实支持 telemetry.read；画像级门禁留给 PR2 统一处理。
        self.require("telemetry.read")
        now = datetime.now(timezone.utc)
        return [Reading(point=p, value=0.0, quality="good", unit=None,
                        observed_at=now, seq=1) for p in points]
