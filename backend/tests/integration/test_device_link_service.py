from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.adapters.base import AdapterError, ProbeResult
from app.adapters.profile import validate_profile
from app.adapters.registry import AdapterRegistry
from app.adapters.simulated import SimulatedDriver
from app.core.exceptions import (
    BadGateway,
    Conflict,
    GatewayTimeout,
    ServiceUnavailable,
    Unprocessable,
)
from app.models.device import Device
from app.repositories.device_link_repo import DeviceLinkRepo
from app.services.device_link_service import (
    DeviceLinkService,
    apply_probe_outcome,
    to_app_error,
)
from tests.conftest import TENANT

PROFILE = {
    "schema_version": 1, "protocol": "simulated",
    "endpoint": "simulated://cam", "capabilities": ["device.health", "video.frame"],
    "points": [],
}


class UnreachableDriver(SimulatedDriver):
    """健康探测始终不可达，用于验证连续失败计数与下线状态机。"""

    async def _probe(self, cfg) -> ProbeResult:  # type: ignore[override]
        raise AdapterError("probe_unreachable", "设备不可达")


@pytest.fixture(autouse=True)
def tenant_ctx():
    from app.core.tenancy import reset_tenant_id, set_tenant_id

    token = set_tenant_id(TENANT)
    try:
        yield
    finally:
        reset_tenant_id(token)


@pytest.fixture
async def device(session):
    row = Device(tenant_id=TENANT, node_id=1, name="cam", kind="camera")
    session.add(row)
    await session.flush()
    await DeviceLinkRepo(session).upsert_connection(
        row.id, validate_profile(PROFILE), secret=None)
    return row


def _service(session, driver=None) -> DeviceLinkService:
    return DeviceLinkService(
        session, AdapterRegistry([driver or SimulatedDriver()]), storage_dir="unused-storage")


async def _configure(session, device, capabilities, endpoint="simulated://cam"):
    return await DeviceLinkRepo(session).upsert_connection(
        device.id,
        validate_profile({**PROFILE, "endpoint": endpoint, "capabilities": capabilities}),
        secret=None,
    )


async def _probe_rows(session, device_id):
    rows = await session.execute(
        text("SELECT ok, condition, width, connection_id, error_code"
             " FROM device_probe_results WHERE device_id=:d ORDER BY id"),
        {"d": device_id},
    )
    return rows.all()


def test_probe_outcome_rules():
    row = Device(tenant_id=TENANT, node_id=1, name="x", kind="camera",
                 status="offline", fail_streak=0)
    apply_probe_outcome(row, ok=True)
    assert (row.status, row.fail_streak) == ("online", 0)
    assert row.last_seen_at is not None

    row.status, row.fail_streak = "online", 1
    apply_probe_outcome(row, ok=False)
    assert (row.status, row.fail_streak) == ("online", 2)

    row.fail_streak = 2
    apply_probe_outcome(row, ok=False)
    assert (row.status, row.fail_streak) == ("offline", 3)

    row.status, row.fail_streak = "disabled", 5
    apply_probe_outcome(row, ok=True)
    assert (row.status, row.fail_streak) == ("disabled", 5)


def test_error_status_mapping():
    assert isinstance(to_app_error(AdapterError("capability_not_supported")), Conflict)
    assert isinstance(to_app_error(AdapterError("profile_invalid")), Unprocessable)
    assert isinstance(to_app_error(AdapterError("probe_auth_failed")), BadGateway)
    assert isinstance(to_app_error(AdapterError("circuit_open")), ServiceUnavailable)
    timeout = to_app_error(AdapterError("probe_timeout"))
    assert isinstance(timeout, GatewayTimeout)
    assert timeout.detail == {"error_code": "probe_timeout"}


@pytest.mark.asyncio
async def test_probe_records_result_and_updates_status(session, device):
    service = _service(session)
    result = await service.probe(device.id)
    assert result.ok and (result.width, result.height) == (2, 2)

    await session.refresh(device)
    assert device.status == "online" and device.last_seen_at is not None
    assert device.last_seen_at.utcoffset() == timedelta(0)
    assert device.fail_streak == 0

    connection, _ = await DeviceLinkRepo(session).active_connection(device.id)
    assert await _probe_rows(session, device.id) == [(True, "ok", 2, connection.id, None)]


@pytest.mark.asyncio
async def test_capture_and_reconnect_delegate_to_driver(session, device):
    service = _service(session)
    frame = await service.capture(device.id)
    assert (frame.width, frame.height) == (2, 2) and frame.data

    result = await service.reconnect(device.id)
    assert result.ok
    assert len(await _probe_rows(session, device.id)) == 1


@pytest.mark.asyncio
async def test_missing_connection_maps_to_conflict(session):
    row = Device(tenant_id=TENANT, node_id=1, name="bare", kind="camera")
    session.add(row)
    await session.flush()

    with pytest.raises(Conflict) as exc:
        await _service(session).probe(row.id)
    assert exc.value.detail == {"error_code": "connection_not_configured"}


@pytest.mark.asyncio
async def test_capability_not_supported_writes_nothing(session, device):
    """能力门禁是配置错误：不写探测记录、不改状态、不累计 fail_streak。"""
    await _configure(session, device, ["video.frame"])
    device.status, device.fail_streak = "online", 1
    await session.flush()

    with pytest.raises(Conflict) as exc:
        await _service(session).probe(device.id)
    assert exc.value.detail == {"error_code": "capability_not_supported"}

    await session.refresh(device)
    assert (device.status, device.fail_streak) == ("online", 1)
    assert await _probe_rows(session, device.id) == []


@pytest.mark.asyncio
async def test_repeated_failures_mark_offline(session, device):
    service = _service(session, UnreachableDriver())
    connection, _ = await DeviceLinkRepo(session).active_connection(device.id)
    seen_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    device.status, device.fail_streak, device.last_seen_at = "online", 0, seen_at
    await session.flush()

    for _ in range(2):
        with pytest.raises(GatewayTimeout) as exc:
            await service.probe(device.id)
        assert exc.value.detail == {"error_code": "probe_unreachable"}
        await session.refresh(device)
        assert device.status == "online"

    with pytest.raises(GatewayTimeout):
        await service.probe(device.id)
    await session.refresh(device)
    assert (device.status, device.fail_streak) == ("offline", 3)
    assert device.last_seen_at == seen_at

    assert await _probe_rows(session, device.id) == [
        (False, "failure", None, connection.id, "probe_unreachable")
    ] * 3


@pytest.mark.asyncio
async def test_capabilities_lists_declared_availability(session, device):
    await _configure(session, device, ["device.health", "video.frame", "video.ptz"])
    assert await _service(session).capabilities(device.id) == [
        {"name": "device.health", "available": True},
        {"name": "video.frame", "available": True},
        {"name": "video.ptz", "available": False},
    ]
