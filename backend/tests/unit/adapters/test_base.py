from datetime import datetime, timezone

import pytest

from app.adapters.base import (
    ERROR_HTTP_STATUS,
    AdapterError,
    BaseDriver,
    ConnectionConfig,
    Frame,
    ProbeResult,
    Reading,
)


def _cfg(capabilities: frozenset[str] = frozenset({"device.health"}), **params) -> ConnectionConfig:
    return ConnectionConfig(
        device_id=1, protocol="simulated", endpoint="x", secret=None,
        params={"probe_timeout_ms": 20, **params}, points=(), capabilities=capabilities,
    )


class _SlowDriver(BaseDriver):
    protocol = "simulated"
    capabilities = frozenset({"device.health"})

    async def _probe(self, cfg):
        import asyncio
        await asyncio.sleep(0.2)
        return ProbeResult(ok=True, condition="ok")


class _InternalTimeoutDriver(BaseDriver):
    protocol = "simulated"
    capabilities = frozenset({"device.health"})

    async def _probe(self, cfg):
        raise TimeoutError("socket timeout")


class _FrameDriver(BaseDriver):
    """驱动本身支持探测与抓帧，用于验证画像声明门禁。"""

    protocol = "simulated"
    capabilities = frozenset({"device.health", "video.frame"})

    async def _probe(self, cfg):
        return ProbeResult(ok=True, condition="ok")

    async def _capture(self, cfg, at_ms):
        return Frame(data=b"\xff\xd8", captured_at=datetime.now(timezone.utc))


def test_error_maps_http_status():
    assert AdapterError("probe_auth_failed").http_status == 502
    assert AdapterError("capability_not_supported").http_status == 409
    assert AdapterError("probe_timeout").http_status == 504


@pytest.mark.parametrize(
    "code,status",
    [
        ("capability_not_supported", 409),
        ("profile_invalid", 422),
        ("probe_auth_failed", 502),
        ("circuit_open", 503),
        ("probe_timeout", 504),
    ],
)
def test_error_status_table(code, status):
    assert AdapterError(code).http_status == status
    assert set(ERROR_HTTP_STATUS.values()) <= {409, 422, 502, 503, 504}


def test_unknown_error_code_rejected():
    with pytest.raises(ValueError):
        AdapterError("no_such_code")


def test_error_message_defaults_to_code():
    assert AdapterError("probe_timeout").message == "probe_timeout"


def test_reading_requires_aware_time_and_known_quality():
    good = Reading(point="t", value=1.0, quality="good", unit="C",
                   observed_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert good.quality == "good"
    with pytest.raises(ValueError):
        Reading(point="t", value=1.0, quality="meh", unit=None,
                observed_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    with pytest.raises(ValueError):
        Reading(point="t", value=1.0, quality="good", unit=None,
                observed_at=datetime(2026, 1, 1))


async def test_slow_probe_times_out_with_classified_error():
    with pytest.raises(AdapterError) as exc:
        await _SlowDriver().probe(_cfg())
    assert exc.value.code == "probe_timeout"


async def test_internal_timeout_is_protocol_error():
    with pytest.raises(AdapterError) as exc:
        await _InternalTimeoutDriver().probe(_cfg())
    assert exc.value.code == "protocol_error"


async def test_capture_rejected_when_profile_does_not_declare_frame():
    # 驱动支持 video.frame，但设备画像只声明 device.health → 调用前路由校验 409
    with pytest.raises(AdapterError) as exc:
        await _FrameDriver().capture(_cfg(capabilities=frozenset({"device.health"})))
    assert exc.value.code == "capability_not_supported"


async def test_probe_rejected_when_profile_does_not_declare_health():
    # 画像未声明 device.health 时，探测同样在调用前被拒绝
    with pytest.raises(AdapterError) as exc:
        await _FrameDriver().probe(_cfg(capabilities=frozenset({"video.frame"})))
    assert exc.value.code == "capability_not_supported"
