"""0012_vision_claim_dispatch: Vision 轮询声明与派发恢复字段

- ``claim_token`` / ``claimed_at``: poller 处理单个任务前写入的数据库声明，
  配合 ``FOR UPDATE SKIP LOCKED`` 保证多 poller 不重复调度同一任务。
- ``dispatch_pending``: 派发已发起但尚未确认成功；崩溃/失败后由轮询器按
  退避与 ``vision_max_retries`` 上限恢复。
"""

from alembic import op
import sqlalchemy as sa

revision = "0012_vision_claim_dispatch"
down_revision = "0011_workflow_leases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "vision_tasks",
        sa.Column("claim_token", sa.String(36), nullable=True),
    )
    op.add_column(
        "vision_tasks",
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "vision_tasks",
        sa.Column(
            "dispatch_pending",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("vision_tasks", "dispatch_pending")
    op.drop_column("vision_tasks", "claimed_at")
    op.drop_column("vision_tasks", "claim_token")
