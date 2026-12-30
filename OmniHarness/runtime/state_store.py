"""Event-sourced state storage (spec §8.1).

``StateStore`` is the runtime's only persistence seam.  Events are append-only
and carry a per-run, strictly increasing ``seq``; snapshots and idempotency
keys are derived side tables.  ``SQLiteStateStore`` is the default
implementation and uses WAL so readers do not block the runtime's writes.

All SQLite access is serialized with a process-local lock because the runtime
may call the store from worker threads (``asyncio.to_thread``).  The single
connection is opened with ``check_same_thread=False`` for that reason.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from .models import RunState

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    config_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    trace_id TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS run_events (
    event_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(run_id, seq)
);

CREATE TABLE IF NOT EXISTS run_snapshots (
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    state_json TEXT NOT NULL,
    workspace_commit TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, seq)
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    owner_token TEXT,
    lease_expires_at TEXT
);
"""


class StateStore(Protocol):
    """Persistence seam consumed by the runtime and tool wrapper."""

    def append_event(self, run_id: str, event_type: str, payload: dict) -> int: ...

    def load_events(self, run_id: str, after_seq: int = 0) -> list[dict]: ...

    def save_snapshot(
        self, run_id: str, seq: int, state: dict, workspace_commit: str | None
    ) -> None: ...

    def load_latest_snapshot(self, run_id: str) -> dict | None: ...

    def get_idempotent(self, key: str) -> dict | None: ...

    def claim_idempotent(
        self,
        key: str,
        run_id: str,
        step_id: str,
        result: dict | None = None,
        *,
        expected_status: str | None = None,
        owner_token: str | None = None,
        lease_seconds: float | None = None,
    ) -> bool: ...

    def put_idempotent(
        self, key: str, run_id: str, step_id: str, status: str, result: dict | None
    ) -> None: ...

    def get_idempotent_lease(self, key: str) -> dict | None: ...

    def settle_idempotent(
        self,
        key: str,
        run_id: str,
        step_id: str,
        status: str,
        result: dict | None,
        *,
        owner_token: str | None,
    ) -> bool: ...

    def delete_idempotent_for_step(self, run_id: str, step_id: str) -> None: ...

    def list_runs(
        self, status: str | None = None, limit: int | None = None
    ) -> list[dict]: ...

    def get_run(self, run_id: str) -> dict | None: ...


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _status_text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, RunState):
        return value.value
    text = str(value)
    return text or None


