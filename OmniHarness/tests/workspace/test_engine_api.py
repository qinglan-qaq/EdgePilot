import base64
import hashlib
import hmac
import importlib
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.support.fake_docker import ExecResponse, FakeDocker

TOKEN = "test-token"


def _reload_engine(monkeypatch, root: Path):
    monkeypatch.setenv("HARNESS_ENGINE_TOKEN", TOKEN)
    monkeypatch.setenv("HARNESS_WORKSPACES_ROOT", str(root))
    monkeypatch.setenv("HARNESS_META_ROOT", str(root.parent / f".{root.name}.harness_meta"))
    import workspace.engine as engine_mod

    return importlib.reload(engine_mod)


def _install_fake(monkeypatch, engine_mod, fake: FakeDocker) -> FakeDocker:
    fake.volumes.items.setdefault("workspace_data", object())
    monkeypatch.setattr(engine_mod, "_docker_client", lambda: fake)
    return fake


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


def test_engine_documents_exec_write_semantics() -> None:
    """Exec and files/batch same-path writes are last-writer-wins.

    The engine intentionally does not implement a cross-process per-path CAS
    and does not promise a ``.local.conflict`` sidecar.  The module docstring
    is the contract users read, so assert it instead of inventing a guarantee.
    """
    source = (
        Path(__file__).resolve().parents[2] / "workspace" / "engine.py"
    ).read_text(encoding="utf-8")
    assert "last-writer-wins" in source
    assert "cross-process per-path CAS" in source
    assert ".local.conflict" in source


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _make_link(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
        )
        if completed.returncode == 0:
            return
    pytest.skip(reason="host cannot create a directory symlink or junction")


def _start_blocking_exec(engine_mod, sandbox_id: str, fake: FakeDocker):
    def call():
        thread_client = TestClient(engine_mod.app)
        return thread_client.post(
            f"/internal/v1/sandboxes/{sandbox_id}/exec",
            json={"cmd": "sleep 60", "timeout_sec": 60},
            headers=_headers(),
        )

    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(call)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if engine_mod.manager().active_pgids(sandbox_id):
            return future, executor
        if future.done():
            break
        time.sleep(0.05)
    fake.release_all()
    future.result(timeout=10)
    executor.shutdown(wait=True)
    raise AssertionError("blocking exec did not register a pgid")


def _create_sandbox(client, workspace_id: str, **extra):
    payload = {"workspace_id": workspace_id, **extra}
    return client.post("/internal/v1/sandboxes", json=payload, headers=_headers())


def test_engine_requires_bearer(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)
    response = client.post("/internal/v1/sandboxes", json={})
    assert response.status_code == 401
    assert response.json()["code"] == "auth_failed"


def test_engine_requires_token_and_uses_constant_time_compare(
    tmp_path, monkeypatch
) -> None:
    # 显式 token 先就位，保证模块可导入；随后删除并 reload 验证 fail closed。
    monkeypatch.setenv("HARNESS_ENGINE_TOKEN", TOKEN)
    monkeypatch.setenv("HARNESS_WORKSPACES_ROOT", str(tmp_path))
    monkeypatch.setenv(
        "HARNESS_META_ROOT", str(tmp_path.parent / f".{tmp_path.name}.harness_meta")
    )
    import workspace.engine as engine_mod

    engine_mod = importlib.reload(engine_mod)

    monkeypatch.delenv("HARNESS_ENGINE_TOKEN")
    monkeypatch.delenv("HARNESS_DEV_MODE", raising=False)
    try:
        with pytest.raises(RuntimeError, match="HARNESS_ENGINE_TOKEN"):
            importlib.reload(engine_mod)
    finally:
        # 无论断言是否通过都恢复 token 并重载，避免污染后续测试。
        monkeypatch.setenv("HARNESS_ENGINE_TOKEN", TOKEN)
        monkeypatch.delenv("HARNESS_DEV_MODE", raising=False)
        engine_mod = importlib.reload(engine_mod)

    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)

    compare_calls: list[tuple[object, object]] = []
    real_compare_digest = hmac.compare_digest

    def recording_compare_digest(left, right):
        compare_calls.append((left, right))
        return real_compare_digest(left, right)

    monkeypatch.setattr(engine_mod.hmac, "compare_digest", recording_compare_digest)

    wrong = client.get("/health", headers={"Authorization": "Bearer wrong-token"})
    assert wrong.status_code == 401
    assert wrong.json()["code"] == "auth_failed"

    ok = client.get("/health", headers=_headers())
    assert ok.status_code == 200
    assert compare_calls


