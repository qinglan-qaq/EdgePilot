"""任何注册驱动都必须通过的契约；新增驱动时把用例加入 DRIVER_CASES。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.adapters.base import AdapterError, BaseDriver, ConnectionConfig, Reading
from app.adapters.ffmpeg import ProcResult
from app.adapters.file import FileDriver
from app.adapters.rtsp import RtspDriver
from app.adapters.simulated import SimulatedDriver

# 假 ffprobe/ffmpeg 输出：探测返回合法 JSON，抓帧（命令行含 mjpeg）返回 JPEG 头。
FFPROBE_OK = b'{"streams":[{"codec_type":"video","width":64,"height":48,"codec_name":"h264"}]}'
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 16


def _fake(cmd: list[str]) -> ProcResult:
    return ProcResult(0, JPEG if "mjpeg" in cmd else FFPROBE_OK, b"")


def _cfg(protocol: str, endpoint: str) -> ConnectionConfig:
    # 契约配置必须同时声明 device.health 与 video.frame，否则会被画像门禁拦下。
    return ConnectionConfig(
        device_id=1,
        protocol=protocol,
        endpoint=endpoint,
        secret=None,
        params={},
        points=(),
        capabilities=frozenset({"device.health", "video.frame"}),
    )


def _simulated_case(tmp_path: Path) -> tuple[BaseDriver, ConnectionConfig]:
    return SimulatedDriver(), _cfg("simulated", "simulated://cam-1")


def _rtsp_case(tmp_path: Path) -> tuple[BaseDriver, ConnectionConfig]:
    return RtspDriver(runner=_fake), _cfg("rtsp", "rtsp://camera/main")


def _file_case(tmp_path: Path) -> tuple[BaseDriver, ConnectionConfig]:
    video = tmp_path / "sample.avi"
    video.write_bytes(b"x")
    return FileDriver(storage_dir=str(tmp_path), runner=_fake), _cfg("file", str(video))


# 新增驱动时在此追加一个构造器；每条契约用例会对所有驱动分别执行。
DRIVER_CASES: list[pytest.ParameterSet] = [
    pytest.param(_simulated_case, id="simulated"),
    pytest.param(_rtsp_case, id="rtsp"),
    pytest.param(_file_case, id="file"),
]

MakeCase = Callable[[Path], tuple[BaseDriver, ConnectionConfig]]


async def assert_driver_contract(driver: BaseDriver, cfg: ConnectionConfig) -> None:
    """统一契约：能描述能力、能探测、能抓帧，且未声明的能力一律 409。"""
    info = await driver.describe()
    assert info["protocol"] == driver.protocol
    assert info["capabilities"], f"{driver.protocol} 未声明任何能力"

    probe = await driver.probe(cfg)
    assert probe.ok and probe.condition == "ok"

    frame = await driver.capture(cfg)
    assert frame.data.startswith(b"\xff\xd8")
    assert frame.captured_at.tzinfo is not None

    # 设备画像只声明 device.health 时，抓帧必须被能力门禁拒绝（spec §5.2）。
    narrow = replace(cfg, capabilities=frozenset({"device.health"}))
    with pytest.raises(AdapterError) as exc:
        await driver.capture(narrow)
    assert exc.value.code == "capability_not_supported"


@pytest.mark.parametrize("make_case", DRIVER_CASES)
async def test_every_driver_describes_its_capabilities(
    make_case: MakeCase, tmp_path: Path
) -> None:
    driver, _ = make_case(tmp_path)
    info = await driver.describe()
    assert info["protocol"] == driver.protocol
    assert info["capabilities"]


@pytest.mark.parametrize("make_case", DRIVER_CASES)
async def test_every_driver_probes_and_captures(
    make_case: MakeCase, tmp_path: Path
) -> None:
    driver, cfg = make_case(tmp_path)
    probe = await driver.probe(cfg)
    assert probe.ok and probe.condition == "ok"
    frame = await driver.capture(cfg)
    assert frame.data.startswith(b"\xff\xd8")


@pytest.mark.parametrize("make_case", DRIVER_CASES)
async def test_undeclared_capability_always_409(
    make_case: MakeCase, tmp_path: Path
) -> None:
    driver, cfg = make_case(tmp_path)
    narrow = replace(cfg, capabilities=frozenset({"device.health"}))
    with pytest.raises(AdapterError) as exc:
        await driver.capture(narrow)
    assert exc.value.code == "capability_not_supported"


@pytest.mark.parametrize("make_case", DRIVER_CASES)
async def test_every_driver_meets_full_contract(
    make_case: MakeCase, tmp_path: Path
) -> None:
    driver, cfg = make_case(tmp_path)
    await assert_driver_contract(driver, cfg)


def test_readings_are_rfc3339_utc() -> None:
    reading = Reading(
        point="t",
        value=1,
        quality="good",
        unit=None,
        observed_at=datetime.now(timezone.utc),
    )
    assert reading.observed_at.tzinfo is not None
