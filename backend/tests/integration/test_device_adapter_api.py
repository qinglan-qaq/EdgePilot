"""设备接入适配层 API 集成测试：连接、能力、探测、抓图与探测记录。"""

from __future__ import annotations

import pytest

from app.adapters.base import AdapterError, ProbeResult
from app.adapters.registry import AdapterRegistry
from app.adapters.simulated import SimulatedDriver
from app.api.v1 import devices as devices_api
from app.models.device import Device, EdgeNode
from tests.conftest import TENANT, auth_headers

PROFILE = {
    "schema_version": 1,
    "protocol": "simulated",
    "endpoint": "simulated://cam",
    "capabilities": ["device.health", "video.frame"],
    "points": [],
}
HEALTH_ONLY_PROFILE = {**PROFILE, "capabilities": ["device.health"]}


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
async def test_upsert_probe_capture_and_probes(client, admin_token, device):
    put = await _put_profile(client, admin_token, device["id"])
    assert put.status_code == 200
    assert put.json()["data"]["protocol"] == "simulated"
    assert put.json()["data"]["is_active"] is True

    probe = await client.post(
        f"/api/v1/devices/{device['id']}/probe", headers=auth_headers(admin_token)
    )
    assert probe.status_code == 200
    assert probe.json()["data"]["width"] == 2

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
async def test_connections_and_capabilities_are_listed(client, admin_token, device):
    await _put_profile(client, admin_token, device["id"], HEALTH_ONLY_PROFILE)

    connections = await client.get(
        f"/api/v1/devices/{device['id']}/connections", headers=auth_headers(admin_token)
    )
    assert connections.status_code == 200
    assert [c["protocol"] for c in connections.json()["data"]] == ["simulated"]

    capabilities = await client.get(
        f"/api/v1/devices/{device['id']}/capabilities", headers=auth_headers(admin_token)
    )
    assert capabilities.status_code == 200
    assert capabilities.json()["data"] == [{"name": "device.health", "available": True}]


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

    row = await session.get(Device, device["id"])
    assert row.fail_streak == 3
    assert row.status == "offline"

    probes = await client.get(
        f"/api/v1/devices/{device['id']}/probes", headers=auth_headers(admin_token)
    )
    items = probes.json()["data"]["items"]
    assert len(items) == 3
    assert all(item["ok"] is False for item in items)
    assert {item["error_code"] for item in items} == {"probe_unreachable"}