def test_branch_route_creates_refs_and_rejects_bad_input(
    tmp_path, monkeypatch
) -> None:
    workspace_root = tmp_path / "ws1"
    workspace_root.mkdir()
    (workspace_root / "file.txt").write_text("one\n", encoding="utf-8")

    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)

    baseline = client.post(
        "/internal/v1/workspaces/ws1/checkpoints",
        json={"step_id": "baseline", "metadata": {}},
        headers=_headers(),
    ).json()["commit_hash"]
    (workspace_root / "file.txt").write_text("two\n", encoding="utf-8")
    head = client.post(
        "/internal/v1/workspaces/ws1/checkpoints",
        json={"step_id": "step-1", "metadata": {}},
        headers=_headers(),
    ).json()["commit_hash"]
    assert baseline != head

    previous = client.post(
        "/internal/v1/workspaces/ws1/branches",
        json={"name": "rewind/run/prev", "commit_hash": baseline},
        headers=_headers(),
    )
    at_head = client.post(
        "/internal/v1/workspaces/ws1/branches",
        json={"name": "rewind/run/head", "commit_hash": head},
        headers=_headers(),
    )

    assert previous.status_code == 200
    assert previous.json() == {
        "branch": "rewind/run/prev",
        "commit_hash": baseline,
    }
    assert at_head.status_code == 200
    assert at_head.json() == {"branch": "rewind/run/head", "commit_hash": head}

    snapshotter = engine_mod._snapshotter("ws1", create=False)
    for branch, expected in (
        ("rewind/run/prev", baseline),
        ("rewind/run/head", head),
    ):
        resolved = snapshotter.git(
            "rev-parse", "--verify", f"refs/heads/{branch}", check=False
        )
        assert resolved.returncode == 0
        assert resolved.stdout.strip() == expected

    duplicate = client.post(
        "/internal/v1/workspaces/ws1/branches",
        json={"name": "rewind/run/prev", "commit_hash": head},
        headers=_headers(),
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "branch_exists"

    retry = client.post(
        "/internal/v1/workspaces/ws1/branches",
        json={"name": "rewind/run/prev", "commit_hash": baseline},
        headers=_headers(),
    )
    assert retry.status_code == 200
    assert retry.json() == {"branch": "rewind/run/prev", "commit_hash": baseline}

    for bad_name in ("bad name", "-oops", "a..b", "a//b", "/leading"):
        rejected = client.post(
            "/internal/v1/workspaces/ws1/branches",
            json={"name": bad_name, "commit_hash": head},
            headers=_headers(),
        )
        assert rejected.status_code == 400, bad_name
        assert rejected.json()["code"] == "branch_failed"

    missing = client.post(
        "/internal/v1/workspaces/ws1/branches",
        json={"name": "rewind/run/missing", "commit_hash": "deadbeef" * 5},
        headers=_headers(),
    )
    assert missing.status_code == 404
    assert missing.json()["code"] == "checkpoint_not_found"


def test_checkpoint_is_idempotent_and_durable(tmp_path, monkeypatch) -> None:
    workspace_root = tmp_path / "ws1"
    workspace_root.mkdir()
    (workspace_root / "file.txt").write_text("hello\n", encoding="utf-8")

    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)
    payload = {"step_id": "step-1", "metadata": {}}
    baseline = client.post(
        "/internal/v1/workspaces/ws1/checkpoints",
        json={"step_id": "baseline", "metadata": {}},
        headers=_headers(),
    )
    (workspace_root / "later.txt").write_text("later\n", encoding="utf-8")
    first = client.post("/internal/v1/workspaces/ws1/checkpoints", json=payload, headers=_headers())
    second = client.post("/internal/v1/workspaces/ws1/checkpoints", json=payload, headers=_headers())

    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    restarted_client = TestClient(engine_mod.app)
    third = restarted_client.post(
        "/internal/v1/workspaces/ws1/checkpoints", json=payload, headers=_headers()
    )

    assert first.status_code == 200
    assert baseline.json()["noop"] is True
    assert first.json()["noop"] is False
    assert second.status_code == 200
    assert second.json()["commit_hash"] == first.json()["commit_hash"]
    assert second.json()["noop"] is True
    assert third.json()["commit_hash"] == first.json()["commit_hash"]
    assert third.json()["noop"] is True


