"""SQLite state for the Python sync gateway.

``SyncStore`` mirrors the authoritative revision returned by the
workspace-engine.  It never applies file writes itself; the gateway only records
ACK/metadata here after ``WorkspaceEngineClient.apply_file_batch`` succeeds.

The database uses WAL so readers (internal conflict queries) do not block the
gateway's writes.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

_SCHEMA = """
CREATE TABLE IF NOT EXISTS workspaces (
    workspace_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS applied_events (
    event_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS conflicts (
    event_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    path TEXT NOT NULL,
    local_sha256 TEXT,
    remote_sha256 TEXT,
    base_sha256 TEXT,
    local_conflict_path TEXT,
    resolved INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS conflicts_workspace_idx
    ON conflicts (workspace_id, resolved);

CREATE TABLE IF NOT EXISTS file_index (
    workspace_id TEXT NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    mode INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (workspace_id, path)
);

CREATE TABLE IF NOT EXISTS tombstones (
    workspace_id TEXT NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT,
    deleted_at TEXT NOT NULL,
    PRIMARY KEY (workspace_id, path)
);
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class SyncStore:
    """WAL-backed SQLite store for gateway ACKs, conflicts and file metadata."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = path
        self._lock = threading.RLock()
        self._closed = False
        connection_path = str(path)
        if connection_path != ":memory:":
            resolved = Path(path).expanduser()
            resolved.parent.mkdir(parents=True, exist_ok=True)
            connection_path = str(resolved)
        self._conn = sqlite3.connect(
            connection_path,
            check_same_thread=False,
            timeout=10.0,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=10000")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    # -- lifecycle ---------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.close()

    def __enter__(self) -> "SyncStore":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- revisions ---------------------------------------------------------

    def get_revision(self, workspace_id: str) -> int:
        """Return the mirrored engine revision (0 when unknown)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT revision FROM workspaces WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchone()
        return int(row["revision"]) if row is not None else 0

    def update_revision(self, workspace_id: str, revision: int) -> int:
        """Mirror an engine revision without ever moving backwards."""
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO workspaces (workspace_id, revision)
                VALUES (?, ?)
                ON CONFLICT(workspace_id) DO UPDATE SET
                    revision = MAX(workspaces.revision, excluded.revision)
                """,
                (workspace_id, int(revision)),
            )
        return self.get_revision(workspace_id)

    # -- idempotency -------------------------------------------------------

    def record_applied(self, event_id: str, revision: int) -> bool:
        """Record an applied event once; returns True only for a new event."""
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO applied_events (event_id, revision) VALUES (?, ?)",
                (event_id, int(revision)),
            )
        return cursor.rowcount == 1

    def get_applied_revision(self, event_id: str) -> int | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT revision FROM applied_events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
        return int(row["revision"]) if row is not None else None

    # -- conflicts ---------------------------------------------------------

    def add_conflict(
        self,
        workspace_id: str,
        event_id: str,
        *,
        path: str,
        local_sha256: str | None = None,
        remote_sha256: str | None = None,
        base_sha256: str | None = None,
        local_conflict_path: str | None = None,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO conflicts (
                    event_id, workspace_id, path, local_sha256, remote_sha256,
                    base_sha256, local_conflict_path, resolved
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(event_id) DO UPDATE SET
                    workspace_id = excluded.workspace_id,
                    path = excluded.path,
                    local_sha256 = excluded.local_sha256,
                    remote_sha256 = excluded.remote_sha256,
                    base_sha256 = excluded.base_sha256,
                    local_conflict_path = excluded.local_conflict_path,
                    resolved = 0
                """,
                (
                    event_id,
                    workspace_id,
                    path,
                    local_sha256,
                    remote_sha256,
                    base_sha256,
                    local_conflict_path,
                ),
            )

    def list_conflicts(
        self, workspace_id: str, *, include_resolved: bool = False
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM conflicts WHERE workspace_id = ?"
        params: list[Any] = [workspace_id]
        if not include_resolved:
            query += " AND resolved = 0"
        query += " ORDER BY path, event_id"
        with self._lock:
            rows: Iterable[sqlite3.Row] = self._conn.execute(query, params).fetchall()
        return [self._conflict_dict(row) for row in rows]

    def resolve_conflict(self, workspace_id: str, event_id: str) -> bool:
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                UPDATE conflicts SET resolved = 1
                WHERE workspace_id = ? AND event_id = ? AND resolved = 0
                """,
                (workspace_id, event_id),
            )
        return cursor.rowcount == 1

    @staticmethod
    def _conflict_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "event_id": row["event_id"],
            "workspace_id": row["workspace_id"],
            "path": row["path"],
            "local_sha256": row["local_sha256"],
            "remote_sha256": row["remote_sha256"],
            "base_sha256": row["base_sha256"],
            "local_conflict_path": row["local_conflict_path"],
            "resolved": bool(row["resolved"]),
        }

    # -- file index --------------------------------------------------------

    def get_file(self, workspace_id: str, path: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT workspace_id, path, sha256, size, mode, updated_at
                FROM file_index WHERE workspace_id = ? AND path = ?
                """,
                (workspace_id, path),
            ).fetchone()
        if row is None:
            return None
        return {
            "workspace_id": row["workspace_id"],
            "path": row["path"],
            "sha256": row["sha256"],
            "size": int(row["size"]),
            "mode": int(row["mode"]),
            "updated_at": row["updated_at"],
        }

    def upsert_file(
        self,
        workspace_id: str,
        path: str,
        *,
        sha256: str,
        size: int,
        mode: int,
        updated_at: str | None = None,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO file_index (
                    workspace_id, path, sha256, size, mode, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(workspace_id, path) DO UPDATE SET
                    sha256 = excluded.sha256,
                    size = excluded.size,
                    mode = excluded.mode,
                    updated_at = excluded.updated_at
                """,
                (
                    workspace_id,
                    path,
                    sha256,
                    int(size),
                    int(mode),
                    updated_at or _utc_now(),
                ),
            )
            self._conn.execute(
                "DELETE FROM tombstones WHERE workspace_id = ? AND path = ?",
                (workspace_id, path),
            )

    def remove_file(self, workspace_id: str, path: str) -> None:
        """Drop a deleted file from the index and keep a delete tombstone.

        The tombstone is what lets a later HELLO tell an edge client that the
        cloud deleted a path; without it the path looks "unknown" and the edge
        would resurrect its local copy.
        """
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT sha256 FROM file_index WHERE workspace_id = ? AND path = ?",
                (workspace_id, path),
            ).fetchone()
            previous = row["sha256"] if row is not None else None
            self._conn.execute(
                "DELETE FROM file_index WHERE workspace_id = ? AND path = ?",
                (workspace_id, path),
            )
            self._conn.execute(
                """
                INSERT INTO tombstones (workspace_id, path, sha256, deleted_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(workspace_id, path) DO UPDATE SET
                    sha256 = COALESCE(excluded.sha256, tombstones.sha256),
                    deleted_at = excluded.deleted_at
                """,
                (workspace_id, path, previous, _utc_now()),
            )

    def list_files(self, workspace_id: str) -> list[dict[str, Any]]:
        """Return the mirrored live file index ordered by path."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT workspace_id, path, sha256, size, mode, updated_at
                FROM file_index WHERE workspace_id = ? ORDER BY path
                """,
                (workspace_id,),
            ).fetchall()
        return [
            {
                "workspace_id": row["workspace_id"],
                "path": row["path"],
                "sha256": row["sha256"],
                "size": int(row["size"]),
                "mode": int(row["mode"]),
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    def list_tombstones(self, workspace_id: str) -> list[dict[str, Any]]:
        """Return delete tombstones ordered by path."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT workspace_id, path, sha256, deleted_at
                FROM tombstones WHERE workspace_id = ? ORDER BY path
                """,
                (workspace_id,),
            ).fetchall()
        return [
            {
                "workspace_id": row["workspace_id"],
                "path": row["path"],
                "sha256": row["sha256"],
                "deleted_at": row["deleted_at"],
            }
            for row in rows
        ]
