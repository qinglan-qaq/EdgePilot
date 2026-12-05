"""``harness_task`` 节点与审批 checkpoint/回滚联动。

全部使用注入的执行器与进程内控制面客户端替身；不启动 worker、不发 HTTP。
测试只断言公开行为：节点终态、执行器入参、checkpoint/rollback 调用与运行状态。
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from app.core.exceptions import Conflict
from app.core.tenancy import reset_tenant_id, set_tenant_id
from app.harness.client import HarnessClientError
from app.models.harness import HarnessRun
from app.models.run import WorkflowNodeRun, WorkflowRun
from app.services.harness_service import control_workspace_id
from app.services.run_service import RunService
from app.workflow.engine import WorkflowEngine
from app.workflow.validator import validate_dsl
from tests.conftest import TENANT, auth_headers

HARNESS_NODE = "run"
REVIEW_NODE = "review"


@pytest.fixture
def tenant_context():
    token = set_tenant_id(TENANT)
    yield TENANT
    reset_tenant_id(token)


@pytest.fixture(autouse=True)
def _harness_enabled(monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "harness_enabled", True)


class FakeHarnessClient:
    """控制面客户端替身：记录 checkpoint/rollback，可按需失败。"""

    def __init__(
        self,
        *,
        checkpoint_error: Exception | None = None,
        rollback_error: Exception | None = None,
    ) -> None:
        self.checkpoints: list[tuple[str, str]] = []
        self.rollbacks: list[tuple[str, str]] = []
        self.closed = 0
        self._checkpoint_error = checkpoint_error
        self._rollback_error = rollback_error

    async def create_checkpoint(self, workspace_id: str, step_id: str):
        if self._checkpoint_error is not None:
            raise self._checkpoint_error
        self.checkpoints.append((workspace_id, step_id))
        return {"step_id": step_id, "commit_hash": "abc"}

    async def rollback(self, workspace_id: str, step_id: str):
        if self._rollback_error is not None:
            raise self._rollback_error
        self.rollbacks.append((workspace_id, step_id))
        return {"rolled_back": True, "commit_hash": "abc"}

    async def close(self) -> None:
        self.closed += 1


def _install_fake_client(monkeypatch, fake: FakeHarnessClient) -> list[tuple]:
    created: list[tuple] = []

    def factory(*args: Any, **kwargs: Any) -> FakeHarnessClient:
        created.append((args, kwargs))
        return fake

    monkeypatch.setattr(
        "app.harness.approval.HarnessControlClient", factory
    )
    return created


def _disallow_client(monkeypatch) -> None:
    def factory(*args: Any, **kwargs: Any):
        raise AssertionError("不应为无关联 Harness run 构造客户端")

    monkeypatch.setattr(
        "app.harness.approval.HarnessControlClient", factory
    )


def _harness_dsl(
    *,
    node_overrides: dict[str, Any] | None = None,
) -> dict:
    node: dict[str, Any] = {
        "id": HARNESS_NODE,
        "type": "harness_task",
        "workspace_id": "demo-ws",
        "task": {"goal": "demo"},
        "timeout_ms": 5000,
    }
    if node_overrides:
        node.update(node_overrides)
    return {
        "nodes": [
            {"id": "start", "type": "start", "timeout_ms": 1000},
            node,
            {"id": "end", "type": "end", "timeout_ms": 1000},
        ],
        "edges": [
            {"from": "start", "to": HARNESS_NODE},
            {"from": HARNESS_NODE, "to": "end"},
        ],
    }


def _approval_dsl(approvers: list[str] | None = None) -> dict:
    return {
        "nodes": [
            {"id": "start", "type": "start", "timeout_ms": 1000},
            {
                "id": REVIEW_NODE,
                "type": "approval",
                "title": "请审批",
                "approvers": approvers or ["admin"],
                "timeout_ms": 60000,
            },
            {"id": "end", "type": "end", "timeout_ms": 1000},
        ],
        "edges": [
            {"from": "start", "to": REVIEW_NODE},
            {"from": REVIEW_NODE, "to": "end"},
        ],
    }


def _fake_executor(result: dict):
    calls: list[dict[str, Any]] = []

    async def executor(
        *,
        task: dict,
        workspace_id: str,
        tools: list[str],
        config: dict | None,
        workflow_run: Any,
        session: Any,
    ) -> dict:
        calls.append(
            {
                "task": task,
                "workspace_id": workspace_id,
                "tools": tools,
                "config": config,
                "workflow_run": workflow_run,
                "session": session,
            }
        )
        return result

    return executor, calls


async def _create_run(
    client,
    token: str,
    session,
    dsl: dict,
    *,
    input_data: dict | None = None,
) -> int:
    created = await client.post(
        "/api/v1/workflows",
        json={"name": f"wf-harness-{uuid.uuid4().hex[:8]}", "dsl": dsl},
        headers=auth_headers(token),
    )
    assert created.status_code == 200, created.text
    workflow_id = created.json()["data"]["id"]
    published = await client.post(
        f"/api/v1/workflows/{workflow_id}/publish",
        headers=auth_headers(token),
    )
    assert published.status_code == 200, published.text
    run = await client.post(
        f"/api/v1/workflows/{workflow_id}/runs",
        json={"input": {"question": "q"} if input_data is None else input_data},
        headers=auth_headers(token),
    )
    assert run.status_code == 200, run.text
    return int(run.json()["data"]["id"])


async def _node_rows(session, run_id: int) -> dict[str, WorkflowNodeRun]:
    rows = (
        await session.scalars(
            select(WorkflowNodeRun)
            .where(WorkflowNodeRun.run_id == run_id)
            .order_by(WorkflowNodeRun.id)
        )
    ).all()
    return {row.node_id: row for row in rows}


async def _link_harness_run(
    session,
    workflow_run_id: int,
    *,
    workspace_id: str = "demo-ws",
    status: str = "EXECUTING_TOOL",
) -> HarnessRun:
    row = HarnessRun(
        tenant_id=TENANT,
        workflow_run_id=workflow_run_id,
        harness_run_id=f"hr-{uuid.uuid4().hex[:12]}",
        workspace_id=workspace_id,
        trace_id=uuid.uuid4().hex[:16],
        status=status,
    )
    session.add(row)
    await session.commit()
    return row


# ---------------------------------------------------------------- harness_task


async def test_harness_task_completed_succeeds_with_output(
    client, admin_token, session, tenant_context
) -> None:
    executor, calls = _fake_executor(
        {
            "run_id": "hr-1",
            "status": "COMPLETED",
            "output": {"answer": "done"},
            "trace_id": "tr-1",
        }
    )
    dsl = _harness_dsl(node_overrides={"input_map": {"goal": "$input.question"}})
    run_id = await _create_run(client, admin_token, session, dsl)

    result = await WorkflowEngine(
        session, run_id, harness_executor=executor
    ).run()

    assert result.status == "succeeded"
    rows = await _node_rows(session, run_id)
    assert rows[HARNESS_NODE].status == "succeeded"
    assert rows[HARNESS_NODE].output["status"] == "COMPLETED"
    assert rows[HARNESS_NODE].output["run_id"] == "hr-1"

    assert len(calls) == 1
    call = calls[0]
    assert call["workspace_id"] == "demo-ws"
    # input_map 覆盖节点 task 的同名键。
    assert call["task"] == {"goal": "q"}
    assert call["tools"] == []
    assert call["config"] is None
    assert call["workflow_run"].id == run_id


async def test_harness_task_failed_marks_node_and_run_failed(
    client, admin_token, session, tenant_context
) -> None:
    executor, _ = _fake_executor(
        {"run_id": "hr-2", "status": "FAILED", "error": "boom"}
    )
    run_id = await _create_run(
        client, admin_token, session, _harness_dsl()
    )

    result = await WorkflowEngine(
        session, run_id, harness_executor=executor
    ).run()

    assert result.status == "failed"
    rows = await _node_rows(session, run_id)
    assert rows[HARNESS_NODE].status == "failed"
    assert rows[HARNESS_NODE].error.startswith("harness_task_failed")
    run = await session.get(WorkflowRun, run_id)
    await session.refresh(run)
    assert run.status == "failed"
    assert "harness_task_failed" in (run.error or "")


async def test_harness_task_waiting_approval_is_mapped_to_failure(
    client, admin_token, session, tenant_context
) -> None:
    executor, _ = _fake_executor(
        {"run_id": "hr-3", "status": "WAITING_APPROVAL"}
    )
    run_id = await _create_run(
        client, admin_token, session, _harness_dsl()
    )

    result = await WorkflowEngine(
        session, run_id, harness_executor=executor
    ).run()

    # harness_task 不产生人工审批元数据，WAITING_APPROVAL 必须收敛为失败，
    # 否则 decide/expire 都无法处理该等待。
    assert result.status == "failed"
    rows = await _node_rows(session, run_id)
    assert rows[HARNESS_NODE].status == "failed"
    assert "harness_task_error" in (rows[HARNESS_NODE].error or "")


# ------------------------------------------------------------------ validator


def test_validator_accepts_valid_harness_task() -> None:
    report = validate_dsl(_harness_dsl())
    assert report.valid, report.errors


@pytest.mark.parametrize(
    "overrides",
    [
        {"task": None},
        {"task": {}},
        {"workspace_id": None},
        {"workspace_id": "bad ws!"},
        {"workspace_id": "x" * 65},
        {"tools": "harness.exec"},
        {"config": ["not", "a", "dict"]},
    ],
)
def test_validator_rejects_invalid_harness_task(overrides) -> None:
    report = validate_dsl(_harness_dsl(node_overrides=overrides))
    assert not report.valid
    assert any(
        error.code == "invalid_harness_task_node"
        for error in report.errors
    )


# -------------------------------------------------------------- approval hooks


async def test_approval_checkpoint_before_suspension(
    client, admin_token, session, tenant_context, monkeypatch
) -> None:
    run_id = await _create_run(
        client, admin_token, session, _approval_dsl(["admin"])
    )
    await _link_harness_run(session, run_id)
    fake = FakeHarnessClient()
    created = _install_fake_client(monkeypatch, fake)

    result = await WorkflowEngine(session, run_id).run()

    assert result.status == "waiting_approval"
    assert result.waiting_node_id == REVIEW_NODE
    control_id = control_workspace_id(TENANT, "demo-ws")
    assert fake.checkpoints == [(control_id, REVIEW_NODE)]
    assert fake.closed == 1
    assert len(created) == 1
    rows = await _node_rows(session, run_id)
    assert rows[REVIEW_NODE].status == "waiting_approval"


async def test_reject_rolls_back_then_fails_run(
    client, admin_token, session, seeded_users, tenant_context, monkeypatch
) -> None:
    run_id = await _create_run(
        client, admin_token, session, _approval_dsl(["admin"])
    )
    await _link_harness_run(session, run_id)
    fake = FakeHarnessClient()
    _install_fake_client(monkeypatch, fake)
    result = await WorkflowEngine(session, run_id).run()
    assert result.status == "waiting_approval"

    await RunService(session).decide(
        run_id, approve=False, user=seeded_users[0]
    )

    control_id = control_workspace_id(TENANT, "demo-ws")
    assert fake.rollbacks == [(control_id, REVIEW_NODE)]
    run = await session.get(WorkflowRun, run_id)
    await session.refresh(run)
    assert run.status == "failed"
    assert run.error == "approval_rejected"
    rows = await _node_rows(session, run_id)
    assert rows[REVIEW_NODE].status == "failed"
    assert rows[REVIEW_NODE].error == "approval_rejected"
    assert rows["end"].status == "skipped"


async def test_reject_rollback_failure_conflicts_and_keeps_waiting(
    client, admin_token, session, seeded_users, tenant_context, monkeypatch
) -> None:
    run_id = await _create_run(
        client, admin_token, session, _approval_dsl(["admin"])
    )
    await _link_harness_run(session, run_id)
    fake = FakeHarnessClient(
        rollback_error=HarnessClientError("boom", status=503)
    )
    _install_fake_client(monkeypatch, fake)
    result = await WorkflowEngine(session, run_id).run()
    assert result.status == "waiting_approval"

    with pytest.raises(Conflict):
        await RunService(session).decide(
            run_id, approve=False, user=seeded_users[0]
        )

    assert fake.rollbacks == []
    run = await session.get(WorkflowRun, run_id)
    await session.refresh(run)
    assert run.status == "waiting_approval"
    rows = await _node_rows(session, run_id)
    assert rows[REVIEW_NODE].status == "waiting_approval"
    assert rows[REVIEW_NODE].approval["decision"] is None


async def test_checkpoint_failure_blocks_suspension(
    client, admin_token, session, tenant_context, monkeypatch
) -> None:
    run_id = await _create_run(
        client, admin_token, session, _approval_dsl(["admin"])
    )
    await _link_harness_run(session, run_id)
    fake = FakeHarnessClient(
        checkpoint_error=HarnessClientError("nope", status=503)
    )
    _install_fake_client(monkeypatch, fake)

    result = await WorkflowEngine(session, run_id).run()

    assert result.status == "failed"
    rows = await _node_rows(session, run_id)
    assert rows[REVIEW_NODE].status == "failed"
    assert rows[REVIEW_NODE].error.startswith("harness_checkpoint_failed")
    run = await session.get(WorkflowRun, run_id)
    await session.refresh(run)
    assert run.status == "failed"


async def test_no_linked_harness_run_does_not_construct_client(
    client, admin_token, session, seeded_users, tenant_context, monkeypatch
) -> None:
    run_id = await _create_run(
        client, admin_token, session, _approval_dsl(["admin"])
    )
    _disallow_client(monkeypatch)

    result = await WorkflowEngine(session, run_id).run()
    assert result.status == "waiting_approval"

    await RunService(session).decide(
        run_id, approve=False, user=seeded_users[0]
    )
    run = await session.get(WorkflowRun, run_id)
    await session.refresh(run)
    assert run.status == "failed"
    assert run.error == "approval_rejected"


async def test_approval_helpers_are_noop_when_harness_disabled(
    monkeypatch, session, tenant_context
) -> None:
    from types import SimpleNamespace

    from app.core.config import get_settings
    from app.harness.approval import (
        checkpoint_harness_for_workflow_run,
        rollback_harness_for_workflow_run,
    )

    monkeypatch.setattr(get_settings(), "harness_enabled", False)
    _disallow_client(monkeypatch)
    run = SimpleNamespace(id=999999)

    assert await checkpoint_harness_for_workflow_run(session, run, "review") is None
    assert await rollback_harness_for_workflow_run(session, run, "review") is None