def test_error_envelope_not_found(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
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
    _install_fake(monkeypatch, engine_mod, FakeDocker())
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
    fake = FakeDocker(exec_handler=lambda cmd, env, workdir: ExecResponse(block=True))
    _install_fake(monkeypatch, engine_mod, fake)
    client = TestClient(engine_mod.app)
    created = _create_sandbox(client, "ws1")
    assert created.status_code == 200
    sandbox_id = created.json()["sandbox_id"]
    future, executor = _start_blocking_exec(engine_mod, sandbox_id, fake)
    try:
        response = client.post(
            "/internal/v1/workspaces/ws1/checkpoints",
            json={"step_id": "step-1", "metadata": {}},
            headers=_headers(),
        )
    finally:
        fake.release_all()
        future.result(timeout=10)
        executor.shutdown(wait=True)
    assert response.status_code == 409
    assert response.json()["code"] == "workspace_busy"
    assert response.json()["retryable"] is True


def test_files_batch_is_allowed_while_exec_holds_shared_lease(
    tmp_path, monkeypatch
) -> None:
    """Edge sync must not wait for a long-running tool exec.

    Exec and sync writes are both workspace readers; checkpoints, rollback and
    delete stay exclusive (the test above still requires 409 for a
    checkpoint).  Without this split, a 500ms sync budget can never hold while
    the runtime is inside a ``sleep`` tool.
    """
    workspace_root = tmp_path / "ws1"
    workspace_root.mkdir()
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    fake = FakeDocker(exec_handler=lambda cmd, env, workdir: ExecResponse(block=True))
    _install_fake(monkeypatch, engine_mod, fake)
    client = TestClient(engine_mod.app)
    sandbox_id = _create_sandbox(client, "ws1").json()["sandbox_id"]
    future, executor = _start_blocking_exec(engine_mod, sandbox_id, fake)
    try:
        response = client.post(
            "/internal/v1/workspaces/ws1/files/batch",
            json={
                "batch_id": "sync-during-exec",
                "ops": [
                    {
                        "op": "UPSERT",
                        "path": "synced.txt",
                        "sha256": hashlib.sha256(b"edge\n").hexdigest(),
                        "patch_or_content": {
                            "kind": "full",
                            "data_b64": _b64(b"edge\n"),
                        },
                    }
                ],
            },
            headers=_headers(),
        )
    finally:
        fake.release_all()
        future.result(timeout=10)
        executor.shutdown(wait=True)
    assert response.status_code == 200, response.text
    assert response.json()["applied"] == 1
    assert (workspace_root / "synced.txt").read_bytes() == b"edge\n"


def test_concurrent_files_batches_with_same_base_are_serialized(
    tmp_path, monkeypatch
) -> None:
    """Two sync writers must not both pass the same base_sha256 check.

    The workspace lease is shared with exec, so files/batch needs its own
    per-workspace batch mutex around the optimistic check-and-write.
    """
    workspace_root = tmp_path / "ws1"
    workspace_root.mkdir()
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    base = b"base\n"
    (workspace_root / "file.txt").write_bytes(base)
    base_sha = hashlib.sha256(base).hexdigest()
    barrier = threading.Barrier(2)

    def worker(content: bytes, batch_id: str):
        barrier.wait()
        return engine_mod.files_batch(
            "ws1",
            engine_mod.FileBatchBody(
                batch_id=batch_id,
                ops=[
                    engine_mod.FileOpBody(
                        op="UPSERT",
                        path="file.txt",
                        sha256=hashlib.sha256(content).hexdigest(),
                        base_sha256=base_sha,
                        patch_or_content={
                            "kind": "full",
                            "data_b64": _b64(content),
                        },
                    )
                ],
            ),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [
            future.result()
            for future in (
                pool.submit(worker, b"one\n", "batch-one"),
                pool.submit(worker, b"two\n", "batch-two"),
            )
        ]

    applied = [result for result in results if result["applied"] == 1]
    conflicted = [result for result in results if result["conflicts"]]
    assert len(applied) == 1
    assert len(conflicted) == 1
    assert conflicted[0]["conflicts"][0]["base_sha256"] == base_sha


def test_rollback_kills_active_exec_and_resets(tmp_path, monkeypatch) -> None:
    workspace_root = tmp_path / "ws1"
    workspace_root.mkdir()
    (workspace_root / "a.txt").write_text("one\n", encoding="utf-8")
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    fake = FakeDocker(exec_handler=lambda cmd, env, workdir: ExecResponse(block=True))
    _install_fake(monkeypatch, engine_mod, fake)
    client = TestClient(engine_mod.app)
    step_one = client.post(
        "/internal/v1/workspaces/ws1/checkpoints",
        json={"step_id": "step-1", "metadata": {}},
        headers=_headers(),
    ).json()
    (workspace_root / "b.txt").write_text("two\n", encoding="utf-8")
    step_two = client.post(
        "/internal/v1/workspaces/ws1/checkpoints",
        json={"step_id": "step-2", "metadata": {}},
        headers=_headers(),
    ).json()
    assert step_one["commit_hash"] != step_two["commit_hash"]
    created = _create_sandbox(client, "ws1")
    sandbox_id = created.json()["sandbox_id"]
    future, executor = _start_blocking_exec(engine_mod, sandbox_id, fake)
    try:
        response = client.post(
            "/internal/v1/workspaces/ws1/rollback",
            json={"step_id": "step-1"},
            headers=_headers(),
        )
    finally:
        fake.release_all()
        future.result(timeout=10)
        executor.shutdown(wait=True)

    assert response.status_code == 200
    assert response.json()["rolled_back"] is True
    assert response.json()["commit_hash"] == step_one["commit_hash"]
    assert (workspace_root / "a.txt").read_text() == "one\n"
    assert not (workspace_root / "b.txt").exists()


def test_rollback_unknown_step_does_not_kill_active_exec(tmp_path, monkeypatch) -> None:
    workspace_root = tmp_path / "ws1"
    workspace_root.mkdir()
    (workspace_root / "a.txt").write_text("one\n", encoding="utf-8")
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    fake = FakeDocker(exec_handler=lambda cmd, env, workdir: ExecResponse(block=True))
    _install_fake(monkeypatch, engine_mod, fake)
    client = TestClient(engine_mod.app)
    client.post(
        "/internal/v1/workspaces/ws1/checkpoints",
        json={"step_id": "step-1", "metadata": {}},
        headers=_headers(),
    )
    created = _create_sandbox(client, "ws1")
    sandbox_id = created.json()["sandbox_id"]
    future, executor = _start_blocking_exec(engine_mod, sandbox_id, fake)
    try:
        response = client.post(
            "/internal/v1/workspaces/ws1/rollback",
            json={"step_id": "missing-step"},
            headers=_headers(),
        )
        still_running = not future.done()
        kills = list(fake.kills)
    finally:
        fake.release_all()
        future.result(timeout=10)
        executor.shutdown(wait=True)

    assert response.status_code == 404
    assert response.json()["code"] == "checkpoint_not_found"
    assert still_running is True
    assert kills == []


def test_sandbox_lifecycle_routes(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    fake = _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)

    created = _create_sandbox(client, "ws1")
    assert created.status_code == 200
    assert created.json()["status"] == "running"
    sandbox_id = created.json()["sandbox_id"]

    executed = client.post(
        f"/internal/v1/sandboxes/{sandbox_id}/exec",
        json={"cmd": ["true"], "timeout_sec": 5},
        headers=_headers(),
    )
    assert executed.status_code == 200
    assert executed.json()["exit_code"] == 0

    killed = client.post(
        f"/internal/v1/sandboxes/{sandbox_id}/kill_pgid", json={}, headers=_headers()
    )
    assert killed.status_code == 200
    assert killed.json() == {"killed": False, "pgid": None}

    removed = client.delete(f"/internal/v1/sandboxes/{sandbox_id}", headers=_headers())
    assert removed.status_code == 200
    assert removed.json() == {"removed": True}
    again = client.delete(f"/internal/v1/sandboxes/{sandbox_id}", headers=_headers())
    assert again.status_code == 204
    assert fake.containers.get(created.json()["container_id"]).status == "removed"


def test_checkpoint_rollback_and_diff_routes(tmp_path, monkeypatch) -> None:
    workspace_root = tmp_path / "ws1"
    workspace_root.mkdir()
    (workspace_root / "a.txt").write_text("one\n", encoding="utf-8")
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)
    step_one = client.post(
        "/internal/v1/workspaces/ws1/checkpoints",
        json={"step_id": "step-1", "metadata": {}},
        headers=_headers(),
    ).json()
    (workspace_root / "a.txt").write_text("two\n", encoding="utf-8")
    step_two = client.post(
        "/internal/v1/workspaces/ws1/checkpoints",
        json={"step_id": "step-2", "metadata": {}},
        headers=_headers(),
    ).json()

    diff = client.get(
        "/internal/v1/workspaces/ws1/diff",
        params={"from_hash": step_one["commit_hash"], "to_hash": step_two["commit_hash"]},
        headers=_headers(),
    )
    show = client.get(
        "/internal/v1/workspaces/ws1/diff",
        params={"from_hash": "", "to_hash": step_two["commit_hash"]},
        headers=_headers(),
    )
    rolled = client.post(
        "/internal/v1/workspaces/ws1/rollback",
        json={"step_id": "step-1"},
        headers=_headers(),
    )
    missing = client.get(
        "/internal/v1/workspaces/absent/diff",
        params={"to_hash": step_two["commit_hash"]},
        headers=_headers(),
    )
    invalid = client.get(
        "/internal/v1/workspaces/ws1/diff",
        params={"from_hash": "not-a-hash", "to_hash": step_two["commit_hash"]},
        headers=_headers(),
    )

    assert diff.status_code == 200
    assert "-one" in diff.json()["diff"] and "+two" in diff.json()["diff"]
    assert show.status_code == 200
    assert "-one" in show.json()["diff"] and "+two" in show.json()["diff"]
    assert rolled.status_code == 200
    assert rolled.json()["commit_hash"] == step_one["commit_hash"]
    assert (workspace_root / "a.txt").read_text() == "one\n"
    assert missing.status_code == 404
    assert missing.json()["code"] == "workspace_not_found"
    assert invalid.status_code == 400
    assert invalid.json()["code"] == "invalid_argument"


def test_files_batch_route_is_durable_and_rejects_reserved_paths(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)
    body = {
        "batch_id": "batch-1",
        "ops": [
            {
                "op": "UPSERT",
                "path": "src/app.py",
                "patch_or_content": {"kind": "full", "data_b64": _b64(b"print('hi')\n")},
            }
        ],
    }

    first = client.post("/internal/v1/workspaces/ws1/files/batch", json=body, headers=_headers())
    assert first.status_code == 200
    assert first.json()["applied"] == 1
    target = tmp_path / "ws1" / "src" / "app.py"
    assert target.read_text() == "print('hi')\n"

    target.unlink()
    replay = client.post("/internal/v1/workspaces/ws1/files/batch", json=body, headers=_headers())
    assert replay.json() == first.json()
    assert not target.exists()

    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    restarted = TestClient(engine_mod.app)
    after_restart = restarted.post(
        "/internal/v1/workspaces/ws1/files/batch", json=body, headers=_headers()
    )
    assert after_restart.json() == first.json()

    for reserved in (".harness_git/hooks/pre-commit", ".git/config"):
        response = restarted.post(
            "/internal/v1/workspaces/ws1/files/batch",
            json={
                "batch_id": f"reserved-{reserved}",
                "ops": [
                    {
                        "op": "UPSERT",
                        "path": reserved,
                        "patch_or_content": {"kind": "full", "data_b64": _b64(b"x")},
                    }
                ],
            },
            headers=_headers(),
        )
        assert response.status_code == 400
        assert response.json()["code"] == "path_escape"
        assert not (tmp_path / "ws1" / reserved).exists()


def test_files_batch_failed_result_is_replayed_after_restart(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)
    body = {
        "batch_id": "broken-batch",
        "ops": [
            {
                "op": "UPSERT",
                "path": "broken.txt",
                "patch_or_content": {"kind": "full", "data_b64": "not-base64!!"},
            }
        ],
    }

    first = client.post("/internal/v1/workspaces/ws1/files/batch", json=body, headers=_headers())
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    restarted = TestClient(engine_mod.app)
    second = restarted.post(
        "/internal/v1/workspaces/ws1/files/batch", json=body, headers=_headers()
    )

    assert first.status_code == 200
    assert first.json()["applied"] == 0
    assert len(first.json()["failed"]) == 1
    assert second.json() == first.json()


def test_delete_is_rejected_while_exec_holds_lease(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    fake = FakeDocker(exec_handler=lambda cmd, env, workdir: ExecResponse(block=True))
    _install_fake(monkeypatch, engine_mod, fake)
    client = TestClient(engine_mod.app)
    sandbox_id = _create_sandbox(client, "ws1").json()["sandbox_id"]
    future, executor = _start_blocking_exec(engine_mod, sandbox_id, fake)
    try:
        response = client.delete(
            f"/internal/v1/sandboxes/{sandbox_id}",
            params={"remove_volume": "true"},
            headers=_headers(),
        )
    finally:
        fake.release_all()
        future.result(timeout=10)
        executor.shutdown(wait=True)
    assert response.status_code == 409
    assert response.json()["code"] == "workspace_busy"


def test_delete_with_another_active_sandbox_is_rejected(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)
    first = _create_sandbox(client, "ws1").json()
    second = _create_sandbox(client, "ws1").json()

    response = client.delete(
        f"/internal/v1/sandboxes/{first['sandbox_id']}",
        params={"remove_volume": "true"},
        headers=_headers(),
    )

    assert response.status_code == 409
    assert response.json()["code"] == "workspace_busy"
    assert (await_sandbox_count(engine_mod)) == 2
    assert second["sandbox_id"]


def await_sandbox_count(engine_mod) -> int:
    import asyncio

    return len(asyncio.run(engine_mod.manager().list_active()))


def test_create_rejects_unmounted_volume(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)

    response = _create_sandbox(client, "ws1", volume_name="not_mounted")

    assert response.status_code == 500
    assert response.json()["code"] == "sandbox_create_failed"
    assert response.json()["detail"]["reason"] == "volume_not_mounted"


def test_start_failure_removes_container(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    fake = _install_fake(monkeypatch, engine_mod, FakeDocker())
    fake.fail_next_start = True
    client = TestClient(engine_mod.app)

    response = _create_sandbox(client, "ws1")

    assert response.status_code == 500
    assert response.json()["code"] == "sandbox_start_failed"
    assert all(container.status == "removed" for container in fake.containers.items.values())
    assert await_sandbox_count(engine_mod) == 0


def test_health_route_requires_token(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)

    assert client.get("/health").status_code == 401
    response = client.get("/health", headers=_headers())
    assert response.status_code == 200
    assert {"status", "docker"} <= set(response.json())


def test_swarm_merge_route(tmp_path, monkeypatch) -> None:
    workspace_root = tmp_path / "ws1"
    workspace_root.mkdir()
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    snapshotter = engine_mod.WorkspaceSnapshotter(workspace_root, metadata_root=engine_mod.META_ROOT)
    snapshotter.init()
    (workspace_root / "app.py").write_text("v1\n")
    snapshotter.create_checkpoint("base")
    coordinator = engine_mod.SwarmWorkspaceCoordinator(
        snapshotter, workspace_root, workspaces_root=engine_mod.ROOT
    )
    created = coordinator.create_agent_workspace("a")
    (Path(created.worktree_path) / "app.py").write_text("v2\n")
    client = TestClient(engine_mod.app)

    response = client.post(
        "/internal/v1/workspaces/ws1/swarm/merge",
        json={"agent_id": "a"},
        headers=_headers(),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "merged"
    assert (workspace_root / "app.py").read_text() == "v2\n"


def test_swarm_agent_routes_create_list_conflict_and_validation(
    tmp_path, monkeypatch
) -> None:
    workspace_root = tmp_path / "ws1"
    workspace_root.mkdir()
    (workspace_root / "app.py").write_text("v1\n", encoding="utf-8")
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)

    baseline = client.post(
        "/internal/v1/workspaces/ws1/checkpoints",
        json={"step_id": "baseline", "metadata": {}},
        headers=_headers(),
    ).json()["commit_hash"]

    created = client.post(
        "/internal/v1/workspaces/ws1/swarm/agents",
        json={"agent_id": "a"},
        headers=_headers(),
    )

    assert created.status_code == 200, created.text
    body = created.json()
    assert body["agent_id"] == "a"
    assert body["branch"] == "agent/a"
    assert body["base_hash"] == baseline
    worktree = Path(body["worktree_path"])
    expected_root = tmp_path / ".harness_worktrees" / "ws1"
    assert worktree.resolve() == (expected_root / "agent-a").resolve()
    assert worktree.is_dir()
    ref = engine_mod._snapshotter("ws1", create=False).git(
        "rev-parse", "--verify", "refs/heads/agent/a", check=False
    )
    assert ref.returncode == 0
    assert ref.stdout.strip() == baseline

    duplicate = client.post(
        "/internal/v1/workspaces/ws1/swarm/agents",
        json={"agent_id": "a"},
        headers=_headers(),
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "branch_exists"

    invalid = client.post(
        "/internal/v1/workspaces/ws1/swarm/agents",
        json={"agent_id": "bad id"},
        headers=_headers(),
    )
    assert invalid.status_code == 422
    assert invalid.json()["code"] == "invalid_argument"

    unknown_base = client.post(
        "/internal/v1/workspaces/ws1/swarm/agents",
        json={"agent_id": "b", "base_branch": "does-not-exist"},
        headers=_headers(),
    )
    assert unknown_base.status_code == 404
    assert unknown_base.json()["code"] == "checkpoint_not_found"

    listed = client.get(
        "/internal/v1/workspaces/ws1/swarm/agents", headers=_headers()
    )

    assert listed.status_code == 200
    agents = listed.json()["agents"]
    assert [agent["agent_id"] for agent in agents] == ["a"]
    assert agents[0]["branch"] == "agent/a"
    assert agents[0]["head_hash"] == baseline
    assert Path(agents[0]["worktree_path"]).resolve() == worktree.resolve()


def test_swarm_agent_list_missing_workspace_is_empty(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)

    response = client.get(
        "/internal/v1/workspaces/missing/swarm/agents", headers=_headers()
    )

    assert response.status_code == 200
    assert response.json() == {"agents": []}
    assert not (tmp_path / "missing").exists()


def _symlinked_workspace(tmp_path: Path) -> Path:
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep\n", encoding="utf-8")
    _make_link(tmp_path / "ws1", outside)
    return outside


def test_symlinked_workspace_root_is_rejected_on_all_path_routes(tmp_path, monkeypatch) -> None:
    outside = _symlinked_workspace(tmp_path)
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)
    body = {
        "batch_id": "symlink",
        "ops": [{"op": "DELETE", "path": "keep.txt"}],
    }

    responses = [
        _create_sandbox(client, "ws1"),
        client.post(
            "/internal/v1/workspaces/ws1/checkpoints",
            json={"step_id": "s", "metadata": {}},
            headers=_headers(),
        ),
        client.post(
            "/internal/v1/workspaces/ws1/rollback", json={"step_id": "s"}, headers=_headers()
        ),
        client.get(
            "/internal/v1/workspaces/ws1/diff",
            params={"to_hash": "deadbeef" * 5},
            headers=_headers(),
        ),
        client.post("/internal/v1/workspaces/ws1/files/batch", json=body, headers=_headers()),
    ]

    for response in responses:
        assert response.status_code == 400, response.text
        assert response.json()["code"] == "path_escape"
    assert (outside / "keep.txt").read_text() == "keep\n"


def test_symlink_inside_workspace_is_rejected(tmp_path, monkeypatch) -> None:
    workspace_root = tmp_path / "ws1"
    workspace_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret\n", encoding="utf-8")
    _make_link(workspace_root / "link", outside)
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)
    body = {
        "batch_id": "inside-symlink",
        "ops": [
            {
                "op": "UPSERT",
                "path": "link/evil.txt",
                "patch_or_content": {"kind": "full", "data_b64": _b64(b"evil\n")},
            }
        ],
    }

    response = client.post("/internal/v1/workspaces/ws1/files/batch", json=body, headers=_headers())

    assert response.status_code == 400
    assert response.json()["code"] == "path_escape"
    assert not (outside / "evil.txt").exists()


def test_removal_does_not_follow_symlinked_workspace(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)
    sandbox_id = _create_sandbox(client, "ws1").json()["sandbox_id"]
    outside = tmp_path.parent / f"{tmp_path.name}-removal-outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep\n", encoding="utf-8")
    shutil.rmtree(tmp_path / "ws1")
    _make_link(tmp_path / "ws1", outside)

    response = client.delete(
        f"/internal/v1/sandboxes/{sandbox_id}",
        params={"remove_volume": "true"},
        headers=_headers(),
    )

    assert response.status_code == 400
    assert response.json()["code"] == "path_escape"
    assert (outside / "keep.txt").read_text() == "keep\n"


def test_lifespan_schedules_and_cancels_reclaim_task(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    monkeypatch.setattr(engine_mod, "_RECLAIM_INTERVAL_SEC", 3600.0)

    with TestClient(engine_mod.app) as client:
        assert client.get("/health", headers=_headers()).status_code == 200
        task = engine_mod.app.state.reclaim_task
        assert task is not None and not task.done()

    assert engine_mod.app.state.last_reclaim_task.cancelled() is True


def test_delete_of_externally_removed_container_is_idempotent(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    fake = _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)
    sandbox_id = _create_sandbox(client, "ws1").json()["sandbox_id"]
    fake.containers.items.clear()

    response = client.delete(f"/internal/v1/sandboxes/{sandbox_id}", headers=_headers())

    assert response.status_code == 204


def test_files_batch_conflict_is_durable(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)
    target = tmp_path / "ws1" / "conflict.txt"
    target.parent.mkdir(parents=True)
    target.write_text("current\n", encoding="utf-8")
    body = {
        "batch_id": "conflict-batch",
        "ops": [
            {
                "op": "UPSERT",
                "path": "conflict.txt",
                "base_sha256": "0" * 64,
                "patch_or_content": {"kind": "full", "data_b64": _b64(b"next\n")},
            }
        ],
    }

    first = client.post("/internal/v1/workspaces/ws1/files/batch", json=body, headers=_headers())
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    restarted = TestClient(engine_mod.app)
    second = restarted.post(
        "/internal/v1/workspaces/ws1/files/batch", json=body, headers=_headers()
    )

    assert first.json()["applied"] == 0
    assert first.json()["conflicts"][0]["path"] == "conflict.txt"
    assert second.json() == first.json()
    assert target.read_text(encoding="utf-8") == "current\n"


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not enforced on Windows")
def test_files_batch_preserves_executable_mode(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)
    target = tmp_path / "ws1" / "run.sh"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\necho old\n", encoding="utf-8")
    os.chmod(target, 0o755)

    response = client.post(
        "/internal/v1/workspaces/ws1/files/batch",
        json={
            "batch_id": "mode-batch",
            "ops": [
                {
                    "op": "UPSERT",
                    "path": "run.sh",
                    "base_sha256": hashlib.sha256(b"#!/bin/sh\necho old\n").hexdigest(),
                    "patch_or_content": {"kind": "full", "data_b64": _b64(b"#!/bin/sh\necho new\n")},
                }
            ],
        },
        headers=_headers(),
    )

    assert response.status_code == 200
    assert response.json()["applied"] == 1
    assert (target.stat().st_mode & 0o777) == 0o755
    assert target.read_text(encoding="utf-8") == "#!/bin/sh\necho new\n"


def test_read_file_returns_raw_bytes(tmp_path, monkeypatch) -> None:
    payload = b"\x00binary\xff\n"
    target = tmp_path / "ws1" / "nested" / "blob.bin"
    target.parent.mkdir(parents=True)
    target.write_bytes(payload)
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)

    response = client.get(
        "/internal/v1/workspaces/ws1/files",
        params={"path": "nested/blob.bin"},
        headers=_headers(),
    )

    assert response.status_code == 200
    assert response.content == payload
    assert response.headers["content-type"] == "application/octet-stream"


def test_read_file_requires_bearer(tmp_path, monkeypatch) -> None:
    target = tmp_path / "ws1" / "a.py"
    target.parent.mkdir(parents=True)
    target.write_text("print(1)\n", encoding="utf-8")
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)

    response = client.get(
        "/internal/v1/workspaces/ws1/files", params={"path": "a.py"}
    )

    assert response.status_code == 401
    assert response.json()["code"] == "auth_failed"


