"""文件驱动：验证路径边界与探测复用。"""

from pathlib import Path

import pytest

from app.adapters.base import AdapterError, ConnectionConfig
from app.adapters.ffmpeg import ProcResult
from app.adapters.file import FileDriver

FFPROBE_OK = b'{"streams":[{"codec_type":"video","width":640,"height":480,"codec_name":"mpeg4"}]}'


def _cfg(path: str) -> ConnectionConfig:
    return ConnectionConfig(device_id=1, protocol="file", endpoint=path, secret=None,
                            params={}, points=(), capabilities=frozenset({"device.health"}))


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
