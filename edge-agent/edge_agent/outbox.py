"""SQLite 持久化待发队列（断网补传核心）。

表名固定为 ``pending_messages``；``seq`` 自增，``flush`` 严格按 seq 升序补发。
投递语义为至少一次：只有确认发布成功（QoS1 收到 PUBACK，或调用方显式确认）后
才 ack（删除）；未确认的消息保留在表中，重连后重发。失败累计 attempts，超过
``max_attempts`` 后移入 ``dead_letters``，避免无限重试。服务端需按
``(node_key, msg_id)`` 去重。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

logger = logging.getLogger(__name__)

_DDL = """
CREATE TABLE IF NOT EXISTS pending_messages (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    topic      TEXT NOT NULL,
    payload    TEXT NOT NULL,
    qos        INTEGER NOT NULL,
    retain     INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    attempts   INTEGER NOT NULL DEFAULT 0,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS dead_letters (
    seq        INTEGER PRIMARY KEY,
    topic      TEXT NOT NULL,
    payload    TEXT NOT NULL,
    qos        INTEGER NOT NULL,
    retain     INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    attempts   INTEGER NOT NULL,
    last_error TEXT,
    dead_at    TEXT NOT NULL
)
"""

DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_MAX_SIZE = 10_000


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_utc_iso(value: datetime) -> str:
    """统一 UTC ISO-8601；naive datetime 按 UTC 解释。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def dumps_payload(payload: dict) -> str:
    """紧凑、稳定、不转义中文的 JSON 序列化（发布与入库共用）。"""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True)
class PendingMessage:
    seq: int
    topic: str
    payload: dict
    qos: int
    retain: bool
    created_at: str
    attempts: int


@dataclass(frozen=True)
class DeadLetter:
    seq: int
    topic: str
    payload: dict
    qos: int
    retain: bool
    created_at: str
    attempts: int
    last_error: str | None
    dead_at: str


@dataclass(frozen=True)
class FlushResult:
    sent: int
    remaining: int
    error: str | None = None
    # 已提交给客户端但仍在等待确认（如 PUBACK）的消息数。
    submitted: int = 0