def test_read_file_missing_is_file_not_found(tmp_path, monkeypatch) -> None:
    (tmp_path / "ws1").mkdir()
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)

    response = client.get(
        "/internal/v1/workspaces/ws1/files",
        params={"path": "missing.py"},
        headers=_headers(),
    )

    assert response.status_code == 404
    assert response.json()["code"] == "file_not_found"


def test_read_file_unknown_workspace_does_not_create_it(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)

    response = client.get(
        "/internal/v1/workspaces/absent/files",
        params={"path": "a.py"},
        headers=_headers(),
    )

    assert response.status_code == 404
    assert response.json()["code"] == "workspace_not_found"
    assert not (tmp_path / "absent").exists()


@pytest.mark.parametrize(
    "bad_path",
    [
        "../../etc/passwd",
        "/etc/passwd",
        "C:/windows/win.ini",
        "dir\\a.py",
        "a\x00.py",
        ".git/config",
        ".harness_git/hooks/pre-commit",
    ],
)
def test_read_file_rejects_escape_and_reserved_paths(
    tmp_path, monkeypatch, bad_path: str
) -> None:
    (tmp_path / "ws1").mkdir()
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)

    response = client.get(
        "/internal/v1/workspaces/ws1/files",
        params={"path": bad_path},
        headers=_headers(),
    )

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "path_escape"


