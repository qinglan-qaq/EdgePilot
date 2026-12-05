"""Harness 运行数据访问：所有查询按当前租户过滤。"""

from __future__ import annotations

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

    async def list(self) -> list[HarnessRun]:
        rows = await self.session.scalars(
            self.select().order_by(
                self.model.created_at.desc(), self.model.id.desc()
            )
        )
        return list(rows.all())
