"""0013_trace_capture_mode: 保存每条 trace 的采集模式

用于读侧权限判断：FULL 采集的 trace 只能由显式授权角色查看并写审计；
历史 trace 默认按 REDACTED 处理。
"""

from alembic import op
import sqlalchemy as sa

revision = "0013_trace_capture_mode"
down_revision = "0012_vision_claim_dispatch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "traces",
        sa.Column(
            "capture_mode",
            sa.String(16),
            nullable=False,
            server_default="REDACTED",
        ),
    )


def downgrade() -> None:
    op.drop_column("traces", "capture_mode")
