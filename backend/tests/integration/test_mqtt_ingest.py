"""MQTT 上行可靠性：手动 ACK、提交后确认、去重失败可重投。

使用假 paho 客户端与内存去重；DB 相关用例复用 conftest 的事务 + savepoint。
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.messaging.mqtt.client import MqttService
from app.messaging.mqtt.dedupe import MemoryDedupe, build_dedupe_key
from app.messaging.mqtt.handlers import CREATED, DUPLICATE, UPDATED, handle_event, handle_heartbeat
from app.models.device import EdgeNode
from app.models.event import VisionEvent
from tests.conftest import TENANT


class _FakeMessage:
    def __init__(self, topic: str, payload: bytes, *, mid: int = 1, qos: int = 1) -> None:
        self.topic = topic
        self.payload = payload
        self.mid = mid
        self.qos = qos


class _FakePaho:
    def __init__(self, events: list[str] | None = None) -> None:
        self.manual_ack: bool | None = None
        self.acked: list[tuple[int, int]] = []
        self.subscribed: list = []
        self.connected_async = None
        self.loop_started = False
        self.events = events if events is not None else []

    def username_pw_set(self, username, password=None):
        return None

    def reconnect_delay_set(self, min_delay=1, max_delay=30):
        return None

    def manual_ack_set(self, on: bool) -> None:
        self.manual_ack = on

    def ack(self, mid: int, qos: int):
        self.acked.append((mid, qos))
        self.events.append("ack")

    def subscribe(self, topics, qos=0):
        self.subscribed.append(topics)

    def connect_async(self, host, port, keepalive=60):
        self.connected_async = (host, port, keepalive)

    def loop_start(self):
        self.loop_started = True

    def loop_stop(self):
        self.loop_started = False

    def disconnect(self):
        return None


def _make_service(session_factory, dedupe=None, **kwargs):
    return MqttService(
        settings=get_settings(),
        session_factory=session_factory,
        dedupe=dedupe or MemoryDedupe(),
        tenant_id=TENANT,
        **kwargs,
    )


async def _seed_node(session, node_key: str = "node-1") -> EdgeNode:
    row = EdgeNode(
        tenant_id=TENANT,
        node_key=node_key,
        name=node_key,
        status="online",
        labels={},
    )
    session.add(row)
    await session.flush()
    return row


# ------------------------------------------------------------------ 手动 ACK


async def test_configure_client_enables_manual_ack():
    service = _make_service(lambda: None)
    fake = _FakePaho()
    service._configure_client(fake)
    assert fake.manual_ack is True


async def test_ack_happens_only_after_handler_completes(session, session_factory):
    await _seed_node(session, "node-ack")
    events: list[str] = []
    fake = _FakePaho(events)
    service = _make_service(session_factory, client_factory=lambda cid: fake)
    original_dispatch = service._dispatch

    async def tracked_dispatch(topic, payload):
        events.append("handler-start")
        result = await original_dispatch(topic, payload)
        events.append("handler-done")
        return result

    service._dispatch = tracked_dispatch
    await service.start()
    try:
        assert fake.manual_ack is True
        message = _FakeMessage(
            "edge/node-ack/heartbeat",
            b'{"msg_id":"hb-ack-1","cpu":1.5,"mem":2.0}',
            mid=42,
            qos=1,
        )
        service._on_message(service._client, None, message)
        await asyncio.wait_for(service._queue.join(), timeout=2)

        assert events == ["handler-start", "handler-done", "ack"]
        assert fake.acked == [(42, 1)]

        # ACK 时业务数据已经提交可见。
        row = await session.scalar(
            select(EdgeNode).where(EdgeNode.tenant_id == TENANT, EdgeNode.node_key == "node-ack")
        )
        assert row is not None
        assert row.metrics["cpu"] == 1.5
    finally:
        await service.stop()


async def test_handler_failure_retries_bounded_then_acks_and_counts_dead_letter(
    session_factory,
):
    fake = _FakePaho()
    service = _make_service(
        session_factory,
        client_factory=lambda cid: fake,
        ingest_max_attempts=2,
        ingest_retry_backoff_s=0.0,
    )
    attempts = 0

    async def always_fail(topic, payload):
        nonlocal attempts
        attempts += 1
        raise RuntimeError("boom")

    service._dispatch = always_fail
    await service.start()
    try:
        service._on_message(
            service._client,
            None,
            _FakeMessage("edge/node-1/event", b'{"msg_id":"bad-1"}', mid=7, qos=1),
        )
        await asyncio.wait_for(service._queue.join(), timeout=2)

        assert attempts == 2
        assert fake.acked == [(7, 1)]
        assert service.dead_lettered == 1
    finally:
        await service.stop()


# ------------------------------------------------------ 去重失败/提交失败重投


def _event_payload(msg_id: str) -> dict:
    return {
        "msg_id": msg_id,
        "sent_at": "2026-01-01T00:00:00+00:00",
        "event_type": "zone",
        "occurred_at": "2026-01-01T00:00:00+00:00",
        "dedup_key": f"dedup-{msg_id}",
    }


async def test_db_commit_failure_releases_dedupe_for_redelivery(session):
    await _seed_node(session, "node-fail")
    dedupe = MemoryDedupe()
    payload = _event_payload("evt-fail-1")

    real_commit = session.commit
    calls = {"n": 0}

    async def flaky_commit():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated db outage")
        return await real_commit()

    session.commit = flaky_commit
    try:
        with pytest.raises(RuntimeError):
            await handle_event(session, TENANT, "node-fail", payload, dedupe)
    finally:
        session.commit = real_commit

    # 第一次提交失败不得永久吞掉同 msg_id 的重投。
    assert (
        await handle_event(session, TENANT, "node-fail", payload, dedupe) == CREATED
    )
    rows = (await session.scalars(select(VisionEvent))).all()
    assert len(rows) == 1
    assert rows[0].dedup_key == "dedup-evt-fail-1"


async def test_stale_fast_dedupe_claim_allows_redelivery_if_db_not_committed(session):
    await _seed_node(session, "node-stale")
    dedupe = MemoryDedupe()
    payload = _event_payload("evt-stale-1")
    # 模拟上一条消息在 Redis 已 claim，但 DB 事务未提交（进程崩溃）。
    key = build_dedupe_key(TENANT, "node-stale", "evt-stale-1")
    assert await dedupe.try_claim(key) is True

    assert (
        await handle_event(session, TENANT, "node-stale", payload, dedupe) == CREATED
    )
    rows = (await session.scalars(select(VisionEvent))).all()
    assert len(rows) == 1


async def test_durable_db_idempotency_blocks_duplicate_after_fast_dedupe_loss(session):
    await _seed_node(session, "node-dur")
    payload = {
        "msg_id": "hb-dur-1",
        "sent_at": "2026-01-01T00:00:00+00:00",
        "cpu": 10.0,
    }
    assert (
        await handle_heartbeat(session, TENANT, "node-dur", payload, MemoryDedupe())
        == UPDATED
    )
    # Redis/内存去重丢失（重启或 TTL 过期）后，持久化幂等表仍能拦截重复。
    assert (
        await handle_heartbeat(session, TENANT, "node-dur", payload, MemoryDedupe())
        == DUPLICATE
    )
