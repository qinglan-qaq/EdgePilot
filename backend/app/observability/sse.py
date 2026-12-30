"""SSE 事件格式化与 trace 事件流。

事件 id 使用 ``sequence_number``，支持 ``Last-Event-ID`` 从 PG 补发；
Redis 实时通道 ``obs:{trace_id}`` 仅做转发，断线时以心跳保活。
"""

import asyncio
import json
from collections.abc import AsyncIterator

from sqlalchemy import select

from app.core.tenancy import get_tenant_id
from app.observability.models import TraceEvent

DONE_EVENT = "event: done\ndata: {}\n\n"
PING_EVENT = ": ping\n\n"
HEARTBEAT_SECONDS = 15

_EVENT_FIELDS = ("trace_id", "span_id", "event_type", "event_data", "sequence_number")


def format_event(sequence_number: int, payload: dict) -> str:
    """单条 SSE 事件；payload 序列化为单行合法 JSON。"""
    return f"id: {sequence_number}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _coerce_last_event_id(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _event_payload(row: TraceEvent) -> dict:
    return {field: getattr(row, field) for field in _EVENT_FIELDS}


async def _fetch_events(session_factory, tenant_id, trace_id: str, after: int):
    async with session_factory() as session:
        return (
            await session.scalars(
                select(TraceEvent)
                .where(
                    TraceEvent.tenant_id == tenant_id,
                    TraceEvent.trace_id == trace_id,
                    TraceEvent.sequence_number > after,
                )
                .order_by(TraceEvent.sequence_number.asc())
            )
        ).all()


async def stream_trace_events(
    session_factory,
    pubsub,
    trace_id: str,
    last_event_id: str | int | None = None,
) -> AsyncIterator[str]:
    """先订阅 Redis 再补发 PG 历史事件，实时消息按序号去重后转发。

    关键节点：
        1. 先订阅 Redis 频道，再读取 PG 快照，避免补发与订阅之间漏事件；
        2. PG 补发按 Last-Event-ID 过滤，实时消息跳过已发送的 sequence_number；
        3. 每次补发只用短生命周期 session，读完后立即释放，不占用整个流；
        4. 15 秒无消息产出心跳；收到 ``trace.close`` 后发 done 并结束。

    Args:
        session_factory: 异步 session 工厂，用于读取历史事件。
        pubsub: Redis pubsub 连接，用于订阅实时频道。
        trace_id: 要订阅的 Trace ID。
        last_event_id: 客户端已收到的最大序号；为空表示从头补发。

    Yields:
        已格式化好的 SSE 文本行（data / ping / done）。
    """
    tenant_id = get_tenant_id()
    channel = f"obs:{trace_id}"
    last_sequence = _coerce_last_event_id(last_event_id)
    try:
        await pubsub.subscribe(channel)
        listener = pubsub.listen()
        try:
            for row in await _fetch_events(
                session_factory, tenant_id, trace_id, last_sequence
            ):
                if row.sequence_number <= last_sequence:
                    continue
                last_sequence = row.sequence_number
                yield format_event(row.sequence_number, _event_payload(row))

            while True:
                try:
                    message = await asyncio.wait_for(
                        listener.__anext__(), timeout=HEARTBEAT_SECONDS
                    )
                except StopAsyncIteration:
                    return
                except asyncio.TimeoutError:
                    yield PING_EVENT
                    continue

                if message.get("type") != "message":
                    continue
                try:
                    payload = json.loads(message.get("data") or "{}")
                except (TypeError, ValueError):
                    continue
                if not isinstance(payload, dict):
                    continue
                if payload.get("kind") == "trace.close":
                    yield DONE_EVENT
                    return
                sequence = _coerce_last_event_id(payload.get("sequence_number"))
                if sequence and sequence <= last_sequence:
                    continue
                if sequence:
                    last_sequence = sequence
                yield format_event(sequence, payload)
        finally:
            try:
                await listener.aclose()
            except Exception:
                pass
    finally:
        try:
            await pubsub.unsubscribe(channel)
        except Exception:
            pass
