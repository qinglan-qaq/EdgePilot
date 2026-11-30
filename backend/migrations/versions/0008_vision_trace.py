"""0008_vision_trace: 视觉任务链路 trace_id

``VisionResultService.ingest`` 在入库时补记一条 ``source=vision_task`` 的
Trace；任务行保存 trace_id 供前端跳转。只加一列，不改既有数据。
"""

from alembic import op
import sqlalchemy as sa

revision = "0008_vision_trace"
down_revision = "0007_device_adapter"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("vision_tasks", sa.Column("trace_id", sa.String(32), nullable=True))


def downgrade() -> None:
    op.drop_column("vision_tasks", "trace_id")
