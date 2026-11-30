"""RTSP 抓帧：验证 JPEG 校验、时间戳与能力门禁。"""

import pytest

from app.adapters.base import AdapterError, ConnectionConfig
from app.adapters.ffmpeg import ProcResult
from app.adapters.rtsp import RtspDriver


def _cfg() -> ConnectionConfig:
    return ConnectionConfig(device_id=1, protocol="rtsp", endpoint="rtsp://h/main",
                            secret=None, params={}, points=(),
                            capabilities=frozenset({"video.frame"}))


async def test_capture_returns_jpeg_bytes():
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 32
    driver = RtspDriver(runner=lambda cmd: ProcResult(0, jpeg, b""))
    frame = await driver.capture(_cfg(), at_ms=1500)
    assert frame.data == jpeg
    assert frame.captured_at.tzinfo is not None


async def test_capture_rejects_non_jpeg_output():
    driver = RtspDriver(runner=lambda cmd: ProcResult(0, b"nope", b""))
    with pytest.raises(AdapterError) as exc:
        await driver.capture(_cfg())
    assert exc.value.code == "capture_failed"


async def test_capture_on_driver_without_frame_capability_is_rejected():
    driver = RtspDriver(runner=lambda cmd: ProcResult(0, b"", b""))
    cfg = ConnectionConfig(device_id=1, protocol="rtsp", endpoint="x", secret=None,
                           params={}, points=(), capabilities=frozenset({"device.health"}))
    with pytest.raises(AdapterError) as exc:
        await driver.capture(cfg)
    assert exc.value.code == "capability_not_supported"
