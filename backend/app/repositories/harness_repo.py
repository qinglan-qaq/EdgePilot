"""Harness 运行数据访问：所有查询按当前租户过滤。"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.harness import HarnessRun
from app.repositories.base import BaseRepository


class HarnessRepo(BaseRepository[HarnessRun]):
    model = HarnessRun

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    async def get_by_harness_run_id(
        self, harness_run_id: str
    ) -> HarnessRun | None:
        """租户内按控制面 run_id 查行；跨租户与不存在都返回 ``None``。"""
        return await self.session.scalar(
            self.select(self.model.harness_run_id == harness_run_id)
        )

    async def get_by_workspace_id(
        self, workspace_id: str
    ) -> HarnessRun | None:
        """租户内按工作区查最近一条运行；没有本租户运行即视为不存在。"""
        return await self.session.scalar(
            self.select(self.model.workspace_id == workspace_id).order_by(
                self.model.created_at.desc(), self.model.id.desc()
            )
        )

    async def get_by_workflow_run_id(
        self, workflow_run_id: int
    ) -> HarnessRun | None:
        """租户内按工作流运行查最近关联的 Harness 运行。"""
        return await self.session.scalar(
            self.select(
                self.model.workflow_run_id == workflow_run_id
            ).order_by(
                self.model.created_at.desc(), self.model.id.desc()
            )
        )

    async def workspace_owned_by_other_tenant(
        self, workspace_id: str
    ) -> bool:
        """工作区 ID 是控制面全局键；已被其他租户占用时当前租户不得复用。"""
        from app.core.tenancy import get_tenant_id

        row = await self.session.scalar(
            select(self.model.id)
            .where(
                self.model.workspace_id == workspace_id,
                self.model.tenant_id != get_tenant_id(),
            )
            .limit(1)
        )
        return row is not None

    async def list(self, limit: int) -> list[HarnessRun]:
        rows = await self.session.scalars(
            self.select()
            .order_by(
                self.model.created_at.desc(), self.model.id.desc()
            )
            .limit(limit)
        )
        return list(rows.all())
