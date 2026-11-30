import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.models.device import Device


@pytest.mark.asyncio
async def test_new_tables_and_columns_exist(session):
    tables = await session.execute(text(
        "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"))
    names = {r[0] for r in tables}
    assert {"device_connections", "device_points", "device_probe_results"} <= names

    cols = await session.execute(text(
        "SELECT column_name, is_nullable FROM information_schema.columns "
        "WHERE table_schema='public' AND table_name='devices'"))
    mapping = dict(cols.all())
    assert {"category", "fail_streak", "external_key"} <= set(mapping)
    assert mapping["category"] == "NO"


@pytest.mark.asyncio
async def test_connection_unique_per_protocol(session):
    rows = await session.execute(text(
        "SELECT indexdef FROM pg_indexes WHERE tablename='device_connections'"))
    defs = " ".join(r[0] for r in rows)
    assert "UNIQUE" in defs and "device_id" in defs and "protocol" in defs


def test_external_key_index_in_model_metadata():
    """模型 metadata 必须带上迁移 0007 的部分唯一索引，否则 autogenerate 会删它。"""
    indexes = {idx.name: idx for idx in Device.__table__.indexes}
    idx = indexes["uq_devices_tenant_external_key"]
    assert idx.unique is True
    assert idx.dialect_options["postgresql"]["where"] is not None


@pytest.mark.asyncio
async def test_external_key_unique_per_tenant(session):
    """同一租户内非空 external_key 重复必须被数据库拒绝。"""
    tenant_id = uuid.uuid4()
    session.add_all([
        Device(tenant_id=tenant_id, node_id=1, name="cam-a", external_key="EXT-DUP"),
        Device(tenant_id=tenant_id, node_id=1, name="cam-b", external_key="EXT-DUP"),
    ])
    with pytest.raises(IntegrityError):
        await session.flush()
    await session.rollback()
