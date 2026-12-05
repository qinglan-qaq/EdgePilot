"""审批节点的 Harness checkpoint / 回滚联动。

工作流审批与 Harness run 通过 ``harness_runs.workflow_run_id`` 关联。挂起前
创建 checkpoint，拒绝时回滚到同一 step；没有关联 run 时两个操作都是 no-op，
不构造 HTTP 客户端。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import Conflict
from app.core.tenancy import get_tenant_id
from app.harness.client import HarnessControlClient
from app.repositories.harness_repo import HarnessRepo
from app.services.audit_service import AuditService
from app.services.harness_service import control_workspace_id


def _client() -> HarnessControlClient:
    settings = get_settings()
    return HarnessControlClient(
        settings.harness_control_url,
        settings.harness_control_token,
        settings.harness_control_timeout_s,
    )


async def _linked_row(session: AsyncSession, run: Any) -> Any:
    # 关闭开关时不得触碰控制面，即使库里残留关联行。
    if not get_settings().harness_enabled:
        return None
    return await HarnessRepo(session).get_by_workflow_run_id(run.id)


async def checkpoint_harness_for_workflow_run(
    session: AsyncSession, run: Any, step_id: str
) -> Any:
    """为工作流运行关联的 Harness run 创建审批 checkpoint。

    没有关联 run 时返回 ``None``；控制面失败转成 ``Conflict``，让审批挂起
    失败而不是在缺少 checkpoint 的情况下继续。
    """
    row = await _linked_row(session, run)
    if row is None:
        return None

    client = _client()
    try:
        try:
            data = await client.create_checkpoint(
                control_workspace_id(get_tenant_id(), row.workspace_id),
                step_id,
            )
        except Exception as exc:  # noqa: BLE001 - 统一失败信号
            raise Conflict("harness_checkpoint_failed") from exc
        await AuditService.write(
            session,
            action="harness.checkpoint",
            resource_type="harness_run",
            resource_id=row.id,
            detail={
                "workspace_id": row.workspace_id,
                "step_id": step_id,
                "harness_run_id": row.harness_run_id,
            },
            # 与审批状态写在同一事务里，避免提前 commit 释放 decide() 的
            # SELECT ... FOR UPDATE 行锁。
            commit=False,
        )
        return data
    finally:
        await client.close()


async def rollback_harness_for_workflow_run(
    session: AsyncSession, run: Any, step_id: str
) -> Any:
    """审批拒绝时回滚关联 Harness run 到审批 checkpoint。

    没有关联 run 时返回 ``None``；回滚失败转成 ``Conflict``，调用方不得
    在未回滚的情况下推进审批拒绝。
    """
    row = await _linked_row(session, run)
    if row is None:
        return None

    client = _client()
    try:
        try:
            data = await client.rollback(
                control_workspace_id(get_tenant_id(), row.workspace_id),
                step_id,
            )
        except Exception as exc:  # noqa: BLE001 - 统一失败信号
            raise Conflict("harness_rollback_failed") from exc
        await AuditService.write(
            session,
            action="harness.rollback",
            resource_type="harness_run",
            resource_id=row.id,
            detail={
                "workspace_id": row.workspace_id,
                "step_id": step_id,
                "harness_run_id": row.harness_run_id,
            },
            # 与审批状态写在同一事务里，避免提前 commit 释放 decide() 的
            # SELECT ... FOR UPDATE 行锁。
            commit=False,
        )
        return data
    finally:
        await client.close()


__all__ = [
    "checkpoint_harness_for_workflow_run",
    "rollback_harness_for_workflow_run",
]
