"""Harness 后端 API：生命周期、租户隔离、开关、严格 body 与错误映射。

控制面全部用进程内 ``FakeClient`` 替身，不触碰网络；数据库与认证复用
``tests/conftest.py`` 的真实夹具（外层事务统一回滚）。
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.api.v1.harness import get_harness_client
from app.core.config import get_settings
from app.harness.client import HarnessClientError
from app.models.audit import AuditLog
from app.models.harness import HarnessRun
from tests.conftest import TENANT, auth_headers


class FakeClient:
    """边界替身：记录调用并返回固定结构，租户过滤只由后端决定。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self._seq = 0
        self.error: HarnessClientError | None = None
        self.create_error: HarnessClientError | None = None
        self.status_by_run: dict[str, str] = {}

    async def create_run(self, payload):
        self.calls.append(
            ("create_run", payload.model_dump() if hasattr(payload, "model_dump") else payload)
        )
        if self.create_error is not None:
            raise self.create_error
        if self.error is not None:
            raise self.error
        self._seq += 1
        return {
            "run_id": f"hr-{self._seq}",
            "trace_id": f"tr-{self._seq}",
            "status": "INIT",
        }

    async def get_run(self, run_id):
        self.calls.append(("get_run", run_id))
        if self.error is not None:
            raise self.error
        return {
            "run_id": run_id,
            "trace_id": f"tr-{run_id.rsplit('-', 1)[-1]}",
            "status": self.status_by_run.get(run_id, "COMPLETED"),
        }

    async def pause(self, run_id):
        self.calls.append(("pause", run_id))
        return {"run_id": run_id, "trace_id": "tr-1", "status": "INTERRUPTED"}

    async def resume(self, run_id, human_input=None):
        self.calls.append(("resume", run_id, human_input))
        return {"run_id": run_id, "trace_id": "tr-1", "status": "EXECUTING_TOOL"}

    async def cancel(self, run_id):
        self.calls.append(("cancel", run_id))
        return {"run_id": run_id, "trace_id": "tr-1", "status": "FAILED"}

    async def interrupt(self, run_id, payload):
        body = payload.model_dump() if hasattr(payload, "model_dump") else payload
        self.calls.append(("interrupt", run_id, body))
        return {"run_id": run_id, "status": "INTERRUPTED", "mode": body.get("mode")}

    async def get_trace(self, run_id):
        self.calls.append(("get_trace", run_id))
        return {"trace_id": "tr-1", "manifest": {}, "tree": []}

    async def get_diff(self, run_id, from_hash, to_hash):
        self.calls.append(("get_diff", run_id, from_hash, to_hash))
        return {"from_hash": from_hash, "to_hash": to_hash, "ops": []}

    async def get_checkpoints(self, workspace_id):
        self.calls.append(("get_checkpoints", workspace_id))
        return {"checkpoints": [{"step_id": "cp-1"}]}

    async def rollback(self, workspace_id, step_id):
        self.calls.append(("rollback", workspace_id, step_id))
        return {"workspace_id": workspace_id, "step_id": step_id}

    async def replay(self, run_id, payload):
        body = payload.model_dump() if hasattr(payload, "model_dump") else payload
        self.calls.append(("replay", run_id, body))
        return {"run_id": run_id, "status": "COMPLETED", **body}


def _app(client):
    return client._transport.app


@pytest.fixture
def harness_enabled(monkeypatch):
    monkeypatch.setattr(get_settings(), "harness_enabled", True)


@pytest.fixture
def fake_client(client, harness_enabled):
    fake = FakeClient()
    _app(client).dependency_overrides[get_harness_client] = lambda: fake
    return fake


