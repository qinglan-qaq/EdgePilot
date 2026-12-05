"""0009_harness: Harness 运行投影表

EdgePilot 后端只保存控制面 run 的租户内索引与最近状态快照；Runtime/Trace
的真相仍在 ``harness-control``。``harness_run_id`` 全局唯一，列表查询走
``(tenant_id, created_at DESC)``。
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0009_harness"
down_revision = "0008_vision_trace"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "harness_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workflow_run_id", sa.BigInteger()),
        sa.Column("harness_run_id", sa.String(64), nullable=False),
        sa.Column("workspace_id", sa.String(64), nullable=False),
        sa.Column("trace_id", sa.String(32), nullable=False, server_default=""),
        sa.Column("status", sa.String(32), nullable=False, server_default="INIT"),
        sa.Column("current_step_id", sa.String(128)),
        sa.Column("budget_json", postgresql.JSONB()),
        sa.Column("created_by", sa.BigInteger()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "harness_run_id", name="uq_harness_runs_harness_run_id"
        ),
    )
    op.create_index("ix_harness_runs_tenant_id", "harness_runs", ["tenant_id"])
    op.create_index(
        "ix_harness_runs_tenant_created",
        "harness_runs",
        ["tenant_id", sa.text("created_at DESC")],
    )


def downgrade() -> None:
    op.drop_index("ix_harness_runs_tenant_created", table_name="harness_runs")
    op.drop_index("ix_harness_runs_tenant_id", table_name="harness_runs")
    op.drop_table("harness_runs")
