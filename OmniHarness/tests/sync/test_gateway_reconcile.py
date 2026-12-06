"""Gateway HELLO/RECONCILE, tombstones, CONFLICT and chunk-frame behavior."""

from __future__ import annotations

import base64
import hashlib
import uuid

import pytest
from fastapi.testclient import TestClient

from proto import validate_message
from workspace.models import FileBatchResult, HarnessError
from workspace.sync_server import (
    manifest_root,
    create_app,
)
from workspace.sync_store import SyncStore

WORKSPACE = "ws1"
TIMESTAMP = "2026-12-04T00:00:00Z"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class FakeEngine:
    """Boundary fake for the workspace-engine HTTP API."""

    def __init__(
        self, files: dict[str, bytes] | None = None, *, enforce_base: bool = False
    ) -> None:
        self.files = dict(files or {})
        self.batches: dict[str, list[dict]] = {}
        self.revision = 0
        self.read_calls: list[str] = []
        self.enforce_base = enforce_base

    async def apply_file_batch(
        self, workspace_id: str, batch_id: str, ops: list[dict]
    ) -> FileBatchResult:
        if batch_id in self.batches:
            return FileBatchResult(applied=len(self.batches[batch_id]), revision=self.revision)
        if self.enforce_base:
            conflicts = []
            for op in ops:
                base = op.get("base_sha256")
                if base is None or op["op"] == "DELETE":
                    continue
                current = self.files.get(op["path"])
                actual = _sha(current) if current is not None else None
                if actual != str(base).lower():
                    conflicts.append(
                        {
                            "path": op["path"],
                            "base_sha256": base,
                            "actual_sha256": actual,
                        }
                    )
            if conflicts:
                return FileBatchResult(
                    applied=0, revision=self.revision, conflicts=conflicts
                )
        self.batches[batch_id] = ops
        self.revision += 1
        for op in ops:
            if op["op"] == "DELETE":
                self.files.pop(op["path"], None)
            else:
                self.files[op["path"]] = base64.b64decode(op["patch_or_content"]["data_b64"])
        return FileBatchResult(applied=len(ops), revision=self.revision)

    async def read_file(self, workspace_id: str, rel_path: str) -> bytes:
        self.read_calls.append(rel_path)
        if rel_path not in self.files:
            raise HarnessError("file_not_found", f"file {rel_path!r} not found")
        return self.files[rel_path]

    async def list_files(self, workspace_id: str) -> list[dict]:
        return [
            {
                "path": path,
                "sha256": _sha(data),
                "size": len(data),
                "mode": 0o644,
            }
            for path, data in sorted(self.files.items())
        ]

    async def create_checkpoint(self, workspace_id: str, step_id: str) -> str:
        return "commit"


@pytest.fixture
def store(tmp_path) -> SyncStore:
    value = SyncStore(tmp_path / "sync.db")
    yield value
    value.close()


def _entry(
    path: str,
    sha: str,
    base: str = "",
    *,
    deleted: bool = False,
    size: int = 0,
) -> dict:
    return {
        "path": path,
        "sha256": "" if deleted else sha,
        "last_synced_sha256": base,
        "deleted": deleted,
        "size": size,
        "mode": 0o644,
    }


def hello_message(manifest: list[dict]) -> dict:
    return {
        "msg_id": str(uuid.uuid4()),
        "workspace_id": WORKSPACE,
        "device_id": "edge-1",
        "revision": 0,
        "operation": "HELLO",
        "manifest_root": manifest_root(manifest),
        "manifest": manifest,
        "timestamp": TIMESTAMP,
    }


def chunk_frames(
    path: str,
    data: bytes,
    *,
    event_id: str,
    chunk_size: int = 262144,
    split: int = 3,
    base_sha256: str | None = None,
) -> list[dict]:
    pieces = [
        data[offset : offset + chunk_size]
        for offset in range(0, len(data), chunk_size)
    ]
    offsets = list(range(0, len(data), chunk_size))
    frames: list[dict] = []
    for start in range(0, len(pieces), split):
        chunks = [
            {
                "offset": offsets[index],
                "sha256": _sha(pieces[index]),
                "data_b64": _b64(pieces[index]),
            }
            for index in range(start, min(start + split, len(pieces)))
        ]
        frames.append(
            {
                "msg_id": str(uuid.uuid4()),
                "event_id": event_id,
                "workspace_id": WORKSPACE,
                "device_id": "edge-1",
                "revision": 0,
                "operation": "UPSERT",
                "path": path,
                "sha256": _sha(data),
                "base_sha256": base_sha256,
                "patch_or_content": {
                    "kind": "chunks",
                    "chunk_size": chunk_size,
                    "full_sha256": _sha(data),
                    "total_size": len(data),
                    "chunks": chunks,
                },
                "timestamp": TIMESTAMP,
            }
        )
    return frames


