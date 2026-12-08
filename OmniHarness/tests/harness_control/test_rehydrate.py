"""Read-only rehydration contract (spec §5.1, §5.2).

The control plane keeps run handles only in memory.  These tests pin the
persistence projection the service falls back to after a restart: ``trace_id``
survives in the ``runs`` table, ``get_run`` answers a single run, and
``list_runs(limit=...)`` is bounded.  No Docker, engine or runtime is started;
every case uses a temporary SQLite file.
"""

from __future__ import annotations

import sqlite3

from runtime.models import RunState
from runtime.state_store import SQLiteStateStore


def _created(store: SQLiteStateStore, run_id: str, trace_id: str = "trace-1") -> None:
    store.append_event(
        run_id,
        "RUN_CREATED",
        {
            "status": RunState.INIT.value,
            "config": {},
            "trace_id": trace_id,
            "started_at": "2026-01-01T00:00:00Z",
            "budget_started_at": "2026-01-01T00:00:00Z",
        },
    )


def test_projection_persists_trace_id(tmp_path) -> None:
    store = SQLiteStateStore(str(tmp_path / "state.db"))
    _created(store, "r1", trace_id="trace-1")

    row = store.get_run("r1")

    assert row is not None
    assert row["run_id"] == "r1"
    assert row["trace_id"] == "trace-1"
    assert row["status"] == RunState.INIT.value


def test_old_schema_without_trace_id_is_migrated(tmp_path) -> None:
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(path))
    conn.execute(
        """
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            config_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO runs (run_id, status, config_json, created_at, updated_at)
        VALUES ('legacy', 'COMPLETED', '{}', '2026-01-01T00:00:00Z',
                '2026-01-01T00:00:01Z')
        """
    )
    conn.commit()
    conn.close()

    store = SQLiteStateStore(str(path))

    row = store.get_run("legacy")
    assert row is not None
    assert row["status"] == "COMPLETED"
    # Migrated rows have no trace_id index; the empty string is the contract.
    assert row["trace_id"] == ""


def test_list_runs_limit_returns_newest_n_in_ascending_order(tmp_path) -> None:
    store = SQLiteStateStore(str(tmp_path / "state.db"))
    for run_id in ("run-a", "run-b", "run-c"):
        _created(store, run_id, trace_id=f"trace-{run_id}")

    rows = store.list_runs(limit=2)

    assert [row["run_id"] for row in rows] == ["run-b", "run-c"]
