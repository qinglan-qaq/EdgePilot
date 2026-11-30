import pytest

from app.adapters.base import AdapterError
from app.adapters.profile import validate_profile
from app.models.device import Device
from app.repositories.device_link_repo import DeviceLinkRepo
from tests.conftest import TENANT

PROFILE = {
    "schema_version": 1, "protocol": "simulated", "endpoint": "simulated://cam-1",
    "capabilities": ["device.health", "video.frame"],
    "points": [{"key": "t", "direction": "read", "address": {"json_path": "$.t"}}],
}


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
    return row


@pytest.mark.asyncio
async def test_upsert_replaces_points_and_decrypts_secret(session, device):
    repo = DeviceLinkRepo(session)
    conn = await repo.upsert_connection(device.id, validate_profile(PROFILE), secret="s3cret")
    assert conn.capabilities == ["device.health", "video.frame"]

    cfg = (await repo.active_connection(device.id))[0]
    built = repo.to_config(cfg, await repo.points(cfg.id))
    assert built.secret == "s3cret"
    assert built.points[0].key == "t"

    await repo.upsert_connection(device.id, validate_profile({**PROFILE, "points": []}), secret=None)
    cfg2, points2 = await repo.active_connection(device.id)
    assert points2 == []


@pytest.mark.asyncio
async def test_disable_makes_connection_unavailable(session, device):
    repo = DeviceLinkRepo(session)
    await repo.upsert_connection(device.id, validate_profile(PROFILE), secret=None)
    await repo.disable(device.id, "simulated")
    with pytest.raises(AdapterError) as exc:
        await repo.active_connection(device.id)
    assert exc.value.code == "connection_disabled"
