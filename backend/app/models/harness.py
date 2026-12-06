"""Harness 运行行：EdgePilot 侧对控制面 run 的租户内投影。

控制面拥有 Runtime 与 Trace 的真相；EdgePilot 只保存路由所需的
``harness_run_id`` / ``trace_id`` / ``workspace_id`` 与最近一次状态快照。
"""

from sqlalchemy import (
    BigInteger,
    Identity,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantMixin, TimestampMixin


class HarnessRun(TenantMixin, TimestampMixin, Base):
    __tablename__ = "harness_runs"
    __table_args__ = (
        UniqueConstraint(
            "harness_run_id", name="uq_harness_runs_harness_run_id"
        ),
        Index(
            "ix_harness_runs_tenant_created",
            "tenant_id",
            text("created_at DESC"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    workflow_run_id: Mapped[int | None] = mapped_column(BigInteger)
    harness_run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    trace_id: Mapped[str] = mapped_column(String(32), nullable=False, server_default="")
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="INIT"
    )
    current_step_id: Mapped[str | None] = mapped_column(String(128))
    budget_json: Mapped[dict | None] = mapped_column(JSONB)
    created_by: Mapped[int | None] = mapped_column(BigInteger)
