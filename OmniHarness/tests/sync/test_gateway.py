"""Gateway behavior: single writer, ACKs, idempotency and the FastAPI surface."""

from __future__ import annotations

import base64
import hashlib
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from proto import validate_message
from workspace.models import FileBatchResult, HarnessError
from workspace.sync_server import SyncGateway, create_app
from workspace.sync_store import SyncStore

WORKSPACE = "ws1"
CONTENT = b"print('hello')\n"
CONTENT_SHA = hashlib.sha256(CONTENT).hexdigest()
TIMESTAMP = "2026-12-04T00:00:00Z"


class FakeEngine:
    """Boundary fake for the external workspace-engine HTTP API."""

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.batches: dict[str, list[dict]] = {}
        self.revision = 0
        self.calls = 0
        self.checkpoints: list[str] = []
        self.files = dict(files or {})

    async def apply_file_batch(
        self, workspace_id: str, batch_id: str, ops: list[dict]
    ) -> FileBatchResult:
        self.calls += 1
        if batch_id in self.batches:
            return FileBatchResult(
                applied=len(self.batches[batch_id]),
                revision=self.revision,
            )
        self.batches[batch_id] = ops
        self.revision += 1
        return FileBatchResult(applied=len(ops), revision=self.revision)

    async def read_file(self, workspace_id: str, rel_path: str) -> bytes:
        return self.files.get(rel_path, b"")

    async def create_checkpoint(self, workspace_id: str, step_id: str) -> str:
        self.checkpoints.append(step_id)
        return "commit"


@pytest.fixture
def store(tmp_path: Path) -> SyncStore:
    value = SyncStore(tmp_path / "sync.db")
    yield value
    value.close()


def upsert_message(
    *,
    workspace_id: str = WORKSPACE,
    path: str = "src/a.py",
    content: bytes = CONTENT,
    sha256: str | None = None,
    msg_id: str | None = None,
    event_id: str | None = None,
    base_sha256: str | None = None,
    timestamp: str = TIMESTAMP,
) -> dict:
    digest = hashlib.sha256(content).hexdigest()
    return {
        "msg_id": msg_id or str(uuid.uuid4()),
        "event_id": event_id or str(uuid.uuid4()),
        "workspace_id": workspace_id,
        "device_id": "dev1",
        "revision": 0,
        "operation": "UPSERT",
        "path": path,
        "sha256": sha256 if sha256 is not None else digest,
        "base_sha256": base_sha256,
        "patch_or_content": {
            "kind": "full",
            "sha256": digest,
            "data_b64": base64.b64encode(content).decode("ascii"),
        },
        "timestamp": timestamp,
    }


@pytest.mark.asyncio
async def test_gateway_delegates_write_to_engine(store: SyncStore) -> None:
    engine = FakeEngine()
    gateway = SyncGateway(store, engine)
    msg = upsert_message()

    ack = await gateway.handle_message(WORKSPACE, msg)

    assert ack["operation"] == "SYNC_ACK"
    assert ack["ack_msg_id"] == msg["msg_id"]
    assert ack["applied_revision"] == 1
    assert ack["revision"] == 1
    assert ack["needs_full"] is False
    assert engine.calls == 1
    assert len(engine.batches) == 1
    assert engine.batches[msg["msg_id"]][0]["path"] == "src/a.py"
    assert engine.batches[msg["msg_id"]][0]["sha256"] == CONTENT_SHA
    assert store.get_revision(WORKSPACE) == 1
    assert store.get_applied_revision(msg["event_id"]) == 1
    validate_message(ack)

    # Replaying the same msg_id/event_id must not apply again and must return
    # the same authoritative revision.
    replay = await gateway.handle_message(WORKSPACE, msg)
    assert replay["applied_revision"] == 1
    assert replay["ack_msg_id"] == msg["msg_id"]
    assert engine.calls == 1
    assert len(engine.batches) == 1


@pytest.mark.asyncio
async def test_gateway_checkpoint_on_sync_delegates_to_engine(store: SyncStore) -> None:
    engine = FakeEngine()
    gateway = SyncGateway(store, engine, checkpoint_on_sync=True)
    msg = upsert_message()

    await gateway.handle_message(WORKSPACE, msg)

    assert engine.checkpoints == [f"sync-{msg['msg_id']}"]


@pytest.mark.asyncio
async def test_gateway_rejects_invalid_envelope(store: SyncStore) -> None:
    engine = FakeEngine()
    gateway = SyncGateway(store, engine)
    msg = upsert_message()
    del msg["msg_id"]

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, msg)

    assert excinfo.value.code == "sync_protocol_invalid"
    assert engine.calls == 0


@pytest.mark.asyncio
async def test_gateway_rejects_workspace_mismatch(store: SyncStore) -> None:
    engine = FakeEngine()
    gateway = SyncGateway(store, engine)

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message("other-ws", upsert_message())

    assert excinfo.value.code == "sync_protocol_invalid"
    assert engine.calls == 0


