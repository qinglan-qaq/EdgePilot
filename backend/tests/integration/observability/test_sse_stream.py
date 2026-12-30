import json
import uuid

import pytest
from sqlalchemy import text

from app.core.tenancy import reset_tenant_id, set_tenant_id
from app.observability.sse import format_event, stream_trace_events


def test_format_event_uses_sequence_as_id():
    chunk = format_event(7, {"event_type": "tool_started", "event_data": {"tool": "q"}})
    assert chunk.startswith("id: 7\n")
    assert chunk.endswith("\n\n")
    payload = json.loads(chunk.split("data: ", 1)[1].strip())
    assert payload["event_type"] == "tool_started"


@pytest.mark.asyncio
async def test_stream_replays_events_after_last_event_id(session, session_factory, fake_pubsub):
    tid = uuid.uuid4()
    token = set_tenant_id(tid)
    try:
        await session.execute(text("""
            INSERT INTO traces (tenant_id, trace_id, name, source, status, start_time)
            VALUES (:t, 'trace-a', 'demo', 'workflow_run', 'running', now())
        """), {"t": tid})
        for seq, etype in ((1, "agent_started"), (2, "tool_started")):
            await session.execute(text("""
                INSERT INTO trace_events (tenant_id, trace_id, span_id, event_type,
                                          event_data, sequence_number, created_at)
                VALUES (:t, 'trace-a', NULL, :e, '{}'::jsonb, :s, now())
            """), {"t": tid, "e": etype, "s": seq})
        await session.commit()

        gen = stream_trace_events(session_factory, fake_pubsub, "trace-a", last_event_id=1)
        first = await gen.__anext__()
        await gen.aclose()
    finally:
        reset_tenant_id(token)

    assert "id: 2" in first      # 只补发 Last-Event-ID 之后的事件
    assert "tool_started" in first
    assert "agent_started" not in first


class ScriptedPubSub:
    def __init__(self, messages):
        self.messages = messages
        self.channels = []
        self.closed = False

    async def subscribe(self, channel):
        self.channels.append(channel)

    async def listen(self):
        for message in self.messages:
            yield message

    async def unsubscribe(self, channel):
        pass

    async def aclose(self):
        self.closed = True


async def _seed_events(session, tenant_id, trace_id, sequences):
    for seq in sequences:
        await session.execute(text("""
            INSERT INTO trace_events (tenant_id, trace_id, span_id, event_type,
                                      event_data, sequence_number, created_at)
            VALUES (:t, :tid, NULL, :e, '{}'::jsonb, :s, now())
        """), {"t": tenant_id, "tid": trace_id, "e": f"event-{seq}", "s": seq})
    await session.commit()


@pytest.mark.asyncio
async def test_stream_subscribes_before_pg_replay(
    session, session_factory, fake_pubsub, monkeypatch
):
    import app.observability.sse as sse_mod

    tid = uuid.uuid4()
    token = set_tenant_id(tid)
    trace_id = uuid.uuid4().hex
    try:
        await _seed_events(session, tid, trace_id, [1])
        seen = {}
        original = sse_mod._fetch_events

        async def wrapped(*args, **kwargs):
            seen["channels"] = list(fake_pubsub.channels)
            return await original(*args, **kwargs)

        monkeypatch.setattr(sse_mod, "_fetch_events", wrapped)
        gen = stream_trace_events(session_factory, fake_pubsub, trace_id)
        first = await gen.__anext__()
        await gen.aclose()
    finally:
        reset_tenant_id(token)

    assert "id: 1" in first
    assert seen["channels"] == [f"obs:{trace_id}"]


@pytest.mark.asyncio
async def test_stream_dedupes_redis_duplicates_and_keeps_gap_events(
    session, session_factory
):
    from app.observability.sse import DONE_EVENT, stream_trace_events

    tid = uuid.uuid4()
    token = set_tenant_id(tid)
    trace_id = uuid.uuid4().hex
    try:
        await _seed_events(session, tid, trace_id, [1, 2])
        pubsub = ScriptedPubSub([
            {"type": "message", "data": json.dumps(
                {"sequence_number": 2, "event_type": "duplicate"}
            )},
            {"type": "message", "data": json.dumps(
                {"sequence_number": 3, "event_type": "gap_event"}
            )},
            {"type": "message", "data": json.dumps({"kind": "trace.close"})},
        ])
        chunks = [
            chunk
            async for chunk in stream_trace_events(
                session_factory, pubsub, trace_id
            )
        ]
    finally:
        reset_tenant_id(token)

    event_chunks = [chunk for chunk in chunks if chunk.startswith("id: ")]
    ids = [int(chunk.split("id: ", 1)[1].split("\n", 1)[0]) for chunk in event_chunks]
    assert ids == [1, 2, 3]
    assert not any("duplicate" in chunk for chunk in chunks)
    assert any("gap_event" in chunk for chunk in chunks)
    assert chunks[-1] == DONE_EVENT
