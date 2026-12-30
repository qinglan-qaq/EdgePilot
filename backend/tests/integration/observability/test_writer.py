import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from app.core.tenancy import reset_tenant_id, set_tenant_id
from app.observability.collector import EventCollector
from app.observability.records import LLMCallRecord, ToolCallRecord
from app.observability.tracer import Tracer
from app.observability.writer import BatchWriter

TENANT = uuid.UUID("00000000-0000-0000-0000-000000000001")


@contextmanager
def tenant(tid=TENANT):
    token = set_tenant_id(tid)
    try:
        yield tid
    finally:
        reset_tenant_id(token)


def make_tracer(writer):
    return Tracer(enabled=True, sample_rate=1.0,
                  collector=EventCollector(maxsize=100, batch_size=100,
                                           flush_ms=100, writer=writer))


@pytest.mark.asyncio
async def test_closed_span_persists_llm_call_and_cost_unavailable(session, session_factory):
    writer = BatchWriter(session_factory)
    t = make_tracer(writer)

    with tenant():
        async with t.start_trace("demo") as trace:
            trace.set_output({"ok": True})
            async with t.start_span("llm.x", "llm") as span:
                span.record_llm_call(LLMCallRecord(provider="mock", model_name="m1",
                                                   total_tokens=10, cost=None))
        trace_id = trace.trace_id
        # 必须在两个 CM 之外取记录，否则拿不到 trace.close，汇总列会是空的
        await writer.write(t.collector.pending())

    row = (await session.execute(
        text("SELECT total_tokens, total_cost, cost_unavailable_count "
             "FROM traces WHERE trace_id=:t"), {"t": trace_id})).one()
    assert row.total_tokens == 10
    assert row.total_cost is None
    assert row.cost_unavailable_count == 1

    output_ok = await session.scalar(text(
        "SELECT jsonb_extract_path_text(output, 'ok') FROM traces WHERE trace_id=:t"),
        {"t": trace_id})
    assert output_ok == "true"

    span_status = await session.scalar(
        text("SELECT status FROM spans WHERE trace_id=:t AND span_type='llm'"), {"t": trace_id})
    assert span_status == "succeeded"


@pytest.mark.asyncio
async def test_tool_call_rows_are_one_to_many_per_span(session, session_factory):
    writer = BatchWriter(session_factory)
    t = make_tracer(writer)

    with tenant():
        async with t.start_trace("demo"):
            async with t.start_span("tool.q", "tool", tool_id="q") as span:
                span.record_tool_call(ToolCallRecord("q", "query", execution_status="failed"))
                span.record_tool_call(ToolCallRecord("q", "query", execution_status="succeeded",
                                                     retry_count=1))
        await writer.write(t.collector.pending())

    count = await session.scalar(text("SELECT count(*) FROM tool_calls WHERE tool_id='q'"))
    assert count == 2


@pytest.mark.asyncio
async def test_trace_persists_capture_mode(session, session_factory):
    from app.observability.tracer import Tracer

    writer = BatchWriter(session_factory)
    collector = EventCollector(maxsize=100, batch_size=100, flush_ms=100, writer=writer)
    tracer = Tracer(enabled=True, sample_rate=1.0, collector=collector,
                    capture_mode="FULL")

    with tenant():
        async with tracer.start_trace("demo", input={"api_key": "sk-raw-value"}):
            pass
        records = collector.pending()
        await writer.write(records)

    assert {record["capture_mode"] for record in records} == {"FULL"}
    row = (await session.execute(
        text("SELECT capture_mode, input FROM traces WHERE trace_id=:t"),
        {"t": tracer_trace_id(records)})).one()
    assert row.capture_mode == "FULL"
    assert row.input == {"api_key": "sk-raw-value"}


def tracer_trace_id(records):
    return next(r["trace_id"] for r in records if r["kind"] == "trace.start")


@pytest.mark.asyncio
async def test_trace_close_before_start_does_not_stay_running(
    session, session_factory
):
    writer = BatchWriter(session_factory)
    trace_id = uuid.uuid4().hex
    root_id = uuid.uuid4().hex[:16]
    started = datetime.now(timezone.utc)
    close_record = {
        "kind": "trace.close",
        "tenant_id": TENANT,
        "trace_id": trace_id,
        "root_span_id": root_id,
        "name": "out-of-order",
        "source": "test",
        "status": "succeeded",
        "output": {"ok": True},
        "start_time": started,
        "duration_ms": 42.0,
        "capture_mode": "REDACTED",
    }
    start_record = {
        "kind": "trace.start",
        "tenant_id": TENANT,
        "trace_id": trace_id,
        "root_span_id": root_id,
        "name": "out-of-order",
        "source": "test",
        "status": "running",
        "input": {"q": "hi"},
        "start_time": started,
        "capture_mode": "REDACTED",
    }

    await writer.write([close_record])
    await writer.write([start_record])

    row = (await session.execute(
        text(
            "SELECT status, end_time, duration_ms, output, input, capture_mode"
            " FROM traces WHERE trace_id=:t"
        ),
        {"t": trace_id},
    )).one()
    assert row.status == "succeeded"
    assert row.end_time is not None
    assert row.duration_ms == 42.0
    assert row.output == {"ok": True}
    assert row.input == {"q": "hi"}
    assert row.capture_mode == "REDACTED"
