"""SQLite StateStore behavior (spec §8.1).

These tests use real temporary SQLite databases.  They exercise the public
``StateStore`` surface only: event append/replay, run rows, snapshots,
idempotency keys and the store's failure behavior.
"""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import pytest

from runtime.state_store import SQLiteStateStore, StateStore


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "state.db"


@pytest.fixture
def store(db_path: Path):
    value = SQLiteStateStore(db_path)
    yield value
    value.close()


def test_append_and_load_events_in_order(store: SQLiteStateStore) -> None:
    assert store.append_event("run-1", "RUN_CREATED", {"task": {"goal": "x"}}) == 1
    assert store.append_event("run-1", "STATE_CHANGED", {"to": "PLANNING"}) == 2
    assert store.append_event("run-1", "LLM_REQUEST", {"step_id": "s1"}) == 3
    assert store.append_event("run-1", "TOOL_RESULT", {"step_id": "s1", "ok": True}) == 4

    events = store.load_events("run-1")
    assert [event["seq"] for event in events] == [1, 2, 3, 4]
    assert [event["type"] for event in events] == [
        "RUN_CREATED",
        "STATE_CHANGED",
        "LLM_REQUEST",
        "TOOL_RESULT",
    ]
    assert events[0]["payload"] == {"task": {"goal": "x"}}
    assert events[3]["payload"] == {"step_id": "s1", "ok": True}
    assert all(set(event) == {"seq", "type", "payload"} for event in events)

    assert store.load_events("run-1", after_seq=2) == [
        {"seq": 3, "type": "LLM_REQUEST", "payload": {"step_id": "s1"}},
        {"seq": 4, "type": "TOOL_RESULT", "payload": {"step_id": "s1", "ok": True}},
    ]
    assert store.load_events("run-1", after_seq=4) == []


def test_sequences_are_per_run(store: SQLiteStateStore) -> None:
    assert store.append_event("run-a", "RUN_CREATED", {}) == 1
    assert store.append_event("run-b", "RUN_CREATED", {}) == 1
    assert store.append_event("run-a", "STATE_CHANGED", {"to": "PLANNING"}) == 2
    assert store.append_event("run-b", "STATE_CHANGED", {"to": "PLANNING"}) == 2


def test_wal_mode_and_events_survive_reopen(db_path: Path) -> None:
    first = SQLiteStateStore(db_path)
    assert first.append_event("run-wal", "RUN_CREATED", {"task": {"goal": "wal"}}) == 1
    first.close()

    # WAL is a persistent property of the database, so a fresh raw connection
    # must observe it before the store is reopened.
    raw = sqlite3.connect(db_path)
    try:
        assert raw.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        raw.close()

    second = SQLiteStateStore(db_path)
    try:
        assert second.load_events("run-wal") == [
            {"seq": 1, "type": "RUN_CREATED", "payload": {"task": {"goal": "wal"}}}
        ]
    finally:
        second.close()


def test_events_are_append_only(store: SQLiteStateStore) -> None:
    store.append_event("run-immutable", "RUN_CREATED", {"task": {"goal": "x"}})
    original = store.load_events("run-immutable")

    store.append_event("run-immutable", "STATE_CHANGED", {"to": "PLANNING"})
    assert store.load_events("run-immutable")[: len(original)] == original

    assert not [
        name
        for name in ("update_event", "delete_event", "update_events", "delete_events")
        if hasattr(store, name)
    ]


def test_concurrent_appends_get_unique_event_ids_and_monotonic_sequences(
    store: SQLiteStateStore, db_path: Path
) -> None:
    total = 40
    barrier = threading.Barrier(total)

    def append(index: int) -> int:
        barrier.wait()
        return store.append_event("run-concurrent", "TOOL_REQUEST", {"index": index})

    with ThreadPoolExecutor(max_workers=total) as pool:
        sequences = list(pool.map(append, range(total)))

    assert sorted(sequences) == list(range(1, total + 1))
    events = store.load_events("run-concurrent")
    assert [event["seq"] for event in events] == list(range(1, total + 1))
    assert {event["payload"]["index"] for event in events} == set(range(total))

    raw = sqlite3.connect(db_path)
    try:
        event_ids = [
            row[0]
            for row in raw.execute(
                "SELECT event_id FROM run_events WHERE run_id = ?", ("run-concurrent",)
            )
        ]
    finally:
        raw.close()
    assert len(event_ids) == total
    assert len(set(event_ids)) == total
    assert all(event_ids)