def test_read_file_does_not_follow_symlink(tmp_path, monkeypatch) -> None:
    workspace = tmp_path / "ws1"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret\n")
    try:
        os.symlink(outside, workspace / "link.txt")
    except (OSError, NotImplementedError):
        pytest.skip("host cannot create a file symlink")
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)

    response = client.get(
        "/internal/v1/workspaces/ws1/files",
        params={"path": "link.txt"},
        headers=_headers(),
    )

    assert response.status_code == 400
    assert response.json()["code"] == "path_escape"

def test_files_batch_absent_base_is_create_only(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)
    target = tmp_path / "ws1" / "a.py"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"current\n")

    response = client.post(
        "/internal/v1/workspaces/ws1/files/batch",
        json={
            "batch_id": "create-only",
            "ops": [
                {
                    "op": "UPSERT",
                    "path": "a.py",
                    "patch_or_content": {
                        "kind": "full",
                        "data_b64": _b64(b"replacement\n"),
                    },
                }
            ],
        },
        headers=_headers(),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["applied"] == 0
    assert body["conflicts"][0]["actual_sha256"] == hashlib.sha256(
        b"current\n"
    ).hexdigest()
    assert target.read_bytes() == b"current\n"


def test_files_batch_absent_base_delete_existing_is_conflict(
    tmp_path, monkeypatch
) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)
    target = tmp_path / "ws1" / "a.py"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"keep\n")

    response = client.post(
        "/internal/v1/workspaces/ws1/files/batch",
        json={
            "batch_id": "absent-only-delete",
            "ops": [{"op": "DELETE", "path": "a.py"}],
        },
        headers=_headers(),
    )

    assert response.status_code == 200
    assert response.json()["applied"] == 0
    assert response.json()["conflicts"]
    assert target.read_bytes() == b"keep\n"


