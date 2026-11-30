"""任何注册驱动都必须通过的契约；新增驱动时把用例加入 DRIVER_CASES。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.adapters.base import AdapterError, BaseDriver, ConnectionConfig, Reading
from app.adapters.ffmpeg import ProcResult
from app.adapters.file import FileDriver
from app.adapters.registry import build_default_registry
from app.adapters.rtsp import RtspDriver, safe_endpoint
from app.adapters.simulated import SimulatedDriver

# 假 ffprobe/ffmpeg 输出：探测返回合法 JSON，抓帧（命令行含 mjpeg）返回带 EOI 的 JPEG。
FFPROBE_OK = b'{"streams":[{"codec_type":"video","width":64,"height":48,"codec_name":"h264"}]}'
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 128 + b"\xff\xd9"


def _fake(cmd: list[str]) -> ProcResult:
    return ProcResult(0, JPEG if "mjpeg" in cmd else FFPROBE_OK, b"")


def _cfg(protocol: str, endpoint: str, capabilities: frozenset[str]) -> ConnectionConfig:
    # 契约配置必须声明驱动声明的全部能力，否则能力矩阵调用会被画像门禁拦下。
    return ConnectionConfig(
        device_id=1,
        protocol=protocol,
        endpoint=endpoint,
        secret=None,
        params={},
        points=(),
        capabilities=capabilities,
    )


def _simulated_case(tmp_path: Path) -> tuple[BaseDriver, ConnectionConfig]:
    driver = SimulatedDriver()
    return driver, _cfg("simulated", "simulated://cam-1", driver.capabilities)


def _rtsp_case(tmp_path: Path) -> tuple[BaseDriver, ConnectionConfig]:
    driver = RtspDriver(runner=_fake)
    return driver, _cfg("rtsp", "rtsp://camera/main", driver.capabilities)


def _file_case(tmp_path: Path) -> tuple[BaseDriver, ConnectionConfig]:
    video = tmp_path / "sample.avi"
    video.write_bytes(b"x")
    driver = FileDriver(storage_dir=str(tmp_path), runner=_fake)
    return driver, _cfg("file", str(video), driver.capabilities)


# 新增驱动时在此追加一个构造器；每条契约用例会对所有驱动分别执行。
DRIVER_CASES: list[pytest.ParameterSet] = [
    pytest.param(_simulated_case, id="simulated"),
    pytest.param(_rtsp_case, id="rtsp"),
    pytest.param(_file_case, id="file"),
]

MakeCase = Callable[[Path], tuple[BaseDriver, ConnectionConfig]]

async def _consume_subscribe(
    driver: BaseDriver, cfg: ConnectionConfig
) -> list[Reading]:
    # 订阅是异步生成器，必须真实消费一次才能触发实现与门禁。
    return [reading async for reading in driver.subscribe(cfg, ["temperature"])]


# capability → 真实调用。每个驱动声明的能力都必须能在此找到入口，
# 这样「声明了但没实现」会在契约测试里直接暴露（409）。
CAPABILITY_CALLS: dict[
    str, Callable[[BaseDriver, ConnectionConfig], Awaitable[object]]
] = {
    "device.describe": lambda driver, cfg: driver.describe(),
    "device.health": lambda driver, cfg: driver.probe(cfg),
    "video.frame": lambda driver, cfg: driver.capture(cfg),
    "video.stream": lambda driver, cfg: driver.stream(cfg),
    "telemetry.read": lambda driver, cfg: driver.read(cfg, ["temperature"]),
    "telemetry.subscribe": _consume_subscribe,
    "actuator.write": lambda driver, cfg: driver.write(cfg, "fan_speed", 1),
    "alarm.notify": lambda driver, cfg: driver.notify(
        cfg, {"level": "warning", "message": "contract"}),
}
# video.ptz 仅词表保留（PR1 无实现）：若某驱动声明它，下面的 ⊇ 断言会失败。


def _assert_jpeg(data: bytes) -> None:
    assert data.startswith(b"\xff\xd8"), "缺少 JPEG SOI"
    assert data.endswith(b"\xff\xd9"), "缺少 JPEG EOI"
    assert len(data) > 100, "JPEG 过短，可能是占位或截断数据"


async def assert_driver_contract(driver: BaseDriver, cfg: ConnectionConfig) -> None:
    """对所有已声明能力各真实调用一次；未实现的能力会以 409 失败。"""
    missing = set(driver.capabilities) - set(CAPABILITY_CALLS)
    assert not missing, f"{driver.protocol} 声明了契约未覆盖的能力: {sorted(missing)}"
    for capability in sorted(driver.capabilities):
        result = await CAPABILITY_CALLS[capability](driver, cfg)
        assert result is not None, f"{driver.protocol}.{capability} 返回空"
        if capability == "telemetry.subscribe":
            # 采样流至少产出一条合法读数，且时间必须是 UTC。
            readings: list[Reading] = result  # type: ignore[assignment]
            assert readings, f"{driver.protocol}.subscribe 没有产出任何读数"
            first = readings[0]
            assert first.observed_at.utcoffset() == timedelta(0)
            assert first.quality in {"good", "uncertain", "bad"}


def test_driver_cases_cover_default_registry(tmp_path: Path) -> None:
    # 清单与内置注册表必须同步：新增内置驱动却忘了加进契约会在这里失败。
    ids = {case.id for case in DRIVER_CASES}
    assert ids == set(build_default_registry(str(tmp_path)).protocols())


@pytest.mark.parametrize("make_case", DRIVER_CASES)
async def test_every_driver_describes_its_capabilities(
    make_case: MakeCase, tmp_path: Path
) -> None:
    driver, _ = make_case(tmp_path)
    info = await driver.describe()
    assert info["protocol"] == driver.protocol
    assert {"device.health", "video.frame"} <= set(info["capabilities"])


@pytest.mark.parametrize("make_case", DRIVER_CASES)
async def test_every_driver_probes_and_captures(
    make_case: MakeCase, tmp_path: Path
) -> None:
    driver, cfg = make_case(tmp_path)
    probe = await driver.probe(cfg)
    assert probe.ok and probe.condition == "ok"
    frame = await driver.capture(cfg)
    _assert_jpeg(frame.data)
    # 探测与抓帧的尺寸不能互相矛盾；任一侧未知时不做比较。
    if None not in (probe.width, probe.height, frame.width, frame.height):
        assert (frame.width, frame.height) == (probe.width, probe.height)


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
async def test_every_declared_capability_is_callable(
    make_case: MakeCase, tmp_path: Path
) -> None:
    driver, cfg = make_case(tmp_path)
    assert set(CAPABILITY_CALLS) >= set(driver.capabilities)
    await assert_driver_contract(driver, cfg)


def test_safe_endpoint_strips_credentials() -> None:
    # 会话信息绝不能回显凭据：userinfo 与查询串都要被丢弃。
    safe = safe_endpoint("rtsp://camera:secret@10.0.0.2:554/main?token=x")
    assert safe == "rtsp://10.0.0.2:554/main"
    for leaked in ("secret", "token", "?"):
        assert leaked not in safe


async def test_rtsp_probe_failure_is_unreachable() -> None:
    driver = RtspDriver(runner=lambda cmd: ProcResult(1, b"", b"Connection refused"))
    cfg = _cfg("rtsp", "rtsp://camera/main", frozenset({"device.health", "video.frame"}))
    with pytest.raises(AdapterError) as exc:
        await driver.probe(cfg)
    assert exc.value.code == "probe_unreachable"


async def test_rtsp_capture_failure_is_capture_failed() -> None:
    driver = RtspDriver(runner=lambda cmd: ProcResult(0, b"nope", b""))
    cfg = _cfg("rtsp", "rtsp://camera/main", frozenset({"device.health", "video.frame"}))
    with pytest.raises(AdapterError) as exc:
        await driver.capture(cfg)
    assert exc.value.code == "capture_failed"


async def test_simulated_readings_are_rfc3339_utc(tmp_path: Path) -> None:
    driver, cfg = _simulated_case(tmp_path)
    readings = await driver.read(cfg, ["t"])
    assert readings, "telemetry.read 必须返回读数"
    reading: Reading = readings[0]
    assert reading.point == "t"
    assert reading.observed_at.utcoffset() == timedelta(0)
    assert reading.quality in {"good", "uncertain", "bad"}
