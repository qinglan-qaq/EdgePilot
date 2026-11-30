"""文件驱动：验证路径边界与探测复用。"""

from pathlib import Path

import pytest

from app.adapters.base import AdapterError, ConnectionConfig
from app.adapters.ffmpeg import ProcResult
from app.adapters.file import FileDriver

FFPROBE_OK = b'{"streams":[{"codec_type":"video","width":640,"height":480,"codec_name":"mpeg4"}]}'
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 16


def _cfg(path: str, capabilities: frozenset[str] = frozenset({"device.health"})) -> ConnectionConfig:
    return ConnectionConfig(device_id=1, protocol="file", endpoint=path, secret=None,
                            params={}, points=(), capabilities=capabilities)


def _video_cfg(path: str) -> ConnectionConfig:
    # 抓帧需要画像声明 video.frame，否则会被 BaseDriver 的路由校验收回 409
    return _cfg(path, frozenset({"device.health", "video.frame"}))


async def test_file_inside_root_probes(tmp_path: Path):
    target = tmp_path / "vtest.avi"
    target.write_bytes(b"x")
    driver = FileDriver(storage_dir=str(tmp_path), runner=lambda cmd: ProcResult(0, FFPROBE_OK, b""))
    result = await driver.probe(_cfg(str(target)))
    assert (result.width, result.height) == (640, 480)


async def test_file_outside_root_is_rejected(tmp_path: Path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "secret.avi"
    outside.write_bytes(b"x")
    driver = FileDriver(storage_dir=str(root), runner=lambda cmd: ProcResult(0, FFPROBE_OK, b""))
    with pytest.raises(AdapterError) as exc:
        await driver.probe(_cfg(str(outside)))
    assert exc.value.code == "profile_invalid"


async def test_missing_file_inside_root_is_probe_unreachable(tmp_path: Path):
    driver = FileDriver(storage_dir=str(tmp_path), runner=lambda cmd: ProcResult(0, FFPROBE_OK, b""))
    with pytest.raises(AdapterError) as exc:
        await driver.probe(_cfg(str(tmp_path / "missing.avi")))
    assert exc.value.code == "probe_unreachable"


async def test_directory_as_endpoint_is_probe_unreachable(tmp_path: Path):
    # 目录位于根内、能通过边界校验，但不是文件；实现用 is_file() 判定，
    # 故与「文件不存在」同归 probe_unreachable（而不是 profile_invalid）。
    folder = tmp_path / "clips"
    folder.mkdir()
    driver = FileDriver(storage_dir=str(tmp_path), runner=lambda cmd: ProcResult(0, FFPROBE_OK, b""))
    with pytest.raises(AdapterError) as exc:
        await driver.probe(_cfg(str(folder)))
    assert exc.value.code == "probe_unreachable"


async def test_capture_returns_jpeg_with_aware_timestamp(tmp_path: Path):
    target = tmp_path / "vtest.avi"
    target.write_bytes(b"x")
    driver = FileDriver(storage_dir=str(tmp_path),
                        runner=lambda cmd: ProcResult(0, JPEG, b""))
    frame = await driver.capture(_video_cfg(str(target)), at_ms=1000)
    assert frame.data == JPEG
    assert frame.captured_at.tzinfo is not None


async def test_capture_rejects_non_jpeg_output(tmp_path: Path):
    target = tmp_path / "vtest.avi"
    target.write_bytes(b"x")
    driver = FileDriver(storage_dir=str(tmp_path),
                        runner=lambda cmd: ProcResult(0, b"nope", b""))
    with pytest.raises(AdapterError) as exc:
        await driver.capture(_video_cfg(str(target)))
    assert exc.value.code == "capture_failed"


def test_file_driver_declares_protocol_and_capabilities():
    assert FileDriver.protocol == "file"
    # 精确相等：文件驱动没有实时流，不能多出 video.stream
    assert FileDriver.capabilities == frozenset({"device.health", "video.frame"})
