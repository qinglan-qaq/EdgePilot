"""Read-only rehydration contract (spec §5.1, §5.2).

The control plane keeps run handles only in memory.  These tests pin the
persistence projection the service falls back to after a restart: ``trace_id``
survives in the ``runs`` table, ``get_run`` answers a single run, and
``list_runs(limit=...)`` is bounded.  No Docker, engine or runtime is started;
every case uses a temporary SQLite file.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone

import pytest

from harness_control.models import CreateRunRequest
from harness_control.service import HarnessControlService
from runtime.models import HarnessError, RunResult, RunState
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


# -- service fallback ------------------------------------------------------


class ForbiddenFactory:
    """A runtime factory that proves the read path never builds a runtime."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, workspace_id: str) -> object:
        self.calls += 1
        raise AssertionError(
            f"runtime_factory called for {workspace_id!r} on the read path"
        )


class SpyStore:
    """Delegating store that counts reads and forbids every write."""

    def __init__(self, inner: SQLiteStateStore) -> None:
        self.inner = inner
        self.calls = {"list_runs": 0, "get_run": 0, "load_latest_snapshot": 0}
        self.writes: list[str] = []

    def list_runs(self, *args, **kwargs):
        self.calls["list_runs"] += 1
        return self.inner.list_runs(*args, **kwargs)

    def get_run(self, run_id: str):
        self.calls["get_run"] += 1
        return self.inner.get_run(run_id)

    def load_latest_snapshot(self, run_id: str):
        self.calls["load_latest_snapshot"] += 1
        return self.inner.load_latest_snapshot(run_id)

    def _forbidden(self, name: str):
        self.writes.append(name)
        raise AssertionError(f"read path called write method {name}")

    def append_event(self, *args, **kwargs):
        return self._forbidden("append_event")

    def save_snapshot(self, *args, **kwargs):
        return self._forbidden("save_snapshot")

    def put_idempotent(self, *args, **kwargs):
        return self._forbidden("put_idempotent")


def _service(store, factory: object) -> HarnessControlService:
    return HarnessControlService(factory, None, state_store=store)


def _move(store: SQLiteStateStore, run_id: str, status: RunState) -> None:
    store.append_event(run_id, "STATE_CHANGED", {"to": status.value})


def _row_counts(store: SQLiteStateStore) -> tuple[int, int]:
    with store._lock:
        events = store.conn.execute(
            "SELECT COUNT(*) FROM run_events"
        ).fetchone()[0]
        snapshots = store.conn.execute(
            "SELECT COUNT(*) FROM run_snapshots"
        ).fetchone()[0]
    return int(events), int(snapshots)


@pytest.mark.asyncio
async def test_list_and_get_survive_restart(tmp_path) -> None:
    store = SQLiteStateStore(str(tmp_path / "state.db"))
    _created(store, "run-1", trace_id="trace-1")
    _move(store, "run-1", RunState.COMPLETED)

    factory = ForbiddenFactory()
    service = _service(store, factory)

    views = await service.list()
    assert [view.run_id for view in views] == ["run-1"]
    assert views[0].status == RunState.COMPLETED

    view = await service.get("run-1")
    assert view.status == RunState.COMPLETED
    assert view.trace_id == "trace-1"
    assert factory.calls == 0


@pytest.mark.asyncio
async def test_non_terminal_orphan_is_reported_interrupted(tmp_path) -> None:
    store = SQLiteStateStore(str(tmp_path / "state.db"))
    _created(store, "orphan")
    _move(store, "orphan", RunState.PLANNING)

    service = _service(store, ForbiddenFactory())

    view = await service.get("orphan")
    assert view.status == RunState.INTERRUPTED

    views = await service.list()
    assert [item.status for item in views] == [RunState.INTERRUPTED]
    assert RunState.PLANNING not in {item.status for item in views}


@pytest.mark.asyncio
async def test_waiting_approval_orphan_is_interrupted(tmp_path) -> None:
    store = SQLiteStateStore(str(tmp_path / "state.db"))
    _created(store, "approval")
    _move(store, "approval", RunState.WAITING_APPROVAL)

    service = _service(store, ForbiddenFactory())

    assert (await service.get("approval")).status == RunState.INTERRUPTED
    assert [v.status for v in await service.list()] == [RunState.INTERRUPTED]


