import pytest
from sqlalchemy import text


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