@pytest.mark.asyncio
async def test_hello_returns_reconcile_with_tombstones_and_pushes(
    store: SyncStore,
) -> None:
    live = b"cloud copy\n"
    old = b"deleted long ago\n"
    engine = FakeEngine(files={"a.py": live})
    gateway_engine = engine
    from workspace.sync_server import SyncGateway

    store.upsert_file(
        WORKSPACE, "a.py", sha256=_sha(live), size=len(live), mode=0o644
    )
    store.upsert_file(
        WORKSPACE, "gone.py", sha256=_sha(old), size=len(old), mode=0o644
    )
    store.remove_file(WORKSPACE, "gone.py")
    gateway = SyncGateway(store, gateway_engine)

    frames = await gateway.handle_message(
        WORKSPACE,
        hello_message(
            [
                # The edge never had a.py, so the cloud pushes it.
                _entry("gone.py", _sha(old), base=_sha(old)),
            ]
        ),
    )

    assert isinstance(frames, list)
    reconcile = frames[0]
    assert reconcile["operation"] == "RECONCILE"
    assert reconcile["revision"] == 0
    remote_paths = {entry["path"]: entry for entry in reconcile["manifest"]}
    assert remote_paths["a.py"]["sha256"] == _sha(live)
    assert remote_paths["gone.py"]["deleted"] is True
    assert remote_paths["gone.py"]["last_synced_sha256"] == _sha(old)

    pushes = frames[1:]
    by_op = {(message["operation"], message["path"]): message for message in pushes}
    upsert = by_op[("UPSERT", "a.py")]
    assert upsert["sha256"] == _sha(live)
    assert base64.b64decode(upsert["patch_or_content"]["data_b64"]) == live
    assert upsert["base_sha256"] is None
    delete = by_op[("DELETE", "gone.py")]
    assert delete["base_sha256"] == _sha(old)
    for message in frames:
        validate_message(message)


@pytest.mark.asyncio
async def test_hello_conflict_pushes_cloud_version_with_metadata(
    store: SyncStore,
) -> None:
    base = b"base\n"
    local = b"local\n"
    cloud = b"cloud\n"
    engine = FakeEngine(files={"a.py": cloud})
    from workspace.sync_server import SyncGateway

    store.upsert_file(
        WORKSPACE, "a.py", sha256=_sha(cloud), size=len(cloud), mode=0o644
    )
    gateway = SyncGateway(store, engine)

    frames = await gateway.handle_message(
        WORKSPACE,
        hello_message([_entry("a.py", _sha(local), base=_sha(base))]),
    )

    assert isinstance(frames, list)
    upserts = [
        frame
        for frame in frames
        if frame["operation"] == "UPSERT" and frame["path"] == "a.py"
    ]
    assert len(upserts) == 1
    pushed = upserts[0]
    assert base64.b64decode(pushed["patch_or_content"]["data_b64"]) == cloud
    assert pushed["base_sha256"] == _sha(local)
    conflict = pushed["conflict"]
    assert conflict["local_sha256"] == _sha(local)
    assert conflict["remote_sha256"] == _sha(cloud)
    assert conflict["base_sha256"] == _sha(base)
    assert conflict["local_conflict_path"] == "a.py.local.conflict"
    validate_message(pushed)


@pytest.mark.asyncio
async def test_hello_rejects_manifest_root_mismatch(store: SyncStore) -> None:
    from workspace.sync_server import SyncGateway

    gateway = SyncGateway(store, FakeEngine())
    msg = hello_message([_entry("a.py", "a" * 64, base="a" * 64)])
    msg["manifest_root"] = "b" * 64

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, msg)

    assert excinfo.value.code == "sync_protocol_invalid"


