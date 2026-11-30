"""设备接入适配层：连接、点位与探测记录。

PR1 只落库结构与最小元数据；连接凭据的整段加密（endpoint_enc/auth_enc）
与点位读写调度在后续 PR 实现。
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    Identity,
    Index,
    SmallInteger,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantMixin, TimestampMixin


class DeviceConnection(TenantMixin, TimestampMixin, Base):
    """设备的一种接入协议连接；同一设备同一协议只允许一条。"""

    __tablename__ = "device_connections"
    __table_args__ = (
        UniqueConstraint("tenant_id", "device_id", "protocol", name="uq_device_connections_protocol"),
        Index("ix_device_connections_tenant_active", "tenant_id", "is_active"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    device_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    protocol: Mapped[str] = mapped_column(String(32), nullable=False)
    endpoint: Mapped[str] = mapped_column(String(512), nullable=False)
    endpoint_enc: Mapped[str | None] = mapped_column(String(1024))  # PR1 不写入，留作整段加密
    auth_enc: Mapped[str | None] = mapped_column(String(1024))
    params: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    capabilities: Mapped[list[str]] = mapped_column(ARRAY(String(32)), nullable=False,
                                                    server_default=text("'{}'::text[]"))
    profile_version: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    version: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")


class DevicePoint(TenantMixin, TimestampMixin, Base):
    """连接上的一个读写点位；同一连接内 key 唯一。"""

    __tablename__ = "device_points"
    __table_args__ = (UniqueConstraint("connection_id", "key", name="uq_device_points_key"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    connection_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False, server_default="read")
    address: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    data_type: Mapped[str | None] = mapped_column(String(16))
    unit: Mapped[str | None] = mapped_column(String(16))
    scale: Mapped[float] = mapped_column(Float, nullable=False, server_default="1")
    deadband: Mapped[float] = mapped_column(Float, nullable=False, server_default="0")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")


class DeviceProbeResult(TenantMixin, Base):
    """一次能力探测的结果；只保留最近记录，不做时间戳混入。"""

    __tablename__ = "device_probe_results"
    __table_args__ = (Index("ix_device_probe_results_device_checked",
                            "device_id", text("checked_at DESC")),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    device_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    connection_id: Mapped[int | None] = mapped_column(BigInteger)
    capability: Mapped[str] = mapped_column(String(32), nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    condition: Mapped[str] = mapped_column(String(16), nullable=False, server_default="ok")
    error_code: Mapped[str | None] = mapped_column(String(32))
    error_message: Mapped[str | None] = mapped_column(String(512))
    width: Mapped[int | None] = mapped_column(BigInteger)
    height: Mapped[int | None] = mapped_column(BigInteger)
    codec: Mapped[str | None] = mapped_column(String(32))
    fps: Mapped[float | None] = mapped_column(Float)
    bitrate: Mapped[int | None] = mapped_column(BigInteger)
    latency_ms: Mapped[int | None] = mapped_column(BigInteger)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                 server_default=text("now()"))
