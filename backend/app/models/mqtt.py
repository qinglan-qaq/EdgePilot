from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Identity, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantMixin


class MqttProcessedMessage(TenantMixin, Base):
    """MQTT 上行持久化幂等记录：与业务写入同事务提交。"""

    __tablename__ = "mqtt_processed_messages"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "node_key", "msg_id",
            name="uq_mqtt_processed_tenant_node_msg",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    node_key: Mapped[str] = mapped_column(String(64), nullable=False)
    msg_id: Mapped[str] = mapped_column(String(128), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