class Outbox:
    """线程安全的单进程 SQLite 队列（一个事件循环 + paho 回调线程足够）。"""

    def __init__(
        self,
        path: str | Path,
        *,
        now: Callable[[], datetime] | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        max_size: int = DEFAULT_MAX_SIZE,
    ) -> None:
        if max_attempts <= 0:
            raise ValueError("max_attempts 必须为正数")
        if max_size <= 0:
            raise ValueError("max_size 必须为正数")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._now = now or utcnow
        self.max_attempts = int(max_attempts)
        self.max_size = int(max_size)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(_DDL)
            self._conn.commit()

    # -- 入队 ---------------------------------------------------------------
    def _prepare(self, payload: dict | str) -> tuple[str, dict]:
        """返回 (入库文本, 待发 dict)；dict 载荷补全 msg_id/sent_at。"""
        if isinstance(payload, dict):
            enriched = dict(payload)
            enriched.setdefault("msg_id", uuid.uuid4().hex)
            enriched.setdefault("sent_at", to_utc_iso(self._now()))
            return dumps_payload(enriched), enriched
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8")
        if isinstance(payload, str):
            try:
                parsed = json.loads(payload)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                return payload, parsed
            wrapped = {"raw": payload}
            return dumps_payload(wrapped), wrapped
        raise TypeError(f"payload 必须是 dict 或 str，收到 {type(payload)!r}")

    def enqueue(
        self,
        topic: str,
        payload: dict | str,
        *,
        qos: int = 1,
        retain: bool = False,
    ) -> int:
        text, _ = self._prepare(payload)
        created_at = to_utc_iso(self._now())
        with self._lock:
            # 有界队列：容量满时淘汰最旧的待发消息，避免磁盘无限增长。
            count = self._conn.execute(
                "SELECT COUNT(*) AS n FROM pending_messages"
            ).fetchone()["n"]
            evicted = 0
            while int(count) >= self.max_size:
                cur = self._conn.execute(
                    "DELETE FROM pending_messages WHERE seq = "
                    "(SELECT seq FROM pending_messages ORDER BY seq ASC LIMIT 1)"
                )
                if cur.rowcount <= 0:
                    break
                evicted += 1
                count -= 1
            cur = self._conn.execute(
                "INSERT INTO pending_messages (topic, payload, qos, retain, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (topic, text, int(qos), int(bool(retain)), created_at),
            )
            self._conn.commit()
            seq = int(cur.lastrowid)
        if evicted:
            logger.warning(
                "outbox 已达容量上限 max_size=%d，淘汰最旧消息 %d 条",
                self.max_size,
                evicted,
            )
        return seq

    # -- 查询 / 状态 --------------------------------------------------------
    def pending(
        self, limit: int = 100, *, skip: Iterable[int] | None = None
    ) -> list[PendingMessage]:
        if limit <= 0:
            return []
        skip_set = set(skip) if skip else set()
        with self._lock:
            if not skip_set:
                rows = self._conn.execute(
                    "SELECT seq, topic, payload, qos, retain, created_at, attempts "
                    "FROM pending_messages ORDER BY seq ASC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            else:
                rows = []
                cursor = self._conn.execute(
                    "SELECT seq, topic, payload, qos, retain, created_at, attempts "
                    "FROM pending_messages ORDER BY seq ASC"
                )
                for row in cursor:
                    if row["seq"] in skip_set:
                        continue
                    rows.append(row)
                    if len(rows) >= int(limit):
                        break
        return [
            PendingMessage(
                seq=row["seq"],
                topic=row["topic"],
                payload=json.loads(row["payload"]),
                qos=row["qos"],
                retain=bool(row["retain"]),
                created_at=row["created_at"],
                attempts=row["attempts"],
            )
            for row in rows
        ]

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM pending_messages").fetchone()
        return int(row["n"])

    def dead_letters(self, limit: int = 100) -> list[DeadLetter]:
        if limit <= 0:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, topic, payload, qos, retain, created_at, attempts, "
                "last_error, dead_at FROM dead_letters ORDER BY dead_at ASC, seq ASC "
                "LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [
            DeadLetter(
                seq=row["seq"],
                topic=row["topic"],
                payload=json.loads(row["payload"]),
                qos=row["qos"],
                retain=bool(row["retain"]),
                created_at=row["created_at"],
                attempts=row["attempts"],
                last_error=row["last_error"],
                dead_at=row["dead_at"],
            )
            for row in rows
        ]

    def ack(self, seq: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM pending_messages WHERE seq = ?", (int(seq),))
            self._conn.commit()

    def fail(self, seq: int, error: str) -> bool:
        """记一次失败；达到 max_attempts 时移入死信。返回是否已死信。"""
        seq = int(seq)
        dead = False
        with self._lock:
            row = self._conn.execute(
                "SELECT topic, payload, qos, retain, created_at, attempts "
                "FROM pending_messages WHERE seq = ?",
                (seq,),
            ).fetchone()
            if row is None:
                return False
            attempts = int(row["attempts"]) + 1
            if attempts >= self.max_attempts:
                self._conn.execute(
                    "INSERT OR REPLACE INTO dead_letters (seq, topic, payload, qos, "
                    "retain, created_at, attempts, last_error, dead_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        seq,
                        row["topic"],
                        row["payload"],
                        row["qos"],
                        row["retain"],
                        row["created_at"],
                        attempts,
                        error,
                        to_utc_iso(self._now()),
                    ),
                )
                self._conn.execute(
                    "DELETE FROM pending_messages WHERE seq = ?", (seq,)
                )
                dead = True
            else:
                self._conn.execute(
                    "UPDATE pending_messages "
                    "SET attempts = ?, last_error = ? WHERE seq = ?",
                    (attempts, error, seq),
                )
            self._conn.commit()
        if dead:
            logger.error("outbox 消息达到最大重试次数，移入死信 seq=%d attempts=%d", seq, attempts)
        return dead

    # -- 补发 ---------------------------------------------------------------
    def flush(
        self,
        publish: Callable[[PendingMessage], bool | None],
        *,
        limit: int = 100,
        skip: Iterable[int] | None = None,
    ) -> FlushResult:
        """按 seq 升序补发。

        ``publish`` 返回 ``None``/``True`` 表示已确认，立即 ack；
        返回 ``False`` 表示已提交但仍在等待异步确认（如 PUBACK），保留消息。
        异常记录 attempts 并停止本轮。
        """
        sent = 0
        submitted = 0
        for message in self.pending(limit, skip=skip):
            try:
                outcome = publish(message)
            except Exception as exc:  # noqa: BLE001 - 任何发布异常都要保留消息
                error = str(exc) or exc.__class__.__name__
                self.fail(message.seq, error)
                return FlushResult(
                    sent=sent,
                    remaining=self.count(),
                    error=error,
                    submitted=submitted,
                )
            if outcome is False:
                submitted += 1
                continue
            self.ack(message.seq)
            sent += 1
        return FlushResult(
            sent=sent, remaining=self.count(), error=None, submitted=submitted
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()
