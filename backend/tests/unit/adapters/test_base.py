from datetime import datetime, timezone

import pytest

from app.adapters.base import AdapterError, BaseDriver, ConnectionConfig, ProbeResult, Reading


def _cfg(**params) -> ConnectionConfig:
    return ConnectionConfig(
        device_id=1, protocol="simulated", endpoint="x", secret=None,
        params={"probe_timeout_ms": 20, **params}, points=(), capabilities=frozenset({"device.health"}),
    )


class _SlowDriver(BaseDriver):
    protocol = "simulated"
    capabilities = frozenset({"device.health"})

    async def _probe(self, cfg):
        import asyncio
        await asyncio.sleep(0.2)
        return ProbeResult(ok=True, condition="ok")


def test_error_maps_http_status():
    assert AdapterError("probe_auth_failed").http_status == 502
    assert AdapterError("capability_not_supported").http_status == 409
    assert AdapterError("probe_timeout").http_status == 504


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