def test_run_rows_track_status_config_and_list_filter(store: SQLiteStateStore) -> None:
    store.append_event(
        "run-planning",
        "RUN_CREATED",
        {"task": {"goal": "a"}, "config": {"max_steps": 7}, "status": "PLANNING"},
    )
    store.append_event("run-planning", "STATE_CHANGED", {"to": "EXECUTING_TOOL"})

    store.append_event(
        "run-completed",
        "RUN_CREATED",
        {"task": {"goal": "b"}, "config": {"max_steps": 3}},
    )
    store.append_event("run-completed", "RUN_FINISHED", {"status": "COMPLETED"})

    store.append_event("run-paused", "RUN_CREATED", {"task": {"goal": "c"}})
    store.append_event("run-paused", "PAUSE", {"previous_state": "OBSERVING"})

    store.append_event("run-cancelled", "RUN_CREATED", {"task": {"goal": "d"}})
    store.append_event("run-cancelled", "CANCEL", {"reason": "cancelled"})

    runs = {row["run_id"]: row for row in store.list_runs()}
    assert set(runs) == {"run-planning", "run-completed", "run-paused", "run-cancelled"}

    assert runs["run-planning"]["status"] == "EXECUTING_TOOL"
    assert runs["run-planning"]["config"] == {"max_steps": 7}
    assert runs["run-completed"]["status"] == "COMPLETED"
    assert runs["run-completed"]["config"] == {"max_steps": 3}
    assert runs["run-paused"]["status"] == "INTERRUPTED"
    assert runs["run-cancelled"]["status"] == "FAILED"

    for row in runs.values():
        assert set(row) == {
            "run_id",
            "status",
            "config",
            "created",
            "updated",
            "trace_id",
        }
        datetime.fromisoformat(row["created"].replace("Z", "+00:00"))
        datetime.fromisoformat(row["updated"].replace("Z", "+00:00"))

    assert [row["run_id"] for row in store.list_runs("COMPLETED")] == ["run-completed"]
    assert [row["run_id"] for row in store.list_runs("FAILED")] == ["run-cancelled"]
    assert store.list_runs("INIT") == []


def test_snapshot_round_trip_returns_latest_by_seq(store: SQLiteStateStore) -> None:
    assert store.load_latest_snapshot("run-snap") is None

    store.save_snapshot("run-snap", 3, {"state": "OBSERVING", "step": 3}, "commit-3")
    store.save_snapshot("run-snap", 8, {"state": "COMPLETED", "step": 8}, None)
    store.save_snapshot("run-snap", 5, {"state": "PLANNING", "step": 5}, "commit-5")

    assert store.load_latest_snapshot("run-snap") == {
        "state": "COMPLETED",
        "step": 8,
        "snapshot_seq": 8,
        "workspace_commit": None,
    }

    # Re-saving the newest seq replaces that snapshot without changing which
    # seq is latest.
    store.save_snapshot("run-snap", 8, {"state": "OBSERVING", "step": 88}, "commit-88")
    assert store.load_latest_snapshot("run-snap") == {
        "state": "OBSERVING",
        "step": 88,
        "snapshot_seq": 8,
        "workspace_commit": "commit-88",
    }

    assert store.load_latest_snapshot("other-run") is None


def test_idempotency_round_trip_and_overwrite(store: SQLiteStateStore) -> None:
    assert store.get_idempotent("key-1") is None

    store.put_idempotent("key-1", "run-1", "step-1", "running", None)
    assert store.get_idempotent("key-1") == {"status": "running", "result": None}

    store.put_idempotent("key-1", "run-1", "step-1", "succeeded", {"exit_code": 0})
    assert store.get_idempotent("key-1") == {
        "status": "succeeded",
        "result": {"exit_code": 0},
    }

    store.put_idempotent("key-1", "run-1", "step-1", "failed", {"error": "boom"})
    assert store.get_idempotent("key-1") == {
        "status": "failed",
        "result": {"error": "boom"},
    }


def test_unknown_run_is_empty_not_an_error(store: SQLiteStateStore) -> None:
    assert store.load_events("missing-run") == []
    assert store.load_events("missing-run", after_seq=100) == []
    assert store.load_latest_snapshot("missing-run") is None
    assert store.get_idempotent("missing-key") is None


def test_invalid_database_path_raises(tmp_path: Path) -> None:
    directory = tmp_path / "not-a-database"
    directory.mkdir()

    with pytest.raises(sqlite3.Error):
        SQLiteStateStore(directory)


def test_protocol_surface_has_no_mutation_api() -> None:
    public = {name for name in dir(StateStore) if not name.startswith("_")}
    assert public == {
        "append_event",
        "claim_idempotent",
        "delete_idempotent_for_step",
        "get_idempotent",
        "get_idempotent_lease",
        "get_run",
        "list_runs",
        "load_events",
        "load_latest_snapshot",
        "put_idempotent",
        "save_snapshot",
        "settle_idempotent",
    }


def test_delete_idempotent_for_step_clears_only_that_step(
    store: SQLiteStateStore,
) -> None:
    store.put_idempotent("key-1", "run-1", "step-1", "succeeded", {"ok": True})
    store.put_idempotent("key-2", "run-1", "step-2", "failed", {"ok": False})
    store.put_idempotent("key-3", "run-2", "step-1", "succeeded", {"ok": True})

    store.delete_idempotent_for_step("run-1", "step-1")

    assert store.get_idempotent("key-1") is None
    assert store.get_idempotent("key-2") is not None
    assert store.get_idempotent("key-3") is not None