@pytest.mark.asyncio
async def test_terminal_run_keeps_original_status(tmp_path) -> None:
    store = SQLiteStateStore(str(tmp_path / "state.db"))
    for run_id, status in (
        ("done", RunState.COMPLETED),
        ("failed", RunState.FAILED),
        ("dead", RunState.INTERRUPTED),
    ):
        _created(store, run_id)
        _move(store, run_id, status)

    service = _service(store, ForbiddenFactory())

    for run_id, status in (
        ("done", RunState.COMPLETED),
        ("failed", RunState.FAILED),
        ("dead", RunState.INTERRUPTED),
    ):
        assert (await service.get(run_id)).status == status
    assert {v.run_id: v.status for v in await service.list()} == {
        "done": RunState.COMPLETED,
        "failed": RunState.FAILED,
        "dead": RunState.INTERRUPTED,
    }


@pytest.mark.asyncio
async def test_terminal_status_is_not_rewritten(tmp_path) -> None:
    store = SQLiteStateStore(str(tmp_path / "state.db"))
    for run_id, status in (
        ("done", RunState.COMPLETED),
        ("failed", RunState.FAILED),
        ("dead", RunState.INTERRUPTED),
    ):
        _created(store, run_id)
        _move(store, run_id, status)

    service = _service(store, ForbiddenFactory())

    for run_id, status in (
        ("done", RunState.COMPLETED),
        ("failed", RunState.FAILED),
        ("dead", RunState.INTERRUPTED),
    ):
        assert (await service.get(run_id)).status == status
    # The projection is untouched: no INTERRUPTED write-back for terminal runs.
    assert store.get_run("done")["status"] == RunState.COMPLETED.value
    assert store.get_run("failed")["status"] == RunState.FAILED.value
    assert store.get_run("dead")["status"] == RunState.INTERRUPTED.value


@pytest.mark.asyncio
async def test_get_missing_run_is_404(tmp_path) -> None:
    store = SQLiteStateStore(str(tmp_path / "state.db"))
    service = _service(store, ForbiddenFactory())

    with pytest.raises(HarnessError) as raised:
        await service.get("never-created")
    assert raised.value.code == "run_not_found"


@pytest.mark.asyncio
async def test_list_is_bounded_and_offline(tmp_path) -> None:
    store = SQLiteStateStore(str(tmp_path / "state.db"))
    for run_id in ("run-a", "run-b", "run-c"):
        _created(store, run_id)
        _move(store, run_id, RunState.COMPLETED)
    spy = SpyStore(store)
    factory = ForbiddenFactory()
    service = _service(spy, factory)

    views = await service.list()

    assert len(views) == 3
    assert spy.calls == {
        "list_runs": 1,
        "get_run": 0,
        "load_latest_snapshot": 0,
    }
    assert factory.calls == 0


@pytest.mark.asyncio
async def test_get_fills_from_snapshot(tmp_path) -> None:
    store = SQLiteStateStore(str(tmp_path / "state.db"))
    _created(store, "run-1")
    _move(store, "run-1", RunState.COMPLETED)
    store.save_snapshot(
        "run-1",
        1,
        {"current_step_id": "step-1", "budget": {"tokens": 5}},
        workspace_commit="commit-1",
    )

    service = _service(store, ForbiddenFactory())

    view = await service.get("run-1")
    assert view.current_step_id == "step-1"
    assert view.budget == {"tokens": 5}
    assert view.workspace_commit == "commit-1"


@pytest.mark.asyncio
async def test_read_path_does_not_write_events_or_snapshots(tmp_path) -> None:
    store = SQLiteStateStore(str(tmp_path / "state.db"))
    _created(store, "orphan")
    _move(store, "orphan", RunState.PLANNING)
    before = _row_counts(store)

    spy = SpyStore(store)
    service = _service(spy, ForbiddenFactory())

    await service.list()
    await service.get("orphan")

    assert spy.writes == []
    assert _row_counts(store) == before