def test_files_batch_absent_base_create_succeeds(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)
    (tmp_path / "ws1").mkdir()

    response = client.post(
        "/internal/v1/workspaces/ws1/files/batch",
        json={
            "batch_id": "create-new",
            "ops": [
                {
                    "op": "UPSERT",
                    "path": "fresh.py",
                    "patch_or_content": {
                        "kind": "full",
                        "data_b64": _b64(b"new\n"),
                    },
                }
            ],
        },
        headers=_headers(),
    )

    assert response.status_code == 200
    assert response.json()["applied"] == 1
    assert response.json()["conflicts"] == []
    assert (tmp_path / "ws1" / "fresh.py").read_bytes() == b"new\n"


def test_read_file_lists_workspace(tmp_path, monkeypatch) -> None:
    payload = b"hello\n"
    target = tmp_path / "ws1" / "src" / "a.py"
    target.parent.mkdir(parents=True)
    target.write_bytes(payload)
    (tmp_path / "ws1" / ".git").mkdir()
    (tmp_path / "ws1" / ".git" / "config").write_text("hidden", encoding="utf-8")
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)

    response = client.get(
        "/internal/v1/workspaces/ws1/files", headers=_headers()
    )

    assert response.status_code == 200
    files = response.json()["files"]
    assert files == [
        {
            "path": "src/a.py",
            "sha256": hashlib.sha256(payload).hexdigest(),
            "size": len(payload),
            "mode": files[0]["mode"],
        }
    ]