@pytest.mark.asyncio
async def test_hello_rejects_escaping_manifest_path(store: SyncStore) -> None:
    from workspace.sync_server import SyncGateway

    gateway = SyncGateway(store, FakeEngine())
    msg = hello_message([_entry("../escape.py", "a" * 64)])

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, msg)

    assert excinfo.value.code == "path_escape"


@pytest.mark.asyncio
async def test_edge_conflict_message_is_recorded_and_acked(store: SyncStore) -> None:
    from workspace.sync_server import SyncGateway

    gateway = SyncGateway(store, FakeEngine())
    msg = {
        "msg_id": str(uuid.uuid4()),
        "event_id": str(uuid.uuid4()),
        "workspace_id": WORKSPACE,
        "device_id": "edge-1",
        "revision": 0,
        "operation": "CONFLICT",
        "path": "a.py",
        "sha256": "a" * 64,
        "base_sha256": "b" * 64,
        "conflict": {
            "path": "a.py",
            "local_sha256": "c" * 64,
            "remote_sha256": "a" * 64,
            "base_sha256": "b" * 64,
            "local_conflict_path": "a.py.local.conflict",
        },
        "timestamp": TIMESTAMP,
    }

    ack = await gateway.handle_message(WORKSPACE, msg)

    assert isinstance(ack, dict)
    assert ack["operation"] == "SYNC_ACK"
    assert ack["ack_msg_id"] == msg["msg_id"]
    conflicts = store.list_conflicts(WORKSPACE)
    assert len(conflicts) == 1
    assert conflicts[0]["event_id"] == msg["event_id"]
    assert conflicts[0]["path"] == "a.py"
    assert conflicts[0]["local_conflict_path"] == "a.py.local.conflict"


@pytest.mark.asyncio
async def test_edge_sync_ack_updates_mirrored_revision(store: SyncStore) -> None:
    from workspace.sync_server import SyncGateway

    gateway = SyncGateway(store, FakeEngine())
    ack = {
        "msg_id": str(uuid.uuid4()),
        "workspace_id": WORKSPACE,
        "device_id": "edge-1",
        "revision": 4,
        "operation": "SYNC_ACK",
        "ack_msg_id": str(uuid.uuid4()),
        "applied_revision": 4,
        "timestamp": TIMESTAMP,
    }

    result = await gateway.handle_message(WORKSPACE, ack)

    assert result is None
    assert store.get_revision(WORKSPACE) == 4


@pytest.mark.asyncio
async def test_gateway_accumulates_multi_frame_chunks(store: SyncStore) -> None:
    from workspace.sync_server import SyncGateway

    data = bytes(range(256)) * (4096 + 7)  # ~1 MiB, many chunks
    engine = FakeEngine()
    gateway = SyncGateway(store, engine)
    event_id = str(uuid.uuid4())
    frames = chunk_frames("big.bin", data, event_id=event_id, split=3)

    results = []
    for frame in frames:
        results.append(await gateway.handle_message(WORKSPACE, frame))

    assert results[:-1] == [None] * (len(frames) - 1)
    final = results[-1]
    assert isinstance(final, list)
    assert len(final) == len(frames)
    assert {ack["ack_msg_id"] for ack in final} == {frame["msg_id"] for frame in frames}
    assert final[0]["applied_revision"] == 1
    op = engine.batches[event_id][0]
    assert op["sha256"] == _sha(data)
    assert base64.b64decode(op["patch_or_content"]["data_b64"]) == data
    assert store.get_applied_revision(event_id) == 1


@pytest.mark.asyncio
async def test_chunk_frames_must_agree_on_total_size(store: SyncStore) -> None:
    from workspace.sync_server import SyncGateway

    data = b"A" * (262144 * 2)
    engine = FakeEngine()
    gateway = SyncGateway(store, engine)
    event_id = str(uuid.uuid4())
    frames = chunk_frames("big.bin", data, event_id=event_id, split=1)
    frames[1]["patch_or_content"]["total_size"] += 1

    assert await gateway.handle_message(WORKSPACE, frames[0]) is None
    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, frames[1])

    assert excinfo.value.code == "sync_protocol_invalid"
    assert engine.batches == {}


