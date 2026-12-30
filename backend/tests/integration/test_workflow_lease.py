"""Phase 1 batch 4：工作流节点租约栅栏与 stale 重投上限测试。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from app.core.tenancy import reset_tenant_id, set_tenant_id
from app.models.run import WorkflowNodeRun, WorkflowRun
from app.services.run_service import reclaim_stale_runs
from app.workflow.engine import WorkflowEngine
from tests.conftest import TENANT


@pytest.fixture
def tenant_context():
    token = set_tenant_id(TENANT)
    yield TENANT
    reset_tenant_id(token)


async def _seed_run_node(
    session,
    *,
    run_status: str = "running",
    node_status: str = "pending",
    heartbeat_at: datetime | None = None,
    stale_requeue_count: int = 0,
) -> tuple[WorkflowRun, WorkflowNodeRun]:
    run = WorkflowRun(
        tenant_id=TENANT,
        workflow_version_id=1,
        status=run_status,
        stale_requeue_count=stale_requeue_count,
        started_at=datetime.now(timezone.utc),
    )
    session.add(run)
    await session.flush()
    node = WorkflowNodeRun(
        tenant_id=TENANT,
        run_id=run.id,
        node_id="start",
        node_type="start",
        status=node_status,
        heartbeat_at=heartbeat_at,
    )
    session.add(node)
    await session.flush()
    return run, node


async def test_old_worker_write_rejected_after_lease_takeover(
    session, session_factory, tenant_context
):
    run, node = await _seed_run_node(session)
    engine = WorkflowEngine(
        session,
        run.id,
        stale_after_s=60,
        heartbeat_factory=session_factory,
        heartbeat_interval_s=0.01,
    )
    assert await engine._mark_running(node) is True
    assert node.lease_token
    first_epoch = node.lease_epoch

    # 模拟另一 worker 在心跳过期后接管节点：新 token + epoch 递增。
    now = datetime.now(timezone.utc)
    await session.execute(
        update(WorkflowNodeRun)
        .where(WorkflowNodeRun.id == node.id)
        .values(
            status="running",
            heartbeat_at=now,
            lease_token="new-worker-token",
            lease_epoch=first_epoch + 1,
        )
    )
    await session.commit()
    await session.refresh(node)
    assert node.lease_token == "new-worker-token"

    # 旧 worker 的成功/失败写回都必须被拒绝，不能覆盖接管者的状态。
    success = await engine._succeed_node(node, {"stale": True})
    assert success.status == "lease_lost"
    failure = await engine._fail_node(node, "old_error", "旧 worker 失败")
    assert failure.status == "lease_lost"

    await session.refresh(node)
    assert node.status == "running"
    assert node.output is None
    assert node.error is None
    assert node.lease_token == "new-worker-token"

    # 旧 worker 的心跳续租也不能刷新他人租约的 heartbeat_at。
    old_heartbeat = now - timedelta(seconds=30)
    await session.execute(
        update(WorkflowNodeRun)
        .where(WorkflowNodeRun.id == node.id)
        .values(heartbeat_at=old_heartbeat)
    )
    await session.commit()
    engine._lease_tokens[node.id] = "old-token"
    task = engine._start_heartbeat(node.id)
    assert task is not None
    # 租约不匹配时心跳循环应在首次更新命中 0 行后立即退出。
    await asyncio.wait_for(task, timeout=1.0)
    await session.refresh(node)
    assert node.heartbeat_at == old_heartbeat


async def test_stale_requeue_cap_fails_run_with_stale_exceeded(
    session, tenant_context
):
    old = datetime.now(timezone.utc) - timedelta(seconds=120)
    run, node = await _seed_run_node(
        session, node_status="running", heartbeat_at=old
    )
    now = datetime.now(timezone.utc)

    requeued, failed = await reclaim_stale_runs(
        session, older_than_s=60, max_requeues=1, now=now
    )
    assert requeued == [run.id]
    assert failed == []
    await session.refresh(run)
    assert run.status == "running"
    assert run.stale_requeue_count == 1

    requeued, failed = await reclaim_stale_runs(
        session, older_than_s=60, max_requeues=1, now=now
    )
    assert requeued == []
    assert failed == [run.id]
    await session.refresh(run)
    assert run.status == "failed"
    assert run.error == "stale_exceeded"
    assert run.finished_at is not None
    await session.refresh(node)
    assert node.status == "skipped"


async def test_engine_refuses_run_above_stale_requeue_cap(session, tenant_context):
    run, _node = await _seed_run_node(
        session, run_status="running", stale_requeue_count=4
    )
    result = await WorkflowEngine(
        session, run.id, max_stale_requeues=3
    ).run()
    assert result.status == "failed"
    assert result.error == "stale_exceeded"
    await session.refresh(run)
    assert run.status == "failed"
    assert run.error == "stale_exceeded"