@pytest.mark.asyncio
async def test_gateway_sha256_mismatch_rejected(store: SyncStore) -> None:
    engine = FakeEngine()
    gateway = SyncGateway(store, engine)
    msg = upsert_message(sha256="0" * 64)

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, msg)

    assert excinfo.value.code == "sync_protocol_invalid"
    assert "sha256" in excinfo.value.message
    assert engine.calls == 0
    assert store.get_applied_revision(msg["event_id"]) is None


@pytest.mark.asyncio
async def test_gateway_rejects_path_escape(store: SyncStore) -> None:
    engine = FakeEngine()
    gateway = SyncGateway(store, engine)
    msg = upsert_message(path="../../etc/passwd")

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, msg)

    assert excinfo.value.code == "sync_protocol_invalid"
    assert engine.calls == 0


def test_websocket_ack_round_trip(
    store: SyncStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARNESS_SYNC_TOKEN", "test-token")
    engine = FakeEngine()
    app = create_app(store=store, engine=engine)
    client = TestClient(app)
    msg = upsert_message()

    with client.websocket_connect(
        f"/ws/sync/{WORKSPACE}",
        headers={"Authorization": "Bearer test-token"},
    ) as websocket:
        websocket.send_json(msg)
        ack = websocket.receive_json()

    assert ack["operation"] == "SYNC_ACK"
    assert ack["ack_msg_id"] == msg["msg_id"]
    assert ack["applied_revision"] == 1
    assert engine.calls == 1
    validate_message(ack)


def test_websocket_protocol_error_is_structured(
    store: SyncStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HARNESS_SYNC_TOKEN", raising=False)
    engine = FakeEngine()
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    with client.websocket_connect(f"/ws/sync/{WORKSPACE}") as websocket:
        websocket.send_json({"operation": "UPSERT"})
        error = websocket.receive_json()
        assert error["operation"] == "ERROR"
        assert error["code"] == "sync_protocol_invalid"

        # The connection survives a protocol error.
        websocket.send_json(upsert_message())
        ack = websocket.receive_json()
        assert ack["operation"] == "SYNC_ACK"
        assert ack["applied_revision"] == 1


def test_websocket_requires_bearer(
    store: SyncStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARNESS_SYNC_TOKEN", "ws-secret")
    engine = FakeEngine()
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(f"/ws/sync/{WORKSPACE}"):
            pass
    assert excinfo.value.code == 4401

    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(f"/ws/sync/{WORKSPACE}?token=wrong"):
            pass
    assert excinfo.value.code == 4401

    with client.websocket_connect(
        f"/ws/sync/{WORKSPACE}?token=ws-secret"
    ) as websocket:
        websocket.send_json(upsert_message())
        ack = websocket.receive_json()
    assert ack["operation"] == "SYNC_ACK"


def test_internal_routes_require_bearer(
    store: SyncStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARNESS_SYNC_TOKEN", "internal-secret")
    engine = FakeEngine()
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    assert client.get("/health").status_code == 200

    notify = {"workspace_id": WORKSPACE, "changed_paths": []}
    for response in (
        client.post("/internal/notify_cloud_change", json=notify),
        client.get(f"/internal/conflicts/{WORKSPACE}"),
        client.post(f"/internal/conflicts/{WORKSPACE}/some-event/resolve"),
    ):
        assert response.status_code == 401
        body = response.json()
        assert body["code"] == "auth_failed"
        assert body["message"]

    assert client.get(
        f"/internal/conflicts/{WORKSPACE}",
        headers={"Authorization": "Bearer wrong-token"},
    ).status_code == 401

    authorized = {"Authorization": "Bearer internal-secret"}
    assert client.post(
        "/internal/notify_cloud_change", json=notify, headers=authorized
    ).status_code == 200
    conflicts = client.get(
        f"/internal/conflicts/{WORKSPACE}", headers=authorized
    )
    assert conflicts.status_code == 200
    assert conflicts.json()["conflicts"] == []


def test_notify_cloud_change_pushes_upsert(
    store: SyncStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HARNESS_SYNC_TOKEN", raising=False)
    payload = b"changed in the cloud\n"
    engine = FakeEngine(files={"src/a.py": payload})
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    with client.websocket_connect(f"/ws/sync/{WORKSPACE}") as websocket:
        response = client.post(
            "/internal/notify_cloud_change",
            json={"workspace_id": WORKSPACE, "changed_paths": ["src/a.py"]},
        )
        assert response.status_code == 200
        assert response.json()["notified"] == 1

        pushed = websocket.receive_json()

    assert pushed["operation"] == "UPSERT"
    assert pushed["workspace_id"] == WORKSPACE
    assert pushed["path"] == "src/a.py"
    assert pushed["sha256"] == hashlib.sha256(payload).hexdigest()
    assert base64.b64decode(pushed["patch_or_content"]["data_b64"]) == payload
    validate_message(pushed)