async def _create_run(client, token, *, workspace_id="demo-ws") -> dict:
    response = await client.post(
        "/api/v1/harness/runs",
        json={"task": {"goal": "demo"}, "workspace_id": workspace_id, "tools": []},
        headers=auth_headers(token),
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


# ------------------------------------------------------------------ lifecycle


async def test_lifecycle_over_http_maps_status_and_writes_audit(
    client, admin_token, fake_client, session
):
    created = await _create_run(client, admin_token)
    assert created["run_id"] == "hr-1"
    assert created["workspace_id"] == "demo-ws"
    assert created["status"] == "INIT"
    assert created["trace_id"] == "tr-1"

    got = await client.get(
        "/api/v1/harness/runs/hr-1", headers=auth_headers(admin_token)
    )
    assert got.status_code == 200
    assert got.json()["data"]["status"] == "COMPLETED"
    assert got.json()["data"]["workspace_id"] == "demo-ws"

    paused = await client.post(
        "/api/v1/harness/runs/hr-1/pause", headers=auth_headers(admin_token)
    )
    assert paused.status_code == 200
    assert paused.json()["data"]["status"] == "INTERRUPTED"

    resumed = await client.post(
        "/api/v1/harness/runs/hr-1/resume",
        json={"human_input": "continue"},
        headers=auth_headers(admin_token),
    )
    assert resumed.status_code == 200
    assert resumed.json()["data"]["status"] == "EXECUTING_TOOL"

    cancelled = await client.post(
        "/api/v1/harness/runs/hr-1/cancel", headers=auth_headers(admin_token)
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["data"]["status"] == "FAILED"

    row = await session.scalar(
        select(HarnessRun).where(HarnessRun.harness_run_id == "hr-1")
    )
    assert row is not None
    assert row.tenant_id == TENANT
    assert row.workspace_id == "demo-ws"
    assert row.status == "FAILED"
    assert ("resume", "hr-1", "continue") in fake_client.calls

    actions = set(
        (
            await session.scalars(
                select(AuditLog.action).where(
                    AuditLog.tenant_id == TENANT,
                    AuditLog.resource_type == "harness_run",
                    AuditLog.resource_id == row.id,
                )
            )
        ).all()
    )
    assert {
        "harness.run.create",
        "harness.pause",
        "harness.resume",
        "harness.cancel",
    } <= actions


async def test_interrupt_forwards_payload_and_audits(
    client, admin_token, fake_client, session
):
    await _create_run(client, admin_token)
    response = await client.post(
        "/api/v1/harness/runs/hr-1/interrupt",
        json={
            "instruction": "回滚到第二步",
            "source": "voice_barge_in",
            "mode": "REWIND_AND_BRANCH",
            "target_step_id": "step-2",
            "transcript_confidence": 0.9,
        },
        headers=auth_headers(admin_token),
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == "INTERRUPTED"
    assert (
        "interrupt",
        "hr-1",
        {
            "instruction": "回滚到第二步",
            "source": "voice_barge_in",
            "mode": "REWIND_AND_BRANCH",
            "target_step_id": "step-2",
            "transcript_confidence": 0.9,
        },
    ) in fake_client.calls

    audit = await session.scalar(
        select(AuditLog).where(AuditLog.action == "harness.interrupt")
    )
    assert audit is not None
    assert audit.detail["run_id"] == "hr-1"


# ---------------------------------------------------------------- tenant scope


async def test_tenant_cannot_read_other_run_and_list_is_tenant_scoped(
    client, admin_token, other_tenant_token, fake_client
):
    run_a = await _create_run(client, admin_token, workspace_id="ws-a")
    run_b = await _create_run(client, other_tenant_token, workspace_id="ws-b")
    assert run_a["run_id"] == "hr-1"
    assert run_b["run_id"] == "hr-2"

    denied = await client.get(
        "/api/v1/harness/runs/hr-1", headers=auth_headers(other_tenant_token)
    )
    assert denied.status_code == 404
    assert denied.json()["code"] == 404
    # 跨租户在查库阶段就 404，绝不能回源控制面。
    assert ("get_run", "hr-1") not in fake_client.calls

    list_a = (
        await client.get(
            "/api/v1/harness/runs", headers=auth_headers(admin_token)
        )
    ).json()["data"]
    assert [item["run_id"] for item in list_a] == ["hr-1"]

    list_b = (
        await client.get(
            "/api/v1/harness/runs", headers=auth_headers(other_tenant_token)
        )
    ).json()["data"]
    assert [item["run_id"] for item in list_b] == ["hr-2"]


async def test_list_runs_is_paginated_without_control_n_plus_one(
    client, admin_token, fake_client, session
):
    session.add_all(
        HarnessRun(
            tenant_id=TENANT,
            harness_run_id=f"seed-{index}",
            workspace_id=f"ws-{index}",
            trace_id=f"tr-{index}",
            status="COMPLETED",
        )
        for index in range(25)
    )
    await session.flush()

    listed = await client.get(
        "/api/v1/harness/runs", headers=auth_headers(admin_token)
    )
    assert listed.status_code == 200, listed.text
    rows = listed.json()["data"]
    assert len(rows) == 20
    # The list is a local projection: no per-row control-plane GET/commit.
    assert fake_client.calls == []
    assert all(row["workspace_commit"] is None for row in rows)

    too_large = await client.get(
        "/api/v1/harness/runs?limit=101", headers=auth_headers(admin_token)
    )
    assert too_large.status_code == 422


# --------------------------------------------------------------------- enabled


async def test_disabled_returns_404_and_does_not_construct_httpx(
    client, admin_token, monkeypatch
):
    monkeypatch.setattr(get_settings(), "harness_enabled", False)
    constructed: list[int] = []

    class ExplodingClient:
        def __init__(self, *args, **kwargs):
            constructed.append(1)
            raise AssertionError("disabled 时不得构造 HarnessControlClient")

    monkeypatch.setattr(
        "app.api.v1.harness.HarnessControlClient", ExplodingClient
    )

    response = await client.get(
        "/api/v1/harness/runs", headers=auth_headers(admin_token)
    )
    assert response.status_code == 404
    assert response.json()["message"] == "harness_disabled"
    assert constructed == []

    write = await client.post(
        "/api/v1/harness/runs",
        json={"task": {}, "workspace_id": "demo-ws"},
        headers=auth_headers(admin_token),
    )
    assert write.status_code == 404
    assert write.json()["message"] == "harness_disabled"
    assert constructed == []


# ---------------------------------------------------------------- strict body


async def test_strict_bodies_reject_extra_bad_workspace_and_bad_mode(
    client, admin_token, fake_client
):
    headers = auth_headers(admin_token)

    extra = await client.post(
        "/api/v1/harness/runs",
        json={"task": {}, "workspace_id": "demo-ws", "surprise": True},
        headers=headers,
    )
    assert extra.status_code == 422
    assert extra.json()["code"] == 422

    bad_workspace = await client.post(
        "/api/v1/harness/runs",
        json={"task": {}, "workspace_id": "bad workspace!"},
        headers=headers,
    )
    assert bad_workspace.status_code == 422

    await _create_run(client, admin_token)
    bad_mode = await client.post(
        "/api/v1/harness/runs/hr-1/interrupt",
        json={"instruction": "x", "mode": "SIDEWAYS"},
        headers=headers,
    )
    assert bad_mode.status_code == 422
    assert not any(call[0] == "interrupt" for call in fake_client.calls)


# ------------------------------------------------------------- error mapping


@pytest.mark.parametrize(
    ("status", "expected_status"),
    [(404, 404), (409, 409), (503, 503)],
)
async def test_control_errors_map_to_backend_envelope(
    client, admin_token, fake_client, status, expected_status
):
    fake_client.create_error = HarnessClientError(
        status, "control boom", status=status, detail={"reason": "boom"}
    )
    response = await client.post(
        "/api/v1/harness/runs",
        json={"task": {}, "workspace_id": "demo-ws"},
        headers=auth_headers(admin_token),
    )
    assert response.status_code == expected_status
    body = response.json()
    assert body["code"] == expected_status
    assert body["message"] == "control boom"
    assert set(body) == {"code", "message", "data", "trace_id"}
    assert body["data"]["control_code"] == status


# --------------------------------------------------------- pass-through paths


async def test_trace_diff_checkpoints_rollback_replay_forward(
    client, admin_token, fake_client, session
):
    await _create_run(client, admin_token)
    headers = auth_headers(admin_token)

    trace = await client.get("/api/v1/harness/runs/hr-1/trace", headers=headers)
    assert trace.status_code == 200
    assert trace.json()["data"]["trace_id"] == "tr-1"

    diff = await client.get(
        "/api/v1/harness/runs/hr-1/workspace/diff",
        params={"from_hash": "a", "to_hash": "b"},
        headers=headers,
    )
    assert diff.status_code == 200
    assert diff.json()["data"]["from_hash"] == "a"

    checkpoints = await client.get(
        "/api/v1/harness/workspaces/demo-ws/checkpoints", headers=headers
    )
    assert checkpoints.status_code == 200
    assert checkpoints.json()["data"]["checkpoints"]

    rollback = await client.post(
        "/api/v1/harness/workspaces/demo-ws/rollback",
        json={"step_id": "cp-1"},
        headers=headers,
    )
    assert rollback.status_code == 200
    assert rollback.json()["data"]["step_id"] == "cp-1"

    replay = await client.post(
        "/api/v1/harness/runs/hr-1/replay",
        json={"mode": "DETERMINISTIC_MOCK", "llm_mode": "recorded"},
        headers=headers,
    )
    assert replay.status_code == 200
    assert replay.json()["data"]["mode"] == "DETERMINISTIC_MOCK"

    actions = set(
        (
            await session.scalars(
                select(AuditLog.action).where(
                    AuditLog.tenant_id == TENANT,
                    AuditLog.action.in_(["harness.rollback", "harness.replay"]),
                )
            )
        ).all()
    )
    assert actions == {"harness.rollback", "harness.replay"}


# ------------------------------------------------- workspace tenant isolation


async def test_workspace_ops_require_current_tenant_run(
    client, admin_token, other_tenant_token, fake_client
):
    await _create_run(client, admin_token, workspace_id="tenant-a-ws")
    other_headers = auth_headers(other_tenant_token)

    checkpoints = await client.get(
        "/api/v1/harness/workspaces/tenant-a-ws/checkpoints",
        headers=other_headers,
    )
    assert checkpoints.status_code == 404
    assert checkpoints.json()["message"] == "workspace_not_found"

    rollback = await client.post(
        "/api/v1/harness/workspaces/tenant-a-ws/rollback",
        json={"step_id": "cp-1"},
        headers=other_headers,
    )
    assert rollback.status_code == 404
    assert not any(
        call[0] in {"get_checkpoints", "rollback"} for call in fake_client.calls
    )

    # 同一全局 workspace_id 不能被第二个租户复用，且不会触达控制面。
    before = len(fake_client.calls)
    reuse = await client.post(
        "/api/v1/harness/runs",
        json={"task": {}, "workspace_id": "tenant-a-ws"},
        headers=other_headers,
    )
    assert reuse.status_code == 404
    assert len(fake_client.calls) == before


async def test_workspace_ops_reject_unknown_workspace(
    client, admin_token, fake_client
):
    headers = auth_headers(admin_token)
    response = await client.get(
        "/api/v1/harness/workspaces/never-created/checkpoints",
        headers=headers,
    )
    assert response.status_code == 404
    assert not any(call[0] == "get_checkpoints" for call in fake_client.calls)


# ------------------------------------------------- invalid control projection


async def test_invalid_control_projection_is_bad_gateway_and_not_persisted(
    client, admin_token, fake_client, session
):
    async def bad_create(_payload):
        return {"run_id": "hr-bad", "trace_id": "tr", "status": "BROKEN"}

    fake_client.create_run = bad_create
    response = await client.post(
        "/api/v1/harness/runs",
        json={"task": {}, "workspace_id": "demo-ws"},
        headers=auth_headers(admin_token),
    )
    assert response.status_code == 502
    assert response.json()["data"]["code"] == "invalid_response"
    assert (
        await session.scalar(
            select(HarnessRun).where(HarnessRun.harness_run_id == "hr-bad")
        )
        is None
    )


async def test_long_user_agent_does_not_break_create(
    client, admin_token, fake_client
):
    headers = {
        **auth_headers(admin_token),
        "User-Agent": "u" * 400,
    }
    response = await client.post(
        "/api/v1/harness/runs",
        json={"task": {}, "workspace_id": "demo-ws"},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["data"]["run_id"] == "hr-1"


async def test_control_workspace_key_is_tenant_namespaced(
    client, admin_token, fake_client
):
    from app.services.harness_service import control_workspace_id

    await _create_run(client, admin_token, workspace_id="demo-ws")
    create_call = next(call for call in fake_client.calls if call[0] == "create_run")
    control_key = create_call[1]["workspace_id"]
    assert control_key == control_workspace_id(TENANT, "demo-ws")
    assert control_key != "demo-ws"
    assert len(control_key) == 64

    headers = auth_headers(admin_token)
    await client.get(
        "/api/v1/harness/workspaces/demo-ws/checkpoints", headers=headers
    )
    await client.post(
        "/api/v1/harness/workspaces/demo-ws/rollback",
        json={"step_id": "cp-1"},
        headers=headers,
    )
    forwarded = {
        call[1]
        for call in fake_client.calls
        if call[0] in {"get_checkpoints", "rollback"}
    }
    assert forwarded == {control_key}
