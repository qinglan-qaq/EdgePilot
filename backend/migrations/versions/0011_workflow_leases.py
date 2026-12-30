"""0011_workflow_leases: 工作流节点租约栅栏与 stale 重投计数

- ``workflow_node_runs``: 增加 ``lease_epoch`` / ``lease_token``，worker 每次抢占
  节点租约都会签发新 token；心跳、成功、失败写入必须匹配 token 才生效。
- ``workflow_runs``: 增加 ``stale_requeue_count``，限制 stale 扫描对同一运行的
  重投次数，超过上限收敛为 ``failed(stale_exceeded)``。
"""

from alembic import op
import sqlalchemy as sa

revision = "0011_workflow_leases"
down_revision = "0010_mqtt_processed"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "workflow_node_runs",
        sa.Column(
            "lease_epoch",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "workflow_node_runs",
        sa.Column("lease_token", sa.String(36), nullable=True),
    )
    op.add_column(
        "workflow_runs",
        sa.Column(
            "stale_requeue_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )


def downgrade() -> None:
    op.drop_column("workflow_runs", "stale_requeue_count")
    op.drop_column("workflow_node_runs", "lease_token")
    op.drop_column("workflow_node_runs", "lease_epoch")