@pytest.mark.asyncio
async def test_orphan_control_calls_still_404(tmp_path) -> None:
    store = SQLiteStateStore(str(tmp_path / "state.db"))
    _created(store, "orphan")
    _move(store, "orphan", RunState.PLANNING)

    service = _service(store, ForbiddenFactory())

    # Visible in the read projection, but not controllable without a handle.
    assert (await service.get("orphan")).status == RunState.INTERRUPTED
    for action in (
        lambda: service.pause("orphan"),
        lambda: service.cancel("orphan"),
    ):
        with pytest.raises(HarnessError) as raised:
            await action()
        assert raised.value.code == "run_not_found"


class GateRuntime:
    """Runtime fake that persists RUN_CREATED and gates status projection.

    Mirrors the gate pattern in ``test_run_api.py`` but writes the real
    projection row so ``list`` sees it while it is still awaiting a view.
    """

    def __init__(self, store: SQLiteStateStore) -> None:
        self.store = store
        self.status_gates: dict[str, asyncio.Event] = {}
        self.status_entered = asyncio.Event()
        self.release = asyncio.Event()
        self.start_events: dict[str, asyncio.Event] = {}

    async def start(self, task, config=None, *, run_id=None, trace_id=None):
        self.store.append_event(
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
        event = asyncio.Event()
        event.set()
        self.start_events[run_id] = event
        await self.release.wait()
        return RunResult(
            run_id=run_id,
            trace_id=trace_id or "trace-1",
            status=RunState.COMPLETED,
            started_at=datetime.now(timezone.utc),
        )

    async def status(self, run_id):
        gate = self.status_gates.get(run_id)
        if gate is not None:
            self.status_entered.set()
            await gate.wait()
        return RunState.COMPLETED if self.release.is_set() else RunState.INIT

    async def view(self, run_id):
        return {
            "current_step_id": None,
            "budget": {},
            "workspace_commit": None,
        }

    async def aclose(self) -> None:
        return None


async def _wait_for_start(runtime: GateRuntime, run_id: str) -> None:
    for _ in range(1000):
        event = runtime.start_events.get(run_id)
        if event is not None:
            await asyncio.wait_for(event.wait(), 1)
            return
        await asyncio.sleep(0)
    raise AssertionError(f"run {run_id} never started")


@pytest.mark.asyncio
async def test_list_does_not_project_concurrently_created_run_as_interrupted(
    tmp_path,
) -> None:
    """I1: a run created during list's await must not be projected INTERRUPTED.

    ``list`` snapshots handles at t0 but its ``_view`` await yields.  A
    concurrent ``create`` registers a handle and writes RUN_CREATED before
    ``list_runs`` runs at t1, so the merge must exclude the live ``_handles``
    as well as the t0 snapshot.
    """
    store = SQLiteStateStore(str(tmp_path / "state.db"))
    runtime = GateRuntime(store)
    service = HarnessControlService(
        lambda workspace_id: runtime, None, state_store=store
    )

    first = await service.create(
        CreateRunRequest(task={}, workspace_id="demo-ws")
    )

    gate = asyncio.Event()
    runtime.status_gates[first.run_id] = gate
    listing = asyncio.create_task(service.list())
    await asyncio.wait_for(runtime.status_entered.wait(), 1)

    second = await service.create(
        CreateRunRequest(task={}, workspace_id="demo-ws")
    )
    await _wait_for_start(runtime, second.run_id)
    assert store.get_run(second.run_id) is not None

    gate.set()
    views = await asyncio.wait_for(listing, 1)

    statuses = {view.run_id: view.status for view in views}
    # Absent (deferred to the next list) or live is fine; INTERRUPTED is the
    # false positive this guard prevents, including a later self-heal.
    assert statuses.get(second.run_id) != RunState.INTERRUPTED

    runtime.release.set()
    await asyncio.wait_for(service.wait(first.run_id), 1)
    await asyncio.wait_for(service.wait(second.run_id), 1)

    later = {view.run_id: view.status for view in await service.list()}
    assert later[second.run_id] != RunState.INTERRUPTED


class BrokenReadStore:
    """Store whose projection read fails, as during a transient DB outage."""

    def get_run(self, run_id: str):
        raise RuntimeError("state store unavailable")


def test_trace_id_for_store_error_returns_none() -> None:
    service = HarnessControlService(
        ForbiddenFactory(), None, state_store=BrokenReadStore()
    )

    # Error handling must not raise from inside the error envelope builder.
    assert service.trace_id_for("run-1") is None
