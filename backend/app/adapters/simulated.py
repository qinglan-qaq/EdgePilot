from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import ClassVar

from app.adapters.base import BaseDriver, ConnectionConfig, Frame, ProbeResult, Reading


class SimulatedDriver(BaseDriver):
    """纯内存驱动：契约测试与离线演示使用；不读磁盘、不发网络请求。"""

    protocol: ClassVar[str] = "simulated"
    capabilities: ClassVar[frozenset[str]] = frozenset({
        "device.health", "video.frame", "video.stream",
        "telemetry.read", "telemetry.subscribe", "actuator.write",
    })

    # 真实 2x2 JPEG（SOF0 尺寸 2x2），尾部带 EOI，可直接当图片解码；
    # 探测量到的尺寸必须与它一致，避免契约里宽高对不上。
    _JPEG: ClassVar[bytes] = bytes.fromhex(
        "ffd8ffe000104a46494600010100000100010000ffdb004300100b0c0e0c0a100e0d0e1211101318281a181616183123251d283a333d3c3933383740485c4e404457453738506d51575f626768673e4d71797064785c656763ffdb0043011112121815182f1a1a2f634238426363636363636363636363636363636363636363636363636363636363636363636363636363636363636363636363636363ffc00011080002000203012200021101031101ffc4001f0000010501010101010100000000000000000102030405060708090a0bffc400b5100002010303020403050504040000017d01020300041105122131410613516107227114328191a1082342b1c11552d1f02433627282090a161718191a25262728292a3435363738393a434445464748494a535455565758595a636465666768696a737475767778797a838485868788898a92939495969798999aa2a3a4a5a6a7a8a9aab2b3b4b5b6b7b8b9bac2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae1e2e3e4e5e6e7e8e9eaf1f2f3f4f5f6f7f8f9faffc4001f0100030101010101010101010000000000000102030405060708090a0bffc400b51100020102040403040705040400010277000102031104052131061241510761711322328108144291a1b1c109233352f0156272d10a162434e125f11718191a262728292a35363738393a434445464748494a535455565758595a636465666768696a737475767778797a82838485868788898a92939495969798999aa2a3a4a5a6a7a8a9aab2b3b4b5b6b7b8b9bac2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae2e3e4e5e6e7e8e9eaf2f3f4f5f6f7f8f9faffda000c03010002110311003f00e928a28a00ffd9"
    )

    async def _probe(self, cfg: ConnectionConfig) -> ProbeResult:
        # 尺寸与 _JPEG 的 2x2 SOF 保持一致，契约会断言探测量 == 抓帧尺寸。
        return ProbeResult(ok=True, condition="ok", width=2, height=2,
                           codec="h264", fps=25.0, bitrate=2_000_000, latency_ms=1)

    async def _capture(self, cfg: ConnectionConfig, at_ms: int | None) -> Frame:
        return Frame(data=self._JPEG, captured_at=datetime.now(timezone.utc),
                     width=2, height=2)

    async def _stream(self, cfg: ConnectionConfig) -> dict:
        return {"protocol": self.protocol, "endpoint": cfg.endpoint}

    async def _read(self, cfg: ConnectionConfig, points: list[str]) -> list[Reading]:
        # 画像门禁由 BaseDriver.read 的 _require_declared 统一完成，与此处实现无关。
        now = datetime.now(timezone.utc)
        return [Reading(point=p, value=0.0, quality="good", unit=None,
                        observed_at=now, seq=1) for p in points]

    async def _write(self, cfg: ConnectionConfig, point: str, value: object) -> dict:
        return {"accepted": True, "point": point, "value": value}

    async def _subscribe(self, cfg: ConnectionConfig,
                         points: list[str]) -> AsyncIterator[Reading]:
        # 每个点位产出一条采样；seq 自增，模拟设备侧单调序号。
        now = datetime.now(timezone.utc)
        for seq, point in enumerate(points, start=1):
            yield Reading(point=point, value=0.0, quality="good", unit=None,
                          observed_at=now, seq=seq)
