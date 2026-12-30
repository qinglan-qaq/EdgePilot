"""0010_mqtt_processed: MQTT 上行持久化幂等表

Redis/内存去重是不可靠快速路径；失败事务或进程重启不得永久吞掉重投消息。
``(tenant_id, node_key, msg_id)`` 唯一，由 handler 与业务写入同事务提交。
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0010_mqtt_processed"
down_revision = "0009_harness"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mqtt_processed_messages",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("node_key", sa.String(64), nullable=False),
        sa.Column("msg_id", sa.String(128), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column(
            "processed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "tenant_id", "node_key", "msg_id",
            name="uq_mqtt_processed_tenant_node_msg",
        ),
    )
    op.create_index(
        "ix_mqtt_processed_messages_tenant_id",
        "mqtt_processed_messages",
        ["tenant_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_mqtt_processed_messages_tenant_id",
        table_name="mqtt_processed_messages",
    )
    op.drop_table("mqtt_processed_messages")