class SQLiteStateStore:
    """WAL-backed, thread-safe ``StateStore`` implementation."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = Path(path).expanduser()
        self._lock = threading.RLock()
        self._closed = False
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.path),
            check_same_thread=False,
            timeout=10.0,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=10000")
            self._conn.executescript(_SCHEMA)
            self._ensure_runs_columns()
            self._ensure_idempotency_columns()

    def _ensure_runs_columns(self) -> None:
        """Add ``trace_id`` to a ``runs`` table created by an older version."""
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(runs)").fetchall()
        }
        if "trace_id" not in columns:
            self._conn.execute(
                "ALTER TABLE runs ADD COLUMN trace_id TEXT NOT NULL DEFAULT ''"
            )

    def _ensure_idempotency_columns(self) -> None:
        """Add lease ownership columns to a legacy ``idempotency_keys`` table."""
        columns = {
            row["name"]
            for row in self._conn.execute(
                "PRAGMA table_info(idempotency_keys)"
            ).fetchall()
        }
        if "owner_token" not in columns:
            self._conn.execute(
                "ALTER TABLE idempotency_keys ADD COLUMN owner_token TEXT"
            )
        if "lease_expires_at" not in columns:
            self._conn.execute(
                "ALTER TABLE idempotency_keys ADD COLUMN lease_expires_at TEXT"
            )

    # -- lifecycle ---------------------------------------------------------

    @property
    def conn(self) -> sqlite3.Connection:
        """The underlying connection, exposed for diagnostics only."""
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.close()

    def __enter__(self) -> "SQLiteStateStore":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- events ------------------------------------------------------------

    def append_event(self, run_id: str, event_type: str, payload: dict) -> int:
        """Append one immutable event and return its per-run sequence number."""
        payload_json = _dump(payload)
        now = _utc_now()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM run_events WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            seq = int(row[0])
            self._conn.execute(
                """
                INSERT INTO run_events (
                    event_id, run_id, seq, type, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (str(uuid.uuid4()), run_id, seq, event_type, payload_json, now),
            )
            self._record_run_state(run_id, event_type, payload, now)
        return seq

    def _record_run_state(
        self, run_id: str, event_type: str, payload: dict, now: str
    ) -> None:
        """Keep the ``runs`` projection in sync with the event stream."""
        status = self._status_after(event_type, payload)
        if event_type == "RUN_CREATED":
            config = payload.get("config") or {}
            self._conn.execute(
                """
                INSERT INTO runs (
                    run_id, status, config_json, created_at, updated_at,
                    trace_id
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    status = excluded.status,
                    config_json = excluded.config_json,
                    updated_at = excluded.updated_at
                """,
                (
                    run_id,
                    status or RunState.INIT.value,
                    _dump(config),
                    now,
                    now,
                    payload.get("trace_id") or "",
                ),
            )
            return

        if status is None:
            # Events without a status transition must never reset the
            # projection; they only guarantee that a run row exists.
            self._conn.execute(
                """
                INSERT OR IGNORE INTO runs (
                    run_id, status, config_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, RunState.INIT.value, "{}", now, now),
            )
            return

        self._conn.execute(
            """
            INSERT INTO runs (run_id, status, config_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            (run_id, status, "{}", now, now),
        )

    @staticmethod
    def _status_after(event_type: str, payload: dict) -> str | None:
        if event_type == "RUN_CREATED":
            return _status_text(payload.get("status")) or RunState.INIT.value
        if event_type == "STATE_CHANGED":
            return _status_text(payload.get("to"))
        if event_type == "PAUSE":
            return RunState.INTERRUPTED.value
        if event_type == "BUDGET_EXCEEDED":
            return RunState.WAITING_APPROVAL.value
        if event_type == "INTERRUPT_APPLIED" and payload.get("waiting_approval"):
            # A low-confidence voice barge-in parks for human approval; the
            # event itself is the authoritative status reason.
            return RunState.WAITING_APPROVAL.value
        if event_type == "CANCEL":
            return RunState.FAILED.value
        if event_type == "RUN_FINISHED":
            return _status_text(payload.get("status"))
        return None

    def load_events(self, run_id: str, after_seq: int = 0) -> list[dict]:
        """Return ``seq``/``type``/``payload`` for a run, ordered by seq.

        An unknown run yields an empty list; the runtime decides whether that
        is a fresh run or corruption.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT seq, type, payload_json
                FROM run_events
                WHERE run_id = ? AND seq > ?
                ORDER BY seq
                """,
                (run_id, int(after_seq)),
            ).fetchall()
        return [
            {
                "seq": int(row["seq"]),
                "type": row["type"],
                "payload": json.loads(row["payload_json"]),
            }
            for row in rows
        ]

    # -- snapshots ---------------------------------------------------------

    def save_snapshot(
        self, run_id: str, seq: int, state: dict, workspace_commit: str | None
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO run_snapshots (
                    run_id, seq, state_json, workspace_commit, created_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(run_id, seq) DO UPDATE SET
                    state_json = excluded.state_json,
                    workspace_commit = excluded.workspace_commit,
                    created_at = excluded.created_at
                """,
                (run_id, int(seq), _dump(state), workspace_commit, _utc_now()),
            )

    def load_latest_snapshot(self, run_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT seq, state_json, workspace_commit
                FROM run_snapshots
                WHERE run_id = ?
                ORDER BY seq DESC
                LIMIT 1
                """,
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        state = json.loads(row["state_json"])
        # Expose replay coordinates instead of keeping them only in side
        # columns, so callers can restore the snapshot and replay after it.
        state["snapshot_seq"] = int(row["seq"])
        state["workspace_commit"] = row["workspace_commit"]
        return state

    # -- idempotency -------------------------------------------------------

    def get_idempotent(self, key: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT status, result_json FROM idempotency_keys WHERE key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        result = json.loads(row["result_json"]) if row["result_json"] is not None else None
        return {"status": row["status"], "result": result}

    def get_idempotent_lease(self, key: str) -> dict | None:
        """Return the idempotency row including lease ownership metadata."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT status, result_json, owner_token, lease_expires_at
                FROM idempotency_keys WHERE key = ?
                """,
                (key,),
            ).fetchone()
        if row is None:
            return None
        return {
            "status": row["status"],
            "result": (
                json.loads(row["result_json"])
                if row["result_json"] is not None
                else None
            ),
            "owner_token": row["owner_token"],
            "lease_expires_at": row["lease_expires_at"],
        }

    def claim_idempotent(
        self,
        key: str,
        run_id: str,
        step_id: str,
        result: dict | None = None,
        *,
        expected_status: str | None = None,
        owner_token: str | None = None,
        lease_seconds: float | None = None,
    ) -> bool:
        """Atomically claim ``key`` for a new ``running`` attempt.

        The first call inserts a ``running`` row and returns ``True``; an
        existing row is left untouched and ``False`` is returned.  When
        ``expected_status`` is given (a forced retry of a ``failed`` row or a
        takeover of an expired ``running`` lease) the transition is an atomic
        conditional update instead.
        """
        now = _utc_now()
        if lease_seconds is not None:
            expires = (
                datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)
            ).isoformat().replace("+00:00", "Z")
        else:
            expires = None
        result_json = None if result is None else _dump(result)
        with self._lock, self._conn:
            if expected_status is None:
                cursor = self._conn.execute(
                    """
                    INSERT INTO idempotency_keys (
                        key, run_id, step_id, status, result_json,
                        created_at, updated_at, owner_token, lease_expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(key) DO NOTHING
                    """,
                    (
                        key,
                        run_id,
                        step_id,
                        "running",
                        result_json,
                        now,
                        now,
                        owner_token,
                        expires,
                    ),
                )
            elif expected_status == "running":
                cursor = self._conn.execute(
                    """
                    UPDATE idempotency_keys
                    SET run_id = ?, step_id = ?, status = ?,
                        result_json = ?, updated_at = ?,
                        owner_token = ?, lease_expires_at = ?
                    WHERE key = ? AND status = 'running'
                      AND lease_expires_at IS NOT NULL
                      AND lease_expires_at <= ?
                    """,
                    (
                        run_id,
                        step_id,
                        "running",
                        result_json,
                        now,
                        owner_token,
                        expires,
                        key,
                        now,
                    ),
                )
            else:
                cursor = self._conn.execute(
                    """
                    UPDATE idempotency_keys
                    SET run_id = ?, step_id = ?, status = ?,
                        result_json = ?, updated_at = ?,
                        owner_token = ?, lease_expires_at = ?
                    WHERE key = ? AND status = ?
                    """,
                    (
                        run_id,
                        step_id,
                        "running",
                        result_json,
                        now,
                        owner_token,
                        expires,
                        key,
                        expected_status,
                    ),
                )
        return cursor.rowcount == 1

    def settle_idempotent(
        self,
        key: str,
        run_id: str,
        step_id: str,
        status: str,
        result: dict | None,
        *,
        owner_token: str | None,
    ) -> bool:
        """Settle a ``running`` row only when ``owner_token`` still owns it."""
        now = _utc_now()
        result_json = None if result is None else _dump(result)
        with self._lock, self._conn:
            if owner_token is None:
                cursor = self._conn.execute(
                    """
                    UPDATE idempotency_keys
                    SET run_id = ?, step_id = ?, status = ?,
                        result_json = ?, updated_at = ?,
                        lease_expires_at = NULL
                    WHERE key = ? AND status = 'running'
                      AND owner_token IS NULL
                    """,
                    (run_id, step_id, status, result_json, now, key),
                )
            else:
                cursor = self._conn.execute(
                    """
                    UPDATE idempotency_keys
                    SET run_id = ?, step_id = ?, status = ?,
                        result_json = ?, updated_at = ?,
                        lease_expires_at = NULL
                    WHERE key = ? AND status = 'running'
                      AND owner_token = ?
                    """,
                    (
                        run_id,
                        step_id,
                        status,
                        result_json,
                        now,
                        key,
                        owner_token,
                    ),
                )
        return cursor.rowcount == 1

    def put_idempotent(
        self, key: str, run_id: str, step_id: str, status: str, result: dict | None
    ) -> None:
        now = _utc_now()
        result_json = None if result is None else _dump(result)
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO idempotency_keys (
                    key, run_id, step_id, status, result_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    run_id = excluded.run_id,
                    step_id = excluded.step_id,
                    status = excluded.status,
                    result_json = excluded.result_json,
                    updated_at = excluded.updated_at
                """,
                (key, run_id, step_id, status, result_json, now, now),
            )

    def delete_idempotent_for_step(self, run_id: str, step_id: str) -> None:
        """Forget attempts for a step that a REWIND rolled back.

        The step result no longer describes the restored workspace, so both
        ``succeeded`` and ``failed`` records must stop short-circuiting a
        reissued call.  Keys include the tool name and arguments, which the
        runtime does not have at rewind time, hence the (run, step) delete.
        """
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM idempotency_keys WHERE run_id = ? AND step_id = ?",
                (run_id, step_id),
            )

    # -- runs --------------------------------------------------------------

    def list_runs(
        self, status: str | None = None, limit: int | None = None
    ) -> list[dict]:
        query = """
            SELECT run_id, status, config_json, created_at, updated_at, trace_id
            FROM runs
        """
        params: list[Any] = []
        if status is not None:
            query += " WHERE status = ?"
            params.append(status)
        if limit is not None:
            # Newest N by creation, then flip back to the ascending order
            # callers already see from the unlimited query.
            query += " ORDER BY created_at DESC, run_id DESC LIMIT ?"
            params.append(int(limit))
        else:
            query += " ORDER BY created_at, run_id"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        if limit is not None:
            rows = list(reversed(rows))
        return [
            {
                "run_id": row["run_id"],
                "status": row["status"],
                "config": json.loads(row["config_json"]),
                "created": row["created_at"],
                "updated": row["updated_at"],
                "trace_id": row["trace_id"],
            }
            for row in rows
        ]

    def get_run(self, run_id: str) -> dict | None:
        """Return the ``runs`` projection for one run, or ``None``."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT run_id, status, config_json, created_at, updated_at,
                       trace_id
                FROM runs
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "run_id": row["run_id"],
            "status": row["status"],
            "config": json.loads(row["config_json"]),
            "created": row["created_at"],
            "updated": row["updated_at"],
            "trace_id": row["trace_id"],
        }
