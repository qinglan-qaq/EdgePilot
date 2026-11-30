"""Tracer 显式时间戳（TDD red 阶段）。

视觉链路在轮询线程里补记 Trace：发生时间早于写入时间，因此
``start_trace`` / ``start_span`` 需要接受显式 ``start_time``，
``finish`` / ``close`` 需要接受显式 ``end_time``。

约束：不传参时行为必须与此前完全一致（纯增量扩展）。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

from app.core.tenancy import reset_tenant_id, set_tenant_id
from app.observability.collector import EventCollector
from app.observability.tracer import Tracer

TENANT = uuid.UUID("00000000-0000-0000-0000-000000000001")
T0 = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)


class FakeWriter:
    def __init__(self):
        self.batches = []

    async def write(self, records):
        self.batches.append(list(records))


def _make_tracer() -> tuple[Tracer, EventCollector]:
    collector = EventCollector(maxsize=64, batch_size=1000, flush_ms=10_000, writer=FakeWriter())
    return Tracer(enabled=True, sample_rate=1.0, collector=collector), collector


def _run(coro):
    token = set_tenant_id(TENANT)
    try:
        return asyncio.run(coro)
    finally:
        reset_tenant_id(token)


def _by_kind(records: list[dict], kind: str, **match) -> list[dict]:
    return [
        record
        for record in records
        if record["kind"] == kind
        and all(record.get(key) == value for key, value in match.items())
    ]


def test_explicit_start_time_reaches_trace_and_span_records():
    tracer, collector = _make_tracer()

    async def scenario():
        async with tracer.start_trace(
            "vision.task.t1", source="vision_task", start_time=T0
        ):
            span = tracer.start_span(
                "vision.inference", "vision", start_time=T0 + timedelta(seconds=1)
            )
            span.finish(end_time=T0 + timedelta(seconds=3))

    _run(scenario())
    records = collector.pending()

    trace_start = _by_kind(records, "trace.start")[0]
    assert trace_start["start_time"] == T0
    assert trace_start["source"] == "vision_task"

    root_open = _by_kind(records, "span.open", name="vision.task.t1")[0]
    assert root_open["start_time"] == T0

    # 子 span 只在 close 时写出（writer 用 upsert 补齐 open），
    # 因此显式 start_time 与 end_time 都体现在 close 记录上。
    child_close = _by_kind(records, "span.close", name="vision.inference")[0]
    assert child_close["start_time"] == T0 + timedelta(seconds=1)
    assert child_close["duration_ms"] == 2000


def test_explicit_end_time_sets_trace_duration():
    tracer, collector = _make_tracer()

    async def scenario():
        trace = tracer.start_trace("vision.task.t2", start_time=T0)
        trace.close(end_time=T0 + timedelta(seconds=5))

    _run(scenario())
    close = _by_kind(collector.pending(), "trace.close")[0]

    assert close["duration_ms"] == 5000


def test_default_timestamps_still_match_previous_behavior():
    tracer, collector = _make_tracer()

    async def scenario():
        async with tracer.start_trace("default.trace"):
            async with tracer.start_span("work", "agent"):
                pass

    _run(scenario())
    records = collector.pending()
    trace_start = _by_kind(records, "trace.start")[0]
    closed = _by_kind(records, "span.close", name="work")[0]

    # 未显式传参时仍用当前时间起始，duration 由墙钟推导且非负。
    assert closed["start_time"] >= trace_start["start_time"]
    assert closed["duration_ms"] >= 0
