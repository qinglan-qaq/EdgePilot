"""paho-mqtt 2.x 薄封装：LWT、重连、状态与 outbox 补发。

设计约束：
- 构造时即设置 retained ``offline`` 遗嘱，保证异常掉线由 broker 兜底；
- ``on_connect`` 先发布 retained ``online``、订阅自身 cmd，再 flush outbox；
- QoS1 outbox 消息以 paho ``on_publish``（PUBACK）为确认，未确认前保留在 SQLite，
  断线时计失败并在重连后重发，超过次数进入死信；
- 心跳/状态不持久化（``persist_on_failure=False``），注册/事件/task ack 持久化；
- 不打印载荷或凭据，仅记录主题与计数。
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

import paho.mqtt.client as mqtt

from .config import AgentConfig
from .outbox import Outbox, PendingMessage, dumps_payload
from .topics import cmd_filter, status_topic

logger = logging.getLogger(__name__)

ClientFactory = Callable[..., Any]


def reconnect_delay(attempt: int, *, min_delay: float = 1.0, max_delay: float = 30.0) -> float:
    """指数退避：1,2,4,8,16,30,30…（秒）。"""
    attempt = max(0, int(attempt))
    return min(min_delay * (2**attempt), max_delay)


def _default_client_factory(client_id: str) -> Any:
    return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class MqttClient:
    def __init__(
        self,
        config: AgentConfig,
        outbox: Outbox,
        *,
        client_factory: ClientFactory | None = None,
    ) -> None:
        self.config = config
        self.outbox = outbox
        self._connected = False
        self._command_handlers: dict[str, Callable[[dict], None]] = {}
        self._state_lock = threading.Lock()
        self._pending_acks: dict[int, int] = {}
        self._inflight_seqs: set[int] = set()
        # paho 回调可能早于 publish() 返回（假客户端/本地模拟），暂存已确认 mid。
        self._confirmed_mids: dict[int, None] = {}

        factory = client_factory or _default_client_factory
        self._client = factory(client_id=f"edge-agent-{config.node_key}")
        if config.mqtt_username:
            self._client.username_pw_set(config.mqtt_username, config.mqtt_password or None)
        self._client.will_set(
            status_topic(config.node_key), payload="offline", qos=1, retain=True
        )
        self._client.reconnect_delay_set(min_delay=1, max_delay=30)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message
        self._client.on_publish = self._on_publish

    # -- 生命周期 -----------------------------------------------------------
    @property
    def client(self) -> Any:
        return self._client

    @property
    def connected(self) -> bool:
        return self._connected

    def connect(self) -> int:
        rc = self._client.connect(
            self.config.mqtt_host, self.config.mqtt_port, keepalive=30
        )
        loop_start = getattr(self._client, "loop_start", None)
        if loop_start is not None:
            loop_start()
        return int(rc)

    def disconnect(self) -> None:
        try:
            self._client.disconnect()
        finally:
            loop_stop = getattr(self._client, "loop_stop", None)
            if loop_stop is not None:
                loop_stop()
            self._connected = False

    # -- 回调 ---------------------------------------------------------------
    def _on_connect(self, client, userdata, flags, reason_code, properties=None) -> None:
        if _reason_code_failed(reason_code):
            self._connected = False
            logger.warning("mqtt 连接被拒绝 node_key=%s reason=%s", self.config.node_key, reason_code)
            return

        self._connected = True
        logger.info("mqtt 已连接 node_key=%s", self.config.node_key)

        # 新连接不会收到旧连接的 PUBACK；旧 in-flight 计入失败后按 outbox 重发。
        self._fail_inflight("reconnect before PUBACK")

        # retained online 覆盖上一次的 LWT offline。
        self.publish(
            status_topic(self.config.node_key),
            "online",
            qos=1,
            retain=True,
            persist_on_failure=False,
        )
        self._client.subscribe(cmd_filter(self.config.node_key), qos=1)

        # flush 按批发送（默认 100 条/批）；断网较久时待发量可能远超一批，
        # 必须循环到排空，否则一次重连只补 100 条，剩余消息要等下次重连。
        total_sent = 0
        while True:
            with self._state_lock:
                skip = set(self._inflight_seqs)
            result = self.outbox.flush(self._publish_pending, skip=skip)
            total_sent += result.sent
            if result.error:
                logger.warning(
                    "outbox 补发中断 sent=%d remaining=%d error=%s",
                    total_sent,
                    result.remaining,
                    result.error,
                )
                break
            if result.remaining == 0:
                if total_sent:
                    logger.info("outbox 补发完成 sent=%d remaining=0", total_sent)
                break
            if result.sent == 0 and result.submitted == 0:
                # 剩余消息都在等待 PUBACK 或无法发出：避免在回调里死循环。
                logger.warning(
                    "outbox 补发无进展 sent=%d remaining=%d inflight=%d",
                    total_sent,
                    result.remaining,
                    len(skip),
                )
                break

    def _on_disconnect(self, client, userdata, flags=None, reason_code=None, properties=None) -> None:
        self._connected = False
        self._fail_inflight("disconnected before PUBACK")
        logger.warning(
            "mqtt 已断开 node_key=%s reason=%s", self.config.node_key, reason_code
        )

    def _on_publish(self, client, userdata, mid, reason_code=None, properties=None) -> None:
        """QoS1 PUBACK 回调：成功确认后才从 outbox 删除。"""
        failed = _reason_code_failed(reason_code) if reason_code is not None else False
        with self._state_lock:
            seq = self._pending_acks.pop(mid, None)
            if seq is not None:
                self._inflight_seqs.discard(seq)
            else:
                self._remember_confirmed(mid)
        if seq is None:
            return
        if failed:
            logger.warning(
                "mqtt PUBACK 失败 node_key=%s mid=%s reason=%s",
                self.config.node_key,
                mid,
                reason_code,
            )
            self.outbox.fail(seq, f"PUBACK failed reason={reason_code}")
            return
        self.outbox.ack(seq)

    def _remember_confirmed(self, mid: int) -> None:
        self._confirmed_mids[mid] = None
        while len(self._confirmed_mids) > 1024:
            self._confirmed_mids.pop(next(iter(self._confirmed_mids)))

    def _fail_inflight(self, error: str) -> None:
        with self._state_lock:
            seqs = list(self._pending_acks.values())
            self._pending_acks.clear()
            self._inflight_seqs.clear()
        for seq in seqs:
            self.outbox.fail(seq, error)

    def _on_message(self, client, userdata, message) -> None:
        topic = getattr(message, "topic", "")
        prefix = cmd_filter(self.config.node_key).removesuffix("+")
        if not topic.startswith(prefix):
            return
        action = topic[len(prefix) :]
        handler = self._command_handlers.get(action)
        if handler is None:
            logger.debug("忽略未注册的 cmd action=%s", action)
            return
        raw = message.payload
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            logger.warning("cmd 载荷不是合法 JSON action=%s", action)
            return
        if not isinstance(payload, dict):
            payload = {"value": payload}
        handler(payload)

    def on_command(self, action: str, handler: Callable[[dict], None]) -> None:
        """注册下行指令处理器（Task 18 接入 probe/start_task 等）。"""
        self._command_handlers[action] = handler

    # -- 发布 ---------------------------------------------------------------
    def publish(
        self,
        topic: str,
        payload: dict | str,
        *,
        qos: int = 1,
        retain: bool = False,
        persist_on_failure: bool = True,
    ) -> bool:
        """发布消息；离线或失败时按需写入 outbox，返回是否真实发出。"""
        message = _with_envelope(payload) if isinstance(payload, dict) else payload

        if not self._connected:
            if persist_on_failure:
                self.outbox.enqueue(topic, message, qos=qos, retain=retain)
            return False

        try:
            self._publish_now(topic, message, qos, retain)
        except Exception as exc:  # noqa: BLE001 - 发布失败必须可回退到 outbox
            logger.warning("mqtt 发布失败 topic=%s error=%s", topic, exc)
            if persist_on_failure:
                self.outbox.enqueue(topic, message, qos=qos, retain=retain)
            return False
        return True

    def _publish_now(self, topic: str, payload: dict | str, qos: int, retain: bool) -> int | None:
        text = dumps_payload(payload) if isinstance(payload, dict) else payload
        info = self._client.publish(topic, text, qos=qos, retain=retain)
        mid: int | None
        if isinstance(info, tuple):
            rc = info[0]
            mid = info[1] if len(info) > 1 else None
        elif isinstance(info, int):
            rc = info
            mid = None
        else:
            rc = getattr(info, "rc", 0)
            mid = getattr(info, "mid", None)
        if rc != 0:
            raise RuntimeError(f"mqtt publish rc={rc}")
        return mid

    def _publish_pending(self, message: PendingMessage) -> bool | None:
        """补发 outbox 消息；QoS1 等待 on_publish(PUBACK) 才返回确认。"""
        with self._state_lock:
            if message.seq in self._inflight_seqs:
                return False
        mid = self._publish_now(
            message.topic, message.payload, message.qos, message.retain
        )
        if not message.qos or message.qos <= 0:
            return True
        if mid is None:
            raise RuntimeError("mqtt publish 未返回 mid，无法确认 QoS1 投递")
        with self._state_lock:
            if mid in self._confirmed_mids:
                self._confirmed_mids.pop(mid, None)
                confirmed = True
            else:
                self._pending_acks[mid] = message.seq
                self._inflight_seqs.add(message.seq)
                confirmed = False
        if confirmed:
            self.outbox.ack(message.seq)
            return True
        return False


def _with_envelope(payload: dict) -> dict:
    enriched = dict(payload)
    enriched.setdefault("msg_id", uuid.uuid4().hex)
    enriched.setdefault("sent_at", _utc_iso_now())
    return enriched


def _reason_code_failed(reason_code: Any) -> bool:
    failed = getattr(reason_code, "is_failure", None)
    if failed is not None:
        return bool(failed)
    value = getattr(reason_code, "value", reason_code)
    return value not in (0, None)
