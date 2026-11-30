"""设备接入适配层 API 集成测试：连接、能力、探测、抓图与探测记录。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.adapters.base import AdapterError, ProbeResult
from app.adapters.registry import AdapterRegistry
from app.adapters.simulated import SimulatedDriver
from app.api.v1 import devices as devices_api
from app.models.audit import AuditLog
from app.models.device import Device, EdgeNode
from app.models.user import User
from tests.conftest import ADMIN_EMAIL, TENANT, auth_headers

PROFILE = {
    "schema_version": 1,
    "protocol": "simulated",
    "endpoint": "simulated://cam",
    "capabilities": ["device.health", "video.frame"],
    "points": [],
}
HEALTH_ONLY_PROFILE = {**PROFILE, "capabilities": ["device.health"]}
POINT_PROFILE = {
    **HEALTH_ONLY_PROFILE,
    "points": [
        {
            "key": "temp",
            "direction": "read",
            "address": {"register": 7},
            "data_type": "float",
            "unit": "C",
            "scale": 0.1,
            "deadband": 0.5,
            "enabled": True,
        }
    ],
}


class UnreachableDriver(SimulatedDriver):
    """健康探测始终不可达，用于验证「连续失败置 offline」的落库契约。"""

    async def _probe(self, cfg) -> ProbeResult:  # type: ignore[override]
        raise AdapterError("probe_unreachable", "设备不可达")


@pytest.fixture(autouse=True)
def _simulated_registry(monkeypatch):
    monkeypatch.setattr(
        devices_api, "_registry", lambda: AdapterRegistry([SimulatedDriver()])
    )
    monkeypatch.setattr(devices_api, "_storage_dir", lambda: "/tmp")


@pytest.fixture
async def node(session):
    row = EdgeNode(
        tenant_id=TENANT, node_key="api-node", name="api-node",
        status="online", labels={},
    )
    session.add(row)
    await session.flush()
    return row


@pytest.fixture
async def device(client, admin_token, node):
    r = await client.post(
        "/api/v1/devices",
        headers=auth_headers(admin_token),
        json={"node_id": node.id, "name": "cam", "kind": "camera"},
    )
    assert r.status_code == 200
    return r.json()["data"]


async def _put_profile(client, token, device_id, profile=PROFILE, protocol="simulated"):
    return await client.put(
        f"/api/v1/devices/{device_id}/connections/{protocol}",
        headers=auth_headers(token),
        json={"profile": profile},
    )


@pytest.mark.asyncio
async def test_upsert_probe_capture_and_probes(client, admin_token, device, session):
    put = await _put_profile(client, admin_token, device["id"])
    assert put.status_code == 200
    assert put.json()["data"]["protocol"] == "simulated"
    assert put.json()["data"]["is_active"] is True

    conn_audit = await session.scalar(
        select(AuditLog).where(AuditLog.action == "device.connection.update")
    )
    assert conn_audit is not None
    assert conn_audit.detail["protocol"] == "simulated"
    assert conn_audit.detail["version"] == 1

    probe = await client.post(
        f"/api/v1/devices/{device['id']}/probe", headers=auth_headers(admin_token)
    )
    assert probe.status_code == 200
    assert probe.json()["data"]["width"] == 2

    audit = await session.scalar(
        select(AuditLog).where(AuditLog.action == "device.probe")
    )
    assert audit is not None
    assert audit.resource_type == "device"
    assert audit.resource_id == device["id"]
    assert audit.detail["protocol"] == "simulated"
    assert audit.detail["ok"] is True
    assert audit.detail["error_code"] is None
    assert "latency_ms" in audit.detail

    capture = await client.post(
        f"/api/v1/devices/{device['id']}/capture", headers=auth_headers(admin_token)
    )
    assert capture.status_code == 200
    assert capture.headers["content-type"] == "image/jpeg"
    assert capture.headers["cache-control"] == "no-store"
    assert capture.content.startswith(b"\xff\xd8")

    probes = await client.get(
        f"/api/v1/devices/{device['id']}/probes", headers=auth_headers(admin_token)
    )
    assert probes.status_code == 200
    assert probes.json()["data"]["items"][0]["ok"] is True


@pytest.mark.asyncio
async def test_reconnect_writes_probe_audit(client, admin_token, device, session):
    assert (await _put_profile(client, admin_token, device["id"])).status_code == 200

    r = await client.post(
        f"/api/v1/devices/{device['id']}/reconnect", headers=auth_headers(admin_token)
    )
    assert r.status_code == 200
    assert r.json()["data"]["width"] == 2

    audits = (
        await session.scalars(
            select(AuditLog).where(AuditLog.action == "device.probe")
        )
    ).all()
    assert len(audits) == 1
    audit = audits[0]
    assert audit.detail["reconnect"] is True
    assert audit.detail["ok"] is True
    assert audit.detail["protocol"] == "simulated"
    assert "latency_ms" in audit.detail

    probes = await client.get(
        f"/api/v1/devices/{device['id']}/probes", headers=auth_headers(admin_token)
    )
    assert probes.json()["data"]["items"][0]["ok"] is True


@pytest.mark.asyncio
async def test_reconnect_failure_still_writes_probe_audit(
    client, admin_token, device, session, monkeypatch
):
    monkeypatch.setattr(
        devices_api, "_registry", lambda: AdapterRegistry([UnreachableDriver()])
    )
    assert (await _put_profile(client, admin_token, device["id"])).status_code == 200

    r = await client.post(
        f"/api/v1/devices/{device['id']}/reconnect", headers=auth_headers(admin_token)
    )
    assert r.status_code == 504
    assert r.json()["data"]["error_code"] == "probe_unreachable"

    audits = (
        await session.scalars(
            select(AuditLog).where(AuditLog.action == "device.probe")
        )
    ).all()
    assert len(audits) == 1
    audit = audits[0]
    assert audit.detail["reconnect"] is True
    assert audit.detail["ok"] is False
    assert audit.detail["error_code"] == "probe_unreachable"

    probes = await client.get(
        f"/api/v1/devices/{device['id']}/probes", headers=auth_headers(admin_token)
    )
    items = probes.json()["data"]["items"]
    assert len(items) == 1
    assert items[0]["ok"] is False
    assert items[0]["error_code"] == "probe_unreachable"


@pytest.mark.asyncio
async def test_probe_audit_records_operator_metadata(
    client, admin_token, device, session
):
    assert (await _put_profile(client, admin_token, device["id"])).status_code == 200
    user_agent = "edgepilot-test-agent/1.0"
    r = await client.post(
        f"/api/v1/devices/{device['id']}/probe",
        headers={**auth_headers(admin_token), "User-Agent": user_agent},
    )
    assert r.status_code == 200

    audit = await session.scalar(
        select(AuditLog).where(AuditLog.action == "device.probe")
    )
    admin = await session.scalar(select(User).where(User.email == ADMIN_EMAIL))
    assert audit is not None
    assert admin is not None
    assert audit.user_id == admin.id
    assert audit.ip
    assert audit.user_agent == user_agent


@pytest.mark.asyncio
async def test_connections_and_capabilities_are_listed(client, admin_token, device):
    await _put_profile(client, admin_token, device["id"], POINT_PROFILE)

    connections = await client.get(
        f"/api/v1/devices/{device['id']}/connections", headers=auth_headers(admin_token)
    )
    assert connections.status_code == 200
    connection = connections.json()["data"][0]
    assert connection["protocol"] == "simulated"
    assert connection["points"] == [
        {
            "key": "temp",
            "direction": "read",
            "address": {"register": 7},
            "data_type": "float",
            "unit": "C",
            "scale": 0.1,
            "deadband": 0.5,
            "enabled": True,
        }
    ]

    capabilities = await client.get(
        f"/api/v1/devices/{device['id']}/capabilities", headers=auth_headers(admin_token)
    )
    assert capabilities.status_code == 200
    assert capabilities.json()["data"] == [{"name": "device.health", "available": True}]


@pytest.mark.asyncio
async def test_capabilities_without_connection_returns_409(client, admin_token, device):
    r = await client.get(
        f"/api/v1/devices/{device['id']}/capabilities", headers=auth_headers(admin_token)
    )
    assert r.status_code == 409
    assert r.json()["data"]["error_code"] == "connection_not_configured"


@pytest.mark.asyncio
async def test_probe_without_connection_returns_409(client, admin_token, device):
    r = await client.post(
        f"/api/v1/devices/{device['id']}/probe", headers=auth_headers(admin_token)
    )
    assert r.status_code == 409
    assert r.json()["data"]["error_code"] == "connection_not_configured"


@pytest.mark.asyncio
async def test_capture_on_device_without_frame_capability_returns_409(
    client, admin_token, device
):
    await _put_profile(client, admin_token, device["id"], HEALTH_ONLY_PROFILE)

    r = await client.post(
        f"/api/v1/devices/{device['id']}/capture", headers=auth_headers(admin_token)
    )
    assert r.status_code == 409
    assert r.json()["data"]["error_code"] == "capability_not_supported"


@pytest.mark.asyncio
async def test_path_protocol_must_match_profile(client, admin_token, device):
    r = await _put_profile(client, admin_token, device["id"], protocol="rtsp")
    assert r.status_code == 422
    assert r.json()["data"]["error_code"] == "profile_invalid"


@pytest.mark.asyncio
async def test_disable_connection_blocks_probe(
    client, admin_token, device, session
):
    assert (await _put_profile(client, admin_token, device["id"])).status_code == 200

    disabled = await client.delete(
        f"/api/v1/devices/{device['id']}/connections/simulated",
        headers=auth_headers(admin_token),
    )
    assert disabled.status_code == 200
    assert disabled.json()["data"] is None

    probe = await client.post(
        f"/api/v1/devices/{device['id']}/probe", headers=auth_headers(admin_token)
    )
    assert probe.status_code == 409
    assert probe.json()["data"]["error_code"] == "connection_disabled"

    audit = await session.scalar(
        select(AuditLog).where(AuditLog.action == "device.connection.disable")
    )
    assert audit is not None
    assert audit.detail == {"protocol": "simulated"}


@pytest.mark.asyncio
async def test_read_endpoints_404_for_unknown_device(client, admin_token):
    for path in ("connections", "capabilities", "probes"):
        r = await client.get(
            f"/api/v1/devices/999999/{path}", headers=auth_headers(admin_token)
        )
        assert r.status_code == 404, path


@pytest.mark.asyncio
async def test_probe_list_size_is_bounded(client, admin_token, device):
    await _put_profile(client, admin_token, device["id"])
    for size in (0, 51):
        r = await client.get(
            f"/api/v1/devices/{device['id']}/probes?size={size}",
            headers=auth_headers(admin_token),
        )
        assert r.status_code == 422, size


@pytest.mark.asyncio
async def test_viewer_cannot_probe_or_write(client, viewer_token, device):
    probe = await client.post(
        f"/api/v1/devices/{device['id']}/probe", headers=auth_headers(viewer_token)
    )
    assert probe.status_code == 403
    put = await _put_profile(client, viewer_token, device["id"])
    assert put.status_code == 403


@pytest.mark.asyncio
async def test_three_failed_probes_commit_records_and_mark_offline(
    client, admin_token, device, session, monkeypatch
):
    monkeypatch.setattr(
        devices_api, "_registry", lambda: AdapterRegistry([UnreachableDriver()])
    )
    assert (await _put_profile(client, admin_token, device["id"])).status_code == 200

    for _ in range(3):
        r = await client.post(
            f"/api/v1/devices/{device['id']}/probe", headers=auth_headers(admin_token)
        )
        assert r.status_code == 504
        assert r.json()["data"]["error_code"] == "probe_unreachable"

    # 先回滚当前 session，强制从库中重新读取：若路由未在异常分支提交，
    # 失败记录与 fail_streak 会随回滚消失，这里的断言就会失败。
    await session.rollback()
    row = await session.get(Device, device["id"])
    assert row.fail_streak == 3
    assert row.status == "offline"

    audits = (
        await session.scalars(
            select(AuditLog).where(AuditLog.action == "device.probe")
        )
    ).all()
    assert len(audits) == 3
    assert {a.detail["error_code"] for a in audits} == {"probe_unreachable"}
    assert all(a.detail["ok"] is False for a in audits)

    probes = await client.get(
        f"/api/v1/devices/{device['id']}/probes", headers=auth_headers(admin_token)
    )
    items = probes.json()["data"]["items"]
    assert len(items) == 3
    assert all(item["ok"] is False for item in items)
    assert {item["error_code"] for item in items} == {"probe_unreachable"}


@pytest.mark.asyncio
async def test_non_empty_secret_is_rejected_until_pr2(client, admin_token, device):
    # PR1 明确不支持凭据注入：配置时直接 422，而不是存下密文却让驱动匿名访问。
    r = await client.put(
        f"/api/v1/devices/{device['id']}/connections/simulated",
        headers=auth_headers(admin_token),
        json={"profile": PROFILE, "secret": "s3cret"},
    )
    assert r.status_code == 422
    assert r.json()["data"]["error_code"] == "profile_invalid"