def test_workspace_head_route(tmp_path, monkeypatch) -> None:
    workspace_root = tmp_path / "ws1"
    workspace_root.mkdir()
    (workspace_root / "a.txt").write_text("one\n", encoding="utf-8")
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)

    response = client.get(
        "/internal/v1/workspaces/ws1/head", headers=_headers()
    )
    missing = client.get(
        "/internal/v1/workspaces/absent/head", headers=_headers()
    )

    assert response.status_code == 200
    assert len(response.json()["commit_hash"]) == 40
    assert missing.status_code == 404
    assert missing.json()["code"] == "workspace_not_found"


def test_workspace_checkpoints_route_lists_checkpoints(
    tmp_path, monkeypatch
) -> None:
    workspace_root = tmp_path / "ws1"
    workspace_root.mkdir()
    (workspace_root / "a.txt").write_text("zero\n", encoding="utf-8")
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)

    client.post(
        "/internal/v1/workspaces/ws1/checkpoints",
        json={"step_id": "baseline", "metadata": {}},
        headers=_headers(),
    )
    (workspace_root / "a.txt").write_text("one\n", encoding="utf-8")
    first = client.post(
        "/internal/v1/workspaces/ws1/checkpoints",
        json={"step_id": "step-1", "metadata": {}},
        headers=_headers(),
    ).json()
    (workspace_root / "a.txt").write_text("two\n", encoding="utf-8")
    second = client.post(
        "/internal/v1/workspaces/ws1/checkpoints",
        json={"step_id": "step-2", "metadata": {}},
        headers=_headers(),
    ).json()

    response = client.get(
        "/internal/v1/workspaces/ws1/checkpoints", headers=_headers()
    )
    missing = client.get(
        "/internal/v1/workspaces/absent/checkpoints", headers=_headers()
    )

    assert response.status_code == 200
    checkpoints = response.json()["checkpoints"]
    by_step = {item["step_id"]: item for item in checkpoints}
    assert set(by_step) == {"step-1", "step-2"}
    assert by_step["step-1"]["commit_hash"] == first["commit_hash"]
    assert by_step["step-2"]["commit_hash"] == second["commit_hash"]
    assert missing.status_code == 404
    assert missing.json()["code"] == "workspace_not_found"