@pytest.mark.asyncio
async def test_chunked_upload_stale_base_is_a_conflict(store: SyncStore) -> None:
    from workspace.sync_server import SyncGateway

    current = b"current\n"
    data = bytes(range(256)) * (6 * 1024 * 4 + 1234)  # ~6 MiB, multiple frames
    engine = FakeEngine(files={"big.bin": current}, enforce_base=True)
    gateway = SyncGateway(store, engine)
    stale_base = "f" * 64
    event_id = str(uuid.uuid4())
    frames = chunk_frames(
        "big.bin", data, event_id=event_id, split=5, base_sha256=stale_base
    )

    results = []
    with pytest.raises(HarnessError) as excinfo:
        for frame in frames:
            results.append(await gateway.handle_message(WORKSPACE, frame))

    assert excinfo.value.code == "sync_conflict"
    assert results == [None] * (len(frames) - 1)
    assert engine.files["big.bin"] == current
    assert engine.batches == {}
    conflicts = store.list_conflicts(WORKSPACE)
    assert len(conflicts) == 1
    assert conflicts[0]["path"] == "big.bin"


def test_generic_error_envelope_correlates_message_and_event(
    store: SyncStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(store=store, engine=FakeEngine())

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("unexpected")

    # Force the generic exception path through a module boundary, not by
    # monkeypatching our own gateway class.
    monkeypatch.setattr("workspace.sync_server.validate_message", boom)
    client = TestClient(app)
    msg = {
        "msg_id": "00000000-0000-4000-8000-000000000a01",
        "event_id": "00000000-0000-4000-8000-000000000a02",
        "workspace_id": WORKSPACE,
        "device_id": "edge-1",
        "revision": 0,
        "operation": "UPSERT",
        "path": "a.py",
        "sha256": "a" * 64,
        "timestamp": TIMESTAMP,
    }

    with client.websocket_connect(f"/ws/sync/{WORKSPACE}") as websocket:
        websocket.send_json(msg)
        error = websocket.receive_json()

    assert error["operation"] == "ERROR"
    assert error["code"] == "internal_error"
    assert error["ack_msg_id"] == msg["msg_id"]
    assert error["event_id"] == msg["event_id"]
    assert error.get("retryable") is not True
    validate_message(error)


def test_create_app_token_override_does_not_need_env(
    store: SyncStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HARNESS_SYNC_TOKEN", raising=False)
    app = create_app(store=store, engine=FakeEngine(), token="app-token")
    client = TestClient(app)

    unauthorized = client.get(f"/internal/conflicts/{WORKSPACE}")
    authorized = client.get(
        f"/internal/conflicts/{WORKSPACE}",
        headers={"Authorization": "Bearer app-token"},
    )

    assert unauthorized.status_code == 401
    assert authorized.status_code == 200


def test_notify_cloud_change_chunks_share_event_id_and_total_size(
    store: SyncStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HARNESS_SYNC_TOKEN", raising=False)
    old = b"old cloud contents\n"
    old_sha = _sha(old)
    payload = bytes(range(256)) * (6 * 1024 * 4 + 1234)  # ~6 MiB, multiple frames
    store.upsert_file(
        WORKSPACE, "big.bin", sha256=old_sha, size=len(old), mode=0o644
    )
    engine = FakeEngine(files={"big.bin": payload})
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    with client.websocket_connect(f"/ws/sync/{WORKSPACE}") as websocket:
        response = client.post(
            "/internal/notify_cloud_change",
            json={"workspace_id": WORKSPACE, "changed_paths": ["big.bin"]},
        )
        assert response.status_code == 200

        frames = []
        assembled = bytearray()
        while len(assembled) < len(payload):
            frame = websocket.receive_json()
            frames.append(frame)
            content = frame["patch_or_content"]
            assert content["kind"] == "chunks"
            assert content["total_size"] == len(payload)
            assert content["full_sha256"] == _sha(payload)
            assert frame["base_sha256"] == old_sha
            for chunk in content["chunks"]:
                assembled.extend(base64.b64decode(chunk["data_b64"]))
            assert len(frames) <= 64

    assert bytes(assembled) == payload
    assert len(frames) >= 2
    assert {frame["event_id"] for frame in frames} == {frames[0]["event_id"]}
    assert len({frame["msg_id"] for frame in frames}) == len(frames)
    for frame in frames:
        validate_message(frame)
    indexed = store.get_file(WORKSPACE, "big.bin")
    assert indexed is not None
    assert indexed["sha256"] == _sha(payload)


@pytest.mark.asyncio
async def test_fresh_store_seeds_index_from_engine_listing(store: SyncStore) -> None:
    from workspace.sync_server import SyncGateway

    live = b"cloud\n"
    engine = FakeEngine(files={"src/cloud.py": live})
    stale = b"stale\n"
    store.upsert_file(
        WORKSPACE, "stale.py", sha256=_sha(stale), size=len(stale), mode=0o644
    )
    gateway = SyncGateway(store, engine)

    frames = await gateway.handle_message(WORKSPACE, hello_message([]))

    assert isinstance(frames, list)
    reconcile = frames[0]
    remote_paths = {entry["path"]: entry for entry in reconcile["manifest"]}
    assert remote_paths["src/cloud.py"]["sha256"] == _sha(live)
    assert remote_paths["stale.py"]["deleted"] is True
    assert store.get_file(WORKSPACE, "stale.py") is None
    assert store.get_file(WORKSPACE, "src/cloud.py")["sha256"] == _sha(live)

    upserts = [
        frame
        for frame in frames[1:]
        if frame["operation"] == "UPSERT" and frame["path"] == "src/cloud.py"
    ]
    assert len(upserts) == 1
    assert base64.b64decode(upserts[0]["patch_or_content"]["data_b64"]) == live

    divergent = b"edge\n"
    upload = {
        "msg_id": str(uuid.uuid4()),
        "event_id": str(uuid.uuid4()),
        "workspace_id": WORKSPACE,
        "device_id": "edge-1",
        "revision": 0,
        "operation": "UPSERT",
        "path": "src/cloud.py",
        "sha256": _sha(divergent),
        "base_sha256": None,
        "patch_or_content": {
            "kind": "full",
            "sha256": _sha(divergent),
            "data_b64": _b64(divergent),
        },
        "timestamp": TIMESTAMP,
    }
    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, upload)
    assert excinfo.value.code == "sync_conflict"
    assert engine.batches == {}


class _MissingWorkspaceEngine(FakeEngine):
    async def list_files(self, workspace_id: str) -> list[dict]:
        raise HarnessError("workspace_not_found", "workspace does not exist yet")

    async def read_file(self, workspace_id: str, rel_path: str) -> bytes:
        raise HarnessError("workspace_not_found", "workspace does not exist yet")


@pytest.mark.asyncio
async def test_hello_seeds_empty_for_brand_new_workspace(
    store: SyncStore,
) -> None:
    from workspace.sync_server import SyncGateway

    gateway = SyncGateway(store, _MissingWorkspaceEngine())

    frames = await gateway.handle_message(WORKSPACE, hello_message([]))

    assert isinstance(frames, list)
    assert frames[0]["operation"] == "RECONCILE"
    assert frames[0]["manifest"] == []


@pytest.mark.asyncio
async def test_first_upload_creates_brand_new_workspace(store: SyncStore) -> None:
    from workspace.sync_server import SyncGateway

    data = b"initial\n"
    engine = _MissingWorkspaceEngine()
    gateway = SyncGateway(store, engine)
    await gateway.handle_message(WORKSPACE, hello_message([]))
    msg = {
        "msg_id": str(uuid.uuid4()),
        "event_id": str(uuid.uuid4()),
        "workspace_id": WORKSPACE,
        "device_id": "edge-1",
        "revision": 0,
        "operation": "UPSERT",
        "path": "a.py",
        "sha256": _sha(data),
        "base_sha256": None,
        "patch_or_content": {
            "kind": "full",
            "sha256": _sha(data),
            "data_b64": _b64(data),
        },
        "timestamp": TIMESTAMP,
    }

    ack = await gateway.handle_message(WORKSPACE, msg)

    assert ack["operation"] == "SYNC_ACK"
    assert engine.batches[msg["msg_id"]][0]["path"] == "a.py"
