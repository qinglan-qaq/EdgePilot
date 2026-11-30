"""0007_device_adapter: 设备接入适配层三张表与 devices 扩展列

新增 ``device_connections`` / ``device_points`` / ``device_probe_results``，
并给 ``devices`` 增加 ``category`` / ``fail_streak`` / ``external_key``。
``external_key`` 仅在非空时参与租户内唯一约束（部分唯一索引）。
本迁移不改动其它既有表结构。
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0007_device_adapter"
down_revision = "0006_vision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "device_connections",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("device_id", sa.BigInteger(), nullable=False),
        sa.Column("protocol", sa.String(32), nullable=False),
        sa.Column("endpoint", sa.String(512), nullable=False),
        sa.Column("endpoint_enc", sa.String(1024)),
        sa.Column("auth_enc", sa.String(1024)),
        sa.Column("params", postgresql.JSONB(), nullable=False,
                  server_default=sa.text("'{}'::jsonb")),
        sa.Column("capabilities", postgresql.ARRAY(sa.String(32)), nullable=False,
                  server_default=sa.text("'{}'::text[]")),
        sa.Column("profile_version", sa.SmallInteger(), nullable=False, server_default="1"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("version", sa.SmallInteger(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.UniqueConstraint("tenant_id", "device_id", "protocol",
                            name="uq_device_connections_protocol"),
    )
    op.create_index("ix_device_connections_tenant_id", "device_connections", ["tenant_id"])
    op.create_index("ix_device_connections_tenant_active", "device_connections",
                    ["tenant_id", "is_active"])

    op.create_table(
        "device_points",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("connection_id", sa.BigInteger(), nullable=False),
        sa.Column("key", sa.String(64), nullable=False),
        sa.Column("direction", sa.String(8), nullable=False, server_default="read"),
        sa.Column("address", postgresql.JSONB(), nullable=False,
                  server_default=sa.text("'{}'::jsonb")),
        sa.Column("data_type", sa.String(16)),
        sa.Column("unit", sa.String(16)),
        sa.Column("scale", sa.Float(), nullable=False, server_default="1"),
        sa.Column("deadband", sa.Float(), nullable=False, server_default="0"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.UniqueConstraint("connection_id", "key", name="uq_device_points_key"),
    )
    op.create_index("ix_device_points_tenant_id", "device_points", ["tenant_id"])

    op.create_table(
        "device_probe_results",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("device_id", sa.BigInteger(), nullable=False),
        sa.Column("connection_id", sa.BigInteger()),
        sa.Column("capability", sa.String(32), nullable=False),
        sa.Column("ok", sa.Boolean(), nullable=False),
        sa.Column("condition", sa.String(16), nullable=False, server_default="ok"),
        sa.Column("error_code", sa.String(32)),
        sa.Column("error_message", sa.String(512)),
        sa.Column("width", sa.BigInteger()),
        sa.Column("height", sa.BigInteger()),
        sa.Column("codec", sa.String(32)),
        sa.Column("fps", sa.Float()),
        sa.Column("bitrate", sa.BigInteger()),
        sa.Column("latency_ms", sa.BigInteger()),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )
    op.create_index("ix_device_probe_results_tenant_id", "device_probe_results", ["tenant_id"])
    op.create_index("ix_device_probe_results_device_checked", "device_probe_results",
                    ["device_id", sa.text("checked_at DESC")])

    op.add_column("devices", sa.Column("category", sa.String(16), nullable=False,
                                       server_default="other"))
    op.add_column("devices", sa.Column("fail_streak", sa.SmallInteger(), nullable=False,
                                       server_default="0"))
    op.add_column("devices", sa.Column("external_key", sa.String(64)))
    op.execute(
        """
        CREATE UNIQUE INDEX uq_devices_tenant_external_key
        ON devices (tenant_id, external_key)
        WHERE external_key IS NOT NULL
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_devices_tenant_external_key")
    op.drop_column("devices", "external_key")
    op.drop_column("devices", "fail_streak")
    op.drop_column("devices", "category")

    op.drop_index("ix_device_probe_results_device_checked", table_name="device_probe_results")
    op.drop_index("ix_device_probe_results_tenant_id", table_name="device_probe_results")
    op.drop_table("device_probe_results")

    op.drop_index("ix_device_points_tenant_id", table_name="device_points")
    op.drop_table("device_points")

    op.drop_index("ix_device_connections_tenant_active", table_name="device_connections")
    op.drop_index("ix_device_connections_tenant_id", table_name="device_connections")
    op.drop_table("device_connections")
