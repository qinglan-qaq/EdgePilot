import pytest
from cryptography.fernet import InvalidToken

from app.adapters.base import AdapterError
from app.adapters.profile import validate_profile
from app.core.exceptions import NotFound
from app.models.device import Device
from app.repositories.device_link_repo import DeviceLinkRepo
from tests.conftest import OTHER_TENANT, TENANT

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


@pytest.mark.asyncio
async def test_upsert_without_secret_keeps_existing_credential(session, device):
    """省略 secret 的二次 upsert 只改配置，不应清掉已有凭据。"""
    repo = DeviceLinkRepo(session)
    await repo.upsert_connection(device.id, validate_profile(PROFILE), secret="s3cret")

    await repo.upsert_connection(
        device.id, validate_profile({**PROFILE, "endpoint": "simulated://cam-2"})
    )
    cfg, points = await repo.active_connection(device.id)
    built = repo.to_config(cfg, points)
    assert built.endpoint == "simulated://cam-2"
    assert built.secret == "s3cret"


@pytest.mark.asyncio
async def test_upsert_explicit_none_clears_credential(session, device):
    repo = DeviceLinkRepo(session)
    await repo.upsert_connection(device.id, validate_profile(PROFILE), secret="s3cret")

    conn = await repo.upsert_connection(device.id, validate_profile(PROFILE), secret=None)
    assert conn.auth_enc is None


@pytest.mark.asyncio
async def test_upsert_new_without_secret_keeps_auth_null(session, device):
    repo = DeviceLinkRepo(session)
    conn = await repo.upsert_connection(device.id, validate_profile(PROFILE))
    assert conn.auth_enc is None


@pytest.mark.asyncio
async def test_upsert_missing_device_raises_not_found(session):
    repo = DeviceLinkRepo(session)
    with pytest.raises(NotFound):
        await repo.upsert_connection(999_999, validate_profile(PROFILE))


@pytest.mark.asyncio
async def test_upsert_cross_tenant_device_raises_not_found(session, device):
    """租户上下文切到 OTHER_TENANT 后，本租户设备不可见，upsert 必须拒绝。"""
    from app.core.tenancy import reset_tenant_id, set_tenant_id

    repo = DeviceLinkRepo(session)
    token = set_tenant_id(OTHER_TENANT)
    try:
        with pytest.raises(NotFound):
            await repo.upsert_connection(device.id, validate_profile(PROFILE))
    finally:
        reset_tenant_id(token)


@pytest.mark.asyncio
async def test_undecryptable_credential_maps_to_connection_not_configured(
    session, device, monkeypatch
):
    """密钥轮换或密文损坏时不能 500，也不能静默降级为匿名访问。"""
    import app.repositories.device_link_repo as repo_module

    repo = DeviceLinkRepo(session)
    await repo.upsert_connection(device.id, validate_profile(PROFILE), secret="s3cret")
    conn, points = await repo.active_connection(device.id)

    def broken(_value):
        raise InvalidToken()

    monkeypatch.setattr(repo_module, "decrypt_key", broken)
    with pytest.raises(AdapterError) as exc:
        repo.to_config(conn, points)
    assert exc.value.code == "connection_not_configured"
    assert "解密失败" in exc.value.message
