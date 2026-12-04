from fastapi.testclient import TestClient

from workspace.engine import app

TOKEN = "test-token"


def test_engine_requires_bearer() -> None:
    client = TestClient(app)
    response = client.post("/internal/v1/sandboxes", json={})
    assert response.status_code == 401
    assert response.json()["code"] == "auth_failed"


def test_checkpoint_is_idempotent(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HARNESS_ENGINE_TOKEN", TOKEN)
    monkeypatch.setenv("HARNESS_WORKSPACES_ROOT", str(tmp_path))
    import importlib

    import workspace.engine as engine_mod

    engine_mod = importlib.reload(engine_mod)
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
    assert second.status_code == 200
    assert first.json()["commit_hash"] == second.json()["commit_hash"]
    assert second.json()["noop"] is True
