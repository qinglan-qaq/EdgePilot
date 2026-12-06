"""SQLite SyncStore behavior (spec §7.3)."""

from __future__ import annotations

from pathlib import Path

import pytest

from workspace.sync_store import SyncStore

EVENT_ID = "00000000-0000-0000-0000-000000000041"
OTHER_EVENT_ID = "00000000-0000-0000-0000-000000000042"
SHA = "a" * 64
REMOTE_SHA = "b" * 64
BASE_SHA = "c" * 64


@pytest.fixture
def store(tmp_path: Path) -> SyncStore:
    value = SyncStore(tmp_path / "sync.db")
    yield value
    value.close()


def test_revision_is_a_mirror(store: SyncStore) -> None:
    assert store.get_revision("ws1") == 0

    store.update_revision("ws1", 3)
    assert store.get_revision("ws1") == 3

    # A mirrored revision never moves backwards, even if an older engine
    # response is replayed.
    store.update_revision("ws1", 2)
    assert store.get_revision("ws1") == 3
    assert store.get_revision("ws2") == 0


def test_applied_event_idempotent_across_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "sync.db"
    first = SyncStore(db_path)
    try:
        assert first.record_applied(EVENT_ID, 7) is True
        assert first.record_applied(EVENT_ID, 9) is False
        assert first.get_applied_revision(EVENT_ID) == 7
        assert first.get_applied_revision(OTHER_EVENT_ID) is None
    finally:
        first.close()

    restarted = SyncStore(db_path)
    try:
        assert restarted.record_applied(EVENT_ID, 11) is False
        assert restarted.get_applied_revision(EVENT_ID) == 7
    finally:
        restarted.close()


def test_conflict_store_round_trip(store: SyncStore) -> None:
    store.add_conflict(
        "ws1",
        EVENT_ID,
        path="src/a.py",
        local_sha256=SHA,
        remote_sha256=REMOTE_SHA,
        base_sha256=BASE_SHA,
        local_conflict_path="src/a.py.local.conflict",
    )

    conflicts = store.list_conflicts("ws1")
    assert len(conflicts) == 1
    record = conflicts[0]
    assert record["event_id"] == EVENT_ID
    assert record["workspace_id"] == "ws1"
    assert record["path"] == "src/a.py"
    assert record["local_sha256"] == SHA
    assert record["remote_sha256"] == REMOTE_SHA
    assert record["base_sha256"] == BASE_SHA
    assert record["local_conflict_path"] == "src/a.py.local.conflict"
    assert record["resolved"] is False

    assert store.resolve_conflict("ws1", EVENT_ID) is True
    assert store.list_conflicts("ws1") == []
    resolved = store.list_conflicts("ws1", include_resolved=True)
    assert len(resolved) == 1
    assert resolved[0]["resolved"] is True

    assert store.resolve_conflict("ws1", EVENT_ID) is False
    assert store.resolve_conflict("ws1", OTHER_EVENT_ID) is False


def test_file_index_round_trip(store: SyncStore) -> None:
    store.upsert_file("ws1", "src/a.py", sha256=SHA, size=12, mode=0o644)
    record = store.get_file("ws1", "src/a.py")
    assert record is not None
    assert record["sha256"] == SHA
    assert record["size"] == 12
    assert record["mode"] == 0o644
    assert record["updated_at"]
    assert store.get_file("ws1", "missing.py") is None

    store.upsert_file("ws1", "src/a.py", sha256=REMOTE_SHA, size=13, mode=0o600)
    updated = store.get_file("ws1", "src/a.py")
    assert updated is not None
    assert updated["sha256"] == REMOTE_SHA
    assert updated["size"] == 13
    assert updated["mode"] == 0o600

    store.upsert_file("ws2", "src/a.py", sha256=REMOTE_SHA, size=13, mode=0o600)
    assert store.get_file("ws1", "src/a.py")["sha256"] == REMOTE_SHA
    assert store.get_file("ws2", "src/a.py")["sha256"] == REMOTE_SHA


def test_remove_file_keeps_tombstone_until_recreated(store: SyncStore) -> None:
    store.upsert_file("ws1", "src/a.py", sha256=SHA, size=12, mode=0o644)

    store.remove_file("ws1", "src/a.py")

    assert store.get_file("ws1", "src/a.py") is None
    live = store.list_files("ws1")
    assert live == []
    tombstones = store.list_tombstones("ws1")
    assert len(tombstones) == 1
    assert tombstones[0]["path"] == "src/a.py"
    assert tombstones[0]["sha256"] == SHA

    # Recreating the path clears the tombstone so it cannot resurrect later.
    store.upsert_file("ws1", "src/a.py", sha256=REMOTE_SHA, size=13, mode=0o644)
    assert store.list_tombstones("ws1") == []
    assert store.list_files("ws1")[0]["sha256"] == REMOTE_SHA
