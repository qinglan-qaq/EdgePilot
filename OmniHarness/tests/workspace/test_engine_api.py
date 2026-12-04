import importlib
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from workspace.engine import app
from workspace.models import SandboxInfo
from workspace.snapshot import WorkspaceSnapshotter

TOKEN = "test-token"


def _reload_engine(monkeypatch, root: Path):
    monkeypatch.setenv("HARNESS_ENGINE_TOKEN", TOKEN)
    monkeypatch.setenv("HARNESS_WORKSPACES_ROOT", str(root))
    import workspace.engine as engine_mod

    return importlib.reload(engine_mod)


def test_engine_requires_bearer() -> None:
    client = TestClient(app)
    response = client.post("/internal/v1/sandboxes", json={})
    assert response.status_code == 401
    assert response.json()["code"] == "auth_failed"


def test_checkpoint_is_idempotent(tmp_path, monkeypatch) -> None:
    workspace_root = tmp_path / "ws1"
    workspace_root.mkdir()
    WorkspaceSnapshotter(workspace_root).init()
    (workspace_root / "file.txt").write_text("hello\n", encoding="utf-8")

    engine_mod = _reload_engine(monkeypatch, tmp_path)
    client = TestClient(engine_mod.app)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    payload = {"step_id": "step-1", "metadata": {}}
    first = client.post(
        "/internal/v1/workspaces/ws1/checkpoints", json=payload, headers=headers
    )
    second = client.post(
        "/internal/v1/workspaces/ws1/checkpoints", json=payload, headers=headers
    )
    assert first.status_code == 200
    assert first.json()["noop"] is False
    assert second.status_code == 200
    assert second.json()["commit_hash"] == first.json()["commit_hash"]
    assert second.json()["noop"] is True


def test_error_envelope_not_found(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    client = TestClient(engine_mod.app)
    response = client.get(
        "/nope",
        headers={"Authorization": f"Bearer {TOKEN}", "X-Request-Id": "req-404"},
    )
    body = response.json()
    assert response.status_code == 404
    assert {"code", "message", "detail", "trace_id"} <= set(body)
    assert body["code"] == "not_found"
    assert body["trace_id"] == "req-404"


def test_error_envelope_validation(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    client = TestClient(engine_mod.app)
    response = client.post(
        "/internal/v1/workspaces/ws1/checkpoints",
        json={"step_id": ""},
        headers={"Authorization": f"Bearer {TOKEN}", "X-Request-Id": "req-422"},
    )
    body = response.json()
    assert response.status_code == 422
    assert {"code", "message", "detail", "trace_id"} <= set(body)
    assert body["code"] == "invalid_argument"
    assert body["trace_id"] == "req-422"


def test_workspace_lease_rejects_busy_workspace(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    client = TestClient(engine_mod.app)
    lock = engine_mod._workspace_lock("ws1")
    assert lock.acquire(blocking=False)
    try:
        response = client.post(
            "/internal/v1/workspaces/ws1/checkpoints",
            json={"step_id": "step-1", "metadata": {}},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
    finally:
        lock.release()
    assert response.status_code == 409
    assert response.json()["code"] == "workspace_busy"
    assert response.json()["retryable"] is True


def test_rollback_kills_active_exec_before_reset(tmp_path, monkeypatch) -> None:
    workspace_root = tmp_path / "ws1"
    snapshotter = WorkspaceSnapshotter(workspace_root)
    snapshotter.init()
    (workspace_root / "a.txt").write_text("one\n", encoding="utf-8")
    step_one = snapshotter.create_checkpoint("step-1").commit_hash
    (workspace_root / "b.txt").write_text("two\n", encoding="utf-8")
    step_two = snapshotter.create_checkpoint("step-2").commit_hash
    assert step_one != step_two

    events: list[tuple[str, str, int | None, str]] = []

    class FakeManager:
        async def list_active(self):
            now = datetime.now(timezone.utc)
            return [
                SandboxInfo(
                    sandbox_id="sb1",
                    container_id="container-1",
                    workspace_id="ws1",
                    volume_name="workspace_data",
                    workdir=str(workspace_root),
                    status="running",
                    created_at=now,
                    last_used_at=now,
                )
            ]

        async def kill_process_group(self, sandbox_id: str, pgid: int | None = None) -> None:
            events.append(("kill", sandbox_id, pgid, snapshotter.current_head()))

    engine_mod = _reload_engine(monkeypatch, tmp_path)
    monkeypatch.setattr(engine_mod, "manager", lambda: FakeManager())
    client = TestClient(engine_mod.app)
    response = client.post(
        "/internal/v1/workspaces/ws1/rollback",
        json={"step_id": "step-1"},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )

    assert response.status_code == 200
    assert events == [("kill", "sb1", None, step_two)]
    assert response.json()["rolled_back"] is True
    assert response.json()["commit_hash"] == step_one