def test_rollback_commit_route(tmp_path, monkeypatch) -> None:
    workspace_root = tmp_path / "ws1"
    workspace_root.mkdir()
    (workspace_root / "a.txt").write_text("one\n", encoding="utf-8")
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)

    head = client.get(
        "/internal/v1/workspaces/ws1/head", headers=_headers()
    ).json()["commit_hash"]
    (workspace_root / "a.txt").write_text("two\n", encoding="utf-8")

    rolled = client.post(
        "/internal/v1/workspaces/ws1/rollback_commit",
        json={"commit_hash": head},
        headers=_headers(),
    )
    bad = client.post(
        "/internal/v1/workspaces/ws1/rollback_commit",
        json={"commit_hash": "not-a-hash"},
        headers=_headers(),
    )
    missing = client.post(
        "/internal/v1/workspaces/absent/rollback_commit",
        json={"commit_hash": head},
        headers=_headers(),
    )

    assert rolled.status_code == 200
    assert rolled.json() == {"rolled_back": True, "commit_hash": head}
    assert (workspace_root / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert bad.status_code == 400
    assert bad.json()["code"] == "invalid_argument"
    assert missing.status_code == 404
    assert missing.json()["code"] == "workspace_not_found"


def test_files_batch_cache_key_includes_ops_digest(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)
    first_body = {
        "batch_id": "same-id",
        "ops": [
            {
                "op": "UPSERT",
                "path": "digest.txt",
                "patch_or_content": {"kind": "full", "data_b64": _b64(b"one\n")},
            }
        ],
    }
    second_body = {
        "batch_id": "same-id",
        "ops": [
            {
                "op": "UPSERT",
                "path": "digest.txt",
                "base_sha256": hashlib.sha256(b"one\n").hexdigest(),
                "patch_or_content": {"kind": "full", "data_b64": _b64(b"two\n")},
            }
        ],
    }
    first = client.post(
        "/internal/v1/workspaces/ws1/files/batch", json=first_body, headers=_headers()
    )
    second = client.post(
        "/internal/v1/workspaces/ws1/files/batch", json=second_body, headers=_headers()
    )
    target = tmp_path / "ws1" / "digest.txt"

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["applied"] == 1
    assert second.json()["applied"] == 1
    assert target.read_text(encoding="utf-8") == "two\n"


def test_files_batch_preflight_prevents_partial_apply(tmp_path, monkeypatch) -> None:
    engine_mod = _reload_engine(monkeypatch, tmp_path)
    _install_fake(monkeypatch, engine_mod, FakeDocker())
    client = TestClient(engine_mod.app)
    body = {
        "batch_id": "partial",
        "ops": [
            {
                "op": "UPSERT",
                "path": "good.txt",
                "patch_or_content": {"kind": "full", "data_b64": _b64(b"good\n")},
            },
            {
                "op": "UPSERT",
                "path": "bad.txt",
                "patch_or_content": {"kind": "full", "data_b64": "not-base64!!"},
            },
        ],
    }
    response = client.post(
        "/internal/v1/workspaces/ws1/files/batch", json=body, headers=_headers()
    )

    assert response.status_code == 200
    assert response.json()["applied"] == 0
    assert len(response.json()["failed"]) == 1
    assert response.json()["failed"][0]["path"] == "bad.txt"
    assert not (tmp_path / "ws1" / "good.txt").exists()
