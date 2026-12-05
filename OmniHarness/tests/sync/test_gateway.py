"""Gateway behavior: single writer, ACKs, idempotency and the FastAPI surface."""

from __future__ import annotations

import asyncio
import base64
import difflib
import hashlib
import json
import os
import subprocess
import tempfile
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from proto import validate_message
from workspace.models import FileBatchResult, HarnessError
from workspace.sync_server import (
    ConnectionManager,
    SyncGateway,
    create_app,
    resolve_workspace_path,
)
from workspace.sync_store import SyncStore

WORKSPACE = "ws1"
CONTENT = b"print('hello')\n"
CONTENT_SHA = hashlib.sha256(CONTENT).hexdigest()
TIMESTAMP = "2026-12-04T00:00:00Z"


class FakeEngine:
    """Boundary fake for the external workspace-engine HTTP API."""

    def __init__(
        self,
        files: dict[str, bytes] | None = None,
        *,
        outcome: FileBatchResult | None = None,
        missing: set[str] | None = None,
    ) -> None:
        self.batches: dict[str, list[dict]] = {}
        self.revision = 0
        self.calls = 0
        self.checkpoints: list[str] = []
        self.files = dict(files or {})
        self.outcome = outcome
        self.missing = set(missing or ())
        self.read_calls: list[str] = []

    async def apply_file_batch(
        self, workspace_id: str, batch_id: str, ops: list[dict]
    ) -> FileBatchResult:
        self.calls += 1
        if self.outcome is not None:
            return self.outcome
        if batch_id in self.batches:
            return FileBatchResult(
                applied=len(self.batches[batch_id]),
                revision=self.revision,
            )
        self.batches[batch_id] = ops
        self.revision += 1
        return FileBatchResult(applied=len(ops), revision=self.revision)

    async def read_file(self, workspace_id: str, rel_path: str) -> bytes:
        self.read_calls.append(rel_path)
        if rel_path in self.missing or rel_path not in self.files:
            raise HarnessError("file_not_found", f"file {rel_path!r} not found")
        return self.files[rel_path]

    async def list_files(self, workspace_id: str) -> list[dict]:
        return [
            {
                "path": path,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
                "mode": 0o644,
            }
            for path, data in sorted(self.files.items())
        ]

    async def create_checkpoint(self, workspace_id: str, step_id: str) -> str:
        self.checkpoints.append(step_id)
        return "commit"


class _DeadWebSocket:
    async def send_json(self, payload: dict) -> None:
        raise RuntimeError("socket closed")


class _RecordingWebSocket:
    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.received = asyncio.Event()

    async def send_json(self, payload: dict) -> None:
        self.messages.append(payload)
        self.received.set()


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


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def upsert_patch_message(
    *,
    path: str = "src/a.py",
    content: dict,
    sha256: str | None = None,
    base_sha256: str | None = None,
    event_id: str | None = None,
) -> dict:
    digest = (
        sha256
        if sha256 is not None
        else content.get("sha256")
        or content.get("full_sha256")
        or "0" * 64
    )
    return {
        "msg_id": str(uuid.uuid4()),
        "event_id": event_id or str(uuid.uuid4()),
        "workspace_id": WORKSPACE,
        "device_id": "dev1",
        "revision": 0,
        "operation": "UPSERT",
        "path": path,
        "sha256": digest,
        "base_sha256": base_sha256,
        "patch_or_content": content,
        "timestamp": TIMESTAMP,
    }


def delete_message(
    *,
    path: str = "src/a.py",
    base_sha256: str | None = None,
    event_id: str | None = None,
) -> dict:
    return {
        "msg_id": str(uuid.uuid4()),
        "event_id": event_id or str(uuid.uuid4()),
        "workspace_id": WORKSPACE,
        "device_id": "dev1",
        "revision": 0,
        "operation": "DELETE",
        "path": path,
        "base_sha256": base_sha256,
        "timestamp": TIMESTAMP,
    }


def unified_diff(
    path: str,
    old: bytes,
    new: bytes,
    *,
    fromfile: str | None = None,
    tofile: str | None = None,
) -> str:
    return "".join(
        difflib.unified_diff(
            old.decode("utf-8").splitlines(keepends=True),
            new.decode("utf-8").splitlines(keepends=True),
            fromfile=fromfile or f"a/{path}",
            tofile=tofile or f"b/{path}",
        )
    )


def chunks_content(data: bytes, *, chunk_size: int = 262144) -> dict:
    chunks = []
    for offset in range(0, len(data), chunk_size):
        piece = data[offset : offset + chunk_size]
        chunks.append(
            {
                "offset": offset,
                "sha256": _sha(piece),
                "data_b64": _b64(piece),
            }
        )
    return {
        "kind": "chunks",
        "chunk_size": chunk_size,
        "full_sha256": _sha(data),
        "chunks": chunks,
    }


@pytest.mark.asyncio
async def test_gateway_applies_unified_diff_and_forwards_full(store: SyncStore) -> None:
    old = b"line1\nline2\nline3\n"
    new = b"line1\nLINE2\nline3\n"
    engine = FakeEngine(files={"src/a.py": old})
    gateway = SyncGateway(store, engine)
    content = {
        "kind": "unified_diff",
        "base_sha256": _sha(old),
        "diff": unified_diff("src/a.py", old, new),
    }
    msg = upsert_patch_message(
        path="src/a.py", content=content, sha256=_sha(new)
    )

    ack = await gateway.handle_message(WORKSPACE, msg)

    assert ack["operation"] == "SYNC_ACK"
    assert ack["needs_full"] is False
    assert engine.calls == 1
    op = engine.batches[msg["msg_id"]][0]
    assert op["op"] == "UPSERT"
    assert op["sha256"] == _sha(new)
    assert op["base_sha256"] == _sha(old)
    assert op["patch_or_content"]["kind"] == "full"
    assert base64.b64decode(op["patch_or_content"]["data_b64"]) == new
    assert store.get_applied_revision(msg["event_id"]) == 1
    validate_message(ack)


@pytest.mark.asyncio
async def test_base_hash_mismatch_falls_back_to_full(store: SyncStore) -> None:
    old = b"line1\nline2\nline3\n"
    new = b"line1\nLINE2\nline3\n"
    engine = FakeEngine(files={"src/a.py": old})
    gateway = SyncGateway(store, engine)
    content = {
        "kind": "unified_diff",
        "base_sha256": "f" * 64,
        "diff": unified_diff("src/a.py", old, new),
    }
    msg = upsert_patch_message(
        path="src/a.py", content=content, sha256=_sha(new)
    )

    ack = await gateway.handle_message(WORKSPACE, msg)

    assert ack["operation"] == "SYNC_ACK"
    assert ack["needs_full"] is True
    assert "base" in ack["needs_full_reason"]
    assert ack["applied_revision"] == 0
    assert engine.calls == 0
    assert store.get_applied_revision(msg["event_id"]) is None
    assert store.get_file(WORKSPACE, "src/a.py") is None


@pytest.mark.asyncio
async def test_corrupt_diff_falls_back_to_full(store: SyncStore) -> None:
    old = b"line1\nline2\nline3\n"
    engine = FakeEngine(files={"src/a.py": old})
    gateway = SyncGateway(store, engine)
    content = {
        "kind": "unified_diff",
        "base_sha256": _sha(old),
        "diff": "this is not a unified diff\n",
    }
    msg = upsert_patch_message(
        path="src/a.py", content=content, sha256=_sha(b"whatever")
    )

    ack = await gateway.handle_message(WORKSPACE, msg)

    assert ack["needs_full"] is True
    assert ack["needs_full_reason"]
    assert engine.calls == 0
    assert store.get_applied_revision(msg["event_id"]) is None


@pytest.mark.asyncio
async def test_diff_hash_mismatch_falls_back_to_full(store: SyncStore) -> None:
    old = b"line1\nline2\nline3\n"
    applied = b"line1\nPATCHED\nline3\n"
    declared = b"line1\nSOMETHING ELSE\nline3\n"
    engine = FakeEngine(files={"src/a.py": old})
    gateway = SyncGateway(store, engine)
    content = {
        "kind": "unified_diff",
        "base_sha256": _sha(old),
        "diff": unified_diff("src/a.py", old, applied),
    }
    msg = upsert_patch_message(
        path="src/a.py", content=content, sha256=_sha(declared)
    )

    ack = await gateway.handle_message(WORKSPACE, msg)

    assert ack["needs_full"] is True
    assert "sha256" in ack["needs_full_reason"]
    assert engine.calls == 0


@pytest.mark.asyncio
async def test_gateway_canonicalizes_path_for_engine_and_store(
    store: SyncStore,
) -> None:
    engine = FakeEngine()
    gateway = SyncGateway(store, engine)
    msg = upsert_message(path="pkg/./a.py")

    await gateway.handle_message(WORKSPACE, msg)

    assert engine.batches[msg["msg_id"]][0]["path"] == "pkg/a.py"
    assert store.get_file(WORKSPACE, "pkg/a.py") is not None
    assert store.get_file(WORKSPACE, "pkg/./a.py") is None


def _diff_temp_dirs() -> set[str]:
    return {str(path) for path in Path(tempfile.gettempdir()).glob("harness-diff-*")}


@pytest.mark.asyncio
async def test_hostile_diff_relative_header_cannot_escape_temp_dir(
    store: SyncStore,
) -> None:
    old = b"line1\nline2\nline3\n"
    new = b"line1\nLINE2\nline3\n"
    sentinel = Path(tempfile.gettempdir()) / f"harness-escape-{uuid.uuid4().hex}.txt"
    sentinel.write_bytes(b"untouched")
    before = _diff_temp_dirs()
    engine = FakeEngine(files={"src/a.py": old})
    gateway = SyncGateway(store, engine)
    content = {
        "kind": "unified_diff",
        "base_sha256": _sha(old),
        "diff": unified_diff(
            "src/a.py",
            old,
            new,
            fromfile=f"a/../{sentinel.name}",
            tofile="b/target",
        ),
    }
    msg = upsert_patch_message(
        path="src/a.py", content=content, sha256=_sha(new)
    )

    try:
        ack = await gateway.handle_message(WORKSPACE, msg)

        assert ack["needs_full"] is False
        assert sentinel.read_bytes() == b"untouched"
        op = engine.batches[msg["msg_id"]][0]
        assert base64.b64decode(op["patch_or_content"]["data_b64"]) == new
    finally:
        sentinel.unlink(missing_ok=True)

    assert _diff_temp_dirs() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header",
    [
        "/etc/passwd",
        "C:/windows/win.ini",
    ],
)
async def test_hostile_diff_absolute_header_is_ignored(
    store: SyncStore, header: str
) -> None:
    old = b"line1\nline2\nline3\n"
    new = b"line1\nLINE2\nline3\n"
    before = _diff_temp_dirs()
    engine = FakeEngine(files={"src/a.py": old})
    gateway = SyncGateway(store, engine)
    content = {
        "kind": "unified_diff",
        "base_sha256": _sha(old),
        "diff": unified_diff(
            "src/a.py", old, new, fromfile=header, tofile="b/target"
        ),
    }
    msg = upsert_patch_message(
        path="src/a.py", content=content, sha256=_sha(new)
    )

    ack = await gateway.handle_message(WORKSPACE, msg)

    assert ack["needs_full"] is False
    op = engine.batches[msg["msg_id"]][0]
    assert base64.b64decode(op["patch_or_content"]["data_b64"]) == new
    assert _diff_temp_dirs() == before


@pytest.mark.asyncio
async def test_gateway_assembles_chunks_and_forwards_full(store: SyncStore) -> None:
    data = b"A" * (262144 + 1000)
    engine = FakeEngine()
    gateway = SyncGateway(store, engine)
    msg = upsert_patch_message(path="bin/blob.bin", content=chunks_content(data))

    ack = await gateway.handle_message(WORKSPACE, msg)

    assert ack["needs_full"] is False
    assert engine.calls == 1
    op = engine.batches[msg["msg_id"]][0]
    assert op["sha256"] == _sha(data)
    assert op["patch_or_content"]["kind"] == "full"
    assert base64.b64decode(op["patch_or_content"]["data_b64"]) == data
    validate_message(ack)


def _chunk_cases() -> list[tuple[str, dict]]:
    data = b"A" * (262144 + 1000)
    valid = chunks_content(data)
    wrong_size = chunks_content(data)
    wrong_size["chunk_size"] = 1024

    gap = chunks_content(data)
    gap["chunks"][1]["offset"] = 262145

    overlap = chunks_content(data)
    overlap["chunks"][1]["offset"] = 0

    bad_hash = chunks_content(data)
    bad_hash["chunks"][0]["sha256"] = "f" * 64

    oversize = {
        "kind": "chunks",
        "chunk_size": 262144,
        "full_sha256": _sha(b"B" * 262145),
        "chunks": [
            {
                "offset": 0,
                "sha256": _sha(b"B" * 262145),
                "data_b64": _b64(b"B" * 262145),
            }
        ],
    }
    return [
        ("wrong_chunk_size", wrong_size),
        ("gap", gap),
        ("overlap", overlap),
        ("bad_chunk_hash", bad_hash),
        ("oversize_chunk", oversize),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("case,content", _chunk_cases())
async def test_gateway_rejects_invalid_chunks(
    store: SyncStore, case: str, content: dict
) -> None:
    engine = FakeEngine()
    gateway = SyncGateway(store, engine)
    msg = upsert_patch_message(path="bin/blob.bin", content=content)

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, msg)

    assert excinfo.value.code == "sync_protocol_invalid", case
    assert engine.calls == 0
    assert store.get_applied_revision(msg["event_id"]) is None


@pytest.mark.asyncio
async def test_gateway_delete_success(store: SyncStore) -> None:
    engine = FakeEngine(files={"src/a.py": CONTENT})
    gateway = SyncGateway(store, engine)
    store.upsert_file(
        WORKSPACE,
        "src/a.py",
        sha256=CONTENT_SHA,
        size=len(CONTENT),
        mode=0o644,
    )
    msg = delete_message(path="src/a.py", base_sha256=CONTENT_SHA)

    ack = await gateway.handle_message(WORKSPACE, msg)

    assert ack["operation"] == "SYNC_ACK"
    assert ack["applied_revision"] == 1
    assert engine.calls == 1
    op = engine.batches[msg["msg_id"]][0]
    assert op["op"] == "DELETE"
    assert op["path"] == "src/a.py"
    assert op["base_sha256"] == CONTENT_SHA
    assert store.get_applied_revision(msg["event_id"]) == 1
    assert store.get_file(WORKSPACE, "src/a.py") is None


@pytest.mark.asyncio
async def test_gateway_delete_without_base_is_idempotent(store: SyncStore) -> None:
    engine = FakeEngine()
    gateway = SyncGateway(store, engine)
    msg = delete_message(path="src/missing.py")

    ack = await gateway.handle_message(WORKSPACE, msg)

    assert ack["operation"] == "SYNC_ACK"
    assert engine.calls == 1
    assert engine.batches[msg["msg_id"]][0]["op"] == "DELETE"


@pytest.mark.asyncio
async def test_gateway_delete_base_mismatch_is_conflict(store: SyncStore) -> None:
    engine = FakeEngine(files={"src/a.py": CONTENT})
    gateway = SyncGateway(store, engine)
    msg = delete_message(path="src/a.py", base_sha256="f" * 64)

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, msg)

    assert excinfo.value.code == "sync_conflict"
    assert excinfo.value.detail["actual_sha256"] == CONTENT_SHA
    assert engine.calls == 0
    assert store.get_applied_revision(msg["event_id"]) is None


@pytest.mark.asyncio
async def test_gateway_delete_base_mismatch_when_file_missing(
    store: SyncStore,
) -> None:
    engine = FakeEngine(missing={"src/gone.py"})
    gateway = SyncGateway(store, engine)
    msg = delete_message(path="src/gone.py", base_sha256=CONTENT_SHA)

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, msg)

    assert excinfo.value.code == "sync_conflict"
    assert excinfo.value.detail["actual_sha256"] is None
    assert engine.calls == 0


@pytest.mark.asyncio
async def test_gateway_rejects_oversized_frame(store: SyncStore) -> None:
    engine = FakeEngine()
    gateway = SyncGateway(store, engine)
    # base64 expands 6.5 MiB to ~8.7 MiB, beyond the 8 MiB frame limit.
    msg = upsert_message(path="big.bin", content=b"x" * (6 * 1024 * 1024 + 512 * 1024))

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, msg)

    assert excinfo.value.code == "sync_protocol_invalid"
    assert "8 MiB" in excinfo.value.message
    assert engine.calls == 0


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
@pytest.mark.parametrize(
    "bad_path",
    [
        "../../etc/passwd",
        "src/../etc/passwd",
        "/etc/passwd",
        "C:/windows/win.ini",
        "C:\\windows\\win.ini",
        "dir\\a.py",
        "a\x00.py",
        "",
    ],
)
async def test_gateway_rejects_path_escape(
    store: SyncStore, bad_path: str
) -> None:
    engine = FakeEngine()
    gateway = SyncGateway(store, engine)
    msg = upsert_message(path=bad_path)

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, msg)

    assert excinfo.value.code == "path_escape"
    assert engine.calls == 0
    assert engine.read_calls == []
    assert store.get_applied_revision(msg["event_id"]) is None


@pytest.mark.parametrize(
    "rel_path",
    [
        "../../etc/passwd",
        "src/../etc/passwd",
        "/etc/passwd",
        "C:/windows/win.ini",
        "C:\\windows\\win.ini",
        "dir\\a.py",
        "a\x00.py",
        "",
        "   ",
    ],
)
def test_resolve_workspace_path_rejects_escapes(
    tmp_path: Path, rel_path: str
) -> None:
    (tmp_path / WORKSPACE).mkdir()

    with pytest.raises(HarnessError) as excinfo:
        resolve_workspace_path(WORKSPACE, rel_path, workspaces_root=tmp_path)

    assert excinfo.value.code == "path_escape"


def test_resolve_workspace_path_returns_pinned_target(tmp_path: Path) -> None:
    target = resolve_workspace_path(
        WORKSPACE, "src/a.py", workspaces_root=tmp_path
    )

    assert target == (tmp_path / WORKSPACE / "src" / "a.py").resolve()


def _symlink_dir(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError) as exc:
        first_error = exc
    if os.name == "nt":
        # Directory junctions are reparse points too and do not require the
        # developer-mode/symlink privilege.
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if result.returncode == 0:
            return
        pytest.skip(f"link creation is not permitted: {first_error}")
    pytest.skip(f"symlink creation is not permitted: {first_error}")


def test_resolve_workspace_path_rejects_symlinked_workspace(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspaces"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.py").write_bytes(b"x")
    _symlink_dir(root / WORKSPACE, outside)

    with pytest.raises(HarnessError) as excinfo:
        resolve_workspace_path(WORKSPACE, "a.py", workspaces_root=root)

    assert excinfo.value.code == "path_escape"


def test_resolve_workspace_path_rejects_symlink_component(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspaces"
    workspace = root / WORKSPACE
    workspace.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "evil.py").write_bytes(b"x")
    _symlink_dir(workspace / "link", outside)

    with pytest.raises(HarnessError) as excinfo:
        resolve_workspace_path(WORKSPACE, "link/evil.py", workspaces_root=root)

    assert excinfo.value.code == "path_escape"


@pytest.mark.asyncio
async def test_gateway_symlink_escape_never_reaches_engine(
    store: SyncStore, tmp_path: Path
) -> None:
    root = tmp_path / "workspaces"
    workspace = root / WORKSPACE
    workspace.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "evil.py").write_bytes(b"x")
    _symlink_dir(workspace / "link", outside)
    engine = FakeEngine()
    gateway = SyncGateway(store, engine, workspaces_root=root)
    msg = upsert_message(path="link/evil.py")

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, msg)

    assert excinfo.value.code == "path_escape"
    assert engine.calls == 0
    assert engine.read_calls == []
    assert store.get_applied_revision(msg["event_id"]) is None


@pytest.mark.asyncio
async def test_gateway_conflict_is_persisted_not_acked(store: SyncStore) -> None:
    actual_sha = "b" * 64
    base_sha = "c" * 64
    engine = FakeEngine(
        outcome=FileBatchResult(
            applied=0,
            revision=2,
            conflicts=[
                {
                    "path": "src/a.py",
                    "base_sha256": base_sha,
                    "actual_sha256": actual_sha,
                }
            ],
        )
    )
    gateway = SyncGateway(store, engine)
    msg = upsert_message(base_sha256=base_sha)

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, msg)

    assert excinfo.value.code == "sync_conflict"
    assert store.get_applied_revision(msg["event_id"]) is None
    assert store.get_file(WORKSPACE, "src/a.py") is None
    conflicts = store.list_conflicts(WORKSPACE)
    assert len(conflicts) == 1
    assert conflicts[0]["event_id"] == msg["event_id"]
    assert conflicts[0]["path"] == "src/a.py"
    assert conflicts[0]["local_sha256"] == CONTENT_SHA
    assert conflicts[0]["remote_sha256"] == actual_sha
    assert conflicts[0]["base_sha256"] == base_sha
    assert conflicts[0]["local_conflict_path"] == "src/a.py.local.conflict"

    # A replay is still not treated as applied.
    with pytest.raises(HarnessError) as replay:
        await gateway.handle_message(WORKSPACE, msg)
    assert replay.value.code == "sync_conflict"
    assert engine.calls == 2
    assert store.get_applied_revision(msg["event_id"]) is None
    assert len(store.list_conflicts(WORKSPACE)) == 1


@pytest.mark.asyncio
async def test_gateway_failed_batch_is_not_acked(store: SyncStore) -> None:
    failure = {"path": "src/a.py", "error": "disk full"}
    engine = FakeEngine(
        outcome=FileBatchResult(applied=0, revision=3, failed=[failure])
    )
    gateway = SyncGateway(store, engine)
    msg = upsert_message()

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, msg)

    assert excinfo.value.code == "sync_apply_failed"
    assert excinfo.value.detail["failed"] == [failure]
    assert store.get_applied_revision(msg["event_id"]) is None
    assert store.get_file(WORKSPACE, "src/a.py") is None
    assert store.list_conflicts(WORKSPACE) == []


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


def test_websocket_conflict_is_error_envelope(
    store: SyncStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HARNESS_SYNC_TOKEN", raising=False)
    base_sha = "c" * 64
    engine = FakeEngine(
        outcome=FileBatchResult(
            applied=0,
            revision=2,
            conflicts=[
                {
                    "path": "src/a.py",
                    "base_sha256": base_sha,
                    "actual_sha256": "b" * 64,
                }
            ],
        )
    )
    app = create_app(store=store, engine=engine)
    client = TestClient(app)
    msg = upsert_message(base_sha256=base_sha)

    with client.websocket_connect(f"/ws/sync/{WORKSPACE}") as websocket:
        websocket.send_json(msg)
        error = websocket.receive_json()

    assert error["operation"] == "ERROR"
    assert error["code"] == "sync_conflict"
    assert store.get_applied_revision(msg["event_id"]) is None
    assert len(store.list_conflicts(WORKSPACE)) == 1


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
    assert pushed["base_sha256"] is None
    assert base64.b64decode(pushed["patch_or_content"]["data_b64"]) == payload
    validate_message(pushed)


def test_notify_cloud_change_upsert_uses_previous_hash_as_base(
    store: SyncStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HARNESS_SYNC_TOKEN", raising=False)
    old = b"old cloud contents\n"
    new = b"new cloud contents\n"
    store.upsert_file(
        WORKSPACE,
        "src/a.py",
        sha256=hashlib.sha256(old).hexdigest(),
        size=len(old),
        mode=0o644,
    )
    engine = FakeEngine(files={"src/a.py": new})
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    with client.websocket_connect(f"/ws/sync/{WORKSPACE}") as websocket:
        response = client.post(
            "/internal/notify_cloud_change",
            json={"workspace_id": WORKSPACE, "changed_paths": ["src/a.py"]},
        )
        assert response.status_code == 200
        pushed = websocket.receive_json()

    assert pushed["operation"] == "UPSERT"
    assert pushed["sha256"] == hashlib.sha256(new).hexdigest()
    assert pushed["base_sha256"] == hashlib.sha256(old).hexdigest()
    assert base64.b64decode(pushed["patch_or_content"]["data_b64"]) == new
    validate_message(pushed)


@pytest.mark.parametrize(
    "bad_path",
    [
        "../etc/passwd",
        "/etc/passwd",
        "C:/windows/win.ini",
        "dir\\a.py",
        "a\x00.py",
    ],
)
def test_notify_cloud_change_rejects_path_escape_before_read(
    store: SyncStore, monkeypatch: pytest.MonkeyPatch, bad_path: str
) -> None:
    monkeypatch.delenv("HARNESS_SYNC_TOKEN", raising=False)
    engine = FakeEngine()
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    response = client.post(
        "/internal/notify_cloud_change",
        json={"workspace_id": WORKSPACE, "changed_paths": [bad_path]},
    )

    assert response.status_code == 400
    assert response.json()["code"] == "path_escape"
    assert engine.read_calls == []


def test_notify_cloud_change_missing_file_pushes_delete(
    store: SyncStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HARNESS_SYNC_TOKEN", raising=False)
    engine = FakeEngine(missing={"src/gone.py"})
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    with client.websocket_connect(f"/ws/sync/{WORKSPACE}") as websocket:
        response = client.post(
            "/internal/notify_cloud_change",
            json={"workspace_id": WORKSPACE, "changed_paths": ["src/gone.py"]},
        )
        assert response.status_code == 200
        assert response.json()["notified"] == 1
        pushed = websocket.receive_json()

    assert pushed["operation"] == "DELETE"
    assert pushed["path"] == "src/gone.py"
    assert "patch_or_content" not in pushed
    assert engine.read_calls == ["src/gone.py"]
    assert store.get_file(WORKSPACE, "src/gone.py") is None
    validate_message(pushed)


def test_notify_cloud_change_delete_uses_previous_hash_as_base(
    store: SyncStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HARNESS_SYNC_TOKEN", raising=False)
    old_sha = hashlib.sha256(b"deleted\n").hexdigest()
    store.upsert_file(
        WORKSPACE, "src/gone.py", sha256=old_sha, size=8, mode=0o644
    )
    engine = FakeEngine(missing={"src/gone.py"})
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    with client.websocket_connect(f"/ws/sync/{WORKSPACE}") as websocket:
        response = client.post(
            "/internal/notify_cloud_change",
            json={"workspace_id": WORKSPACE, "changed_paths": ["src/gone.py"]},
        )
        assert response.status_code == 200
        pushed = websocket.receive_json()

    assert pushed["operation"] == "DELETE"
    assert pushed["base_sha256"] == old_sha
    assert store.get_file(WORKSPACE, "src/gone.py") is None
    validate_message(pushed)


def test_gateway_delete_conflict_is_persisted_and_listed(
    store: SyncStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HARNESS_SYNC_TOKEN", raising=False)
    engine = FakeEngine(files={"src/a.py": CONTENT})
    app = create_app(store=store, engine=engine)
    client = TestClient(app)
    base_sha = "f" * 64
    msg = delete_message(path="src/a.py", base_sha256=base_sha)

    with client.websocket_connect(f"/ws/sync/{WORKSPACE}") as websocket:
        websocket.send_json(msg)
        error = websocket.receive_json()

    assert error["operation"] == "ERROR"
    assert error["code"] == "sync_conflict"
    response = client.get(f"/internal/conflicts/{WORKSPACE}")
    assert response.status_code == 200
    conflicts = response.json()["conflicts"]
    assert len(conflicts) == 1
    assert conflicts[0]["path"] == "src/a.py"
    assert conflicts[0]["local_sha256"] == base_sha
    assert conflicts[0]["remote_sha256"] == CONTENT_SHA
    assert conflicts[0]["base_sha256"] == base_sha
    assert store.get_applied_revision(msg["event_id"]) is None


def test_notify_cloud_change_chunks_large_file(
    store: SyncStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HARNESS_SYNC_TOKEN", raising=False)
    payload = b"Z" * (6 * 1024 * 1024 + 12345)
    digest = _sha(payload)
    engine = FakeEngine(files={"big.bin": payload})
    app = create_app(store=store, engine=engine)
    client = TestClient(app)

    with client.websocket_connect(f"/ws/sync/{WORKSPACE}") as websocket:
        response = client.post(
            "/internal/notify_cloud_change",
            json={"workspace_id": WORKSPACE, "changed_paths": ["big.bin"]},
        )
        assert response.status_code == 200

        assembled = bytearray()
        frames = 0
        while len(assembled) < len(payload):
            frames += 1
            assert frames <= 64
            pushed = websocket.receive_json()
            assert pushed["operation"] == "UPSERT"
            assert pushed["path"] == "big.bin"
            assert pushed["sha256"] == digest
            content = pushed["patch_or_content"]
            assert content["kind"] == "chunks"
            assert content["chunk_size"] == 262144
            assert content["full_sha256"] == digest
            encoded = json.dumps(
                pushed, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
            assert len(encoded) <= 8 * 1024 * 1024
            for chunk in content["chunks"]:
                piece = base64.b64decode(chunk["data_b64"])
                assert len(piece) <= 262144
                assert chunk["offset"] == len(assembled)
                assert chunk["sha256"] == _sha(piece)
                assembled.extend(piece)

    assert bytes(assembled) == payload
    assert frames >= 2
    indexed = store.get_file(WORKSPACE, "big.bin")
    assert indexed is not None
    assert indexed["sha256"] == digest


@pytest.mark.asyncio
async def test_notify_cloud_change_rejects_file_over_100_mib(
    store: SyncStore,
) -> None:
    data = b"Q" * (100 * 1024 * 1024 + 1)
    engine = FakeEngine(files={"huge.bin": data})
    gateway = SyncGateway(store, engine)
    manager = ConnectionManager()
    socket = _RecordingWebSocket()
    connection = await manager.connect(WORKSPACE, socket)
    gateway.connections = manager
    try:
        with pytest.raises(HarnessError) as excinfo:
            await gateway.notify_cloud_change(WORKSPACE, ["huge.bin"])
        assert excinfo.value.code == "quota_exceeded"
        assert excinfo.value.detail["limit"] == 100 * 1024 * 1024
        assert socket.messages == []
        assert store.get_file(WORKSPACE, "huge.bin") is None
    finally:
        await manager.disconnect(WORKSPACE, connection)


@pytest.mark.asyncio
async def test_dead_connection_does_not_block_live_delivery() -> None:
    manager = ConnectionManager(queue_size=1)
    dead = await manager.connect(WORKSPACE, _DeadWebSocket())
    live_socket = _RecordingWebSocket()
    live = await manager.connect(WORKSPACE, live_socket)

    # The dead sender exits on its first send and marks itself closed.
    await manager.send(dead, {"stale": 0})
    await asyncio.wait_for(dead.closed.wait(), timeout=1)

    # Fill the dead connection's backlog using the public send path. A closed
    # connection must reject the item instead of blocking later producers.
    await manager.send(dead, {"stale": 1})

    delivered = await asyncio.wait_for(
        manager.broadcast(WORKSPACE, {"n": 1}), timeout=1
    )
    await asyncio.wait_for(live_socket.received.wait(), timeout=1)

    assert delivered == 1
    assert live_socket.messages[-1] == {"n": 1}
    assert manager.count(WORKSPACE) == 1

    await manager.disconnect(WORKSPACE, live)


@pytest.mark.asyncio
async def test_zero_byte_file_uploads_successfully(store: SyncStore) -> None:
    engine = FakeEngine()
    gateway = SyncGateway(store, engine)
    msg = upsert_message(path="empty.txt", content=b"")

    ack = await gateway.handle_message(WORKSPACE, msg)

    assert ack["operation"] == "SYNC_ACK"
    assert engine.calls == 1
    op = engine.batches[msg["msg_id"]][0]
    assert op["sha256"] == _sha(b"")
    assert op["patch_or_content"]["data_b64"] == ""
    stored = store.get_file(WORKSPACE, "empty.txt")
    assert stored is not None
    assert stored["sha256"] == _sha(b"")
    assert stored["size"] == 0


@pytest.mark.asyncio
async def test_absent_base_upsert_onto_existing_cloud_is_conflict(
    store: SyncStore,
) -> None:
    engine = FakeEngine(files={"src/a.py": CONTENT})
    gateway = SyncGateway(store, engine)
    msg = upsert_message(path="src/a.py", content=b"edge divergent\n")

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, msg)

    assert excinfo.value.code == "sync_conflict"
    assert excinfo.value.detail["actual_sha256"] == CONTENT_SHA
    assert excinfo.value.detail["base_sha256"] is None
    assert engine.calls == 0
    conflicts = store.list_conflicts(WORKSPACE)
    assert len(conflicts) == 1
    assert conflicts[0]["local_sha256"] is None
    assert conflicts[0]["remote_sha256"] == CONTENT_SHA


@pytest.mark.asyncio
async def test_absent_base_delete_of_existing_cloud_is_conflict(
    store: SyncStore,
) -> None:
    engine = FakeEngine(files={"src/a.py": CONTENT})
    gateway = SyncGateway(store, engine)
    msg = delete_message(path="src/a.py")

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, msg)

    assert excinfo.value.code == "sync_conflict"
    assert excinfo.value.detail["actual_sha256"] == CONTENT_SHA
    assert engine.calls == 0
    conflicts = store.list_conflicts(WORKSPACE)
    assert len(conflicts) == 1
    assert conflicts[0]["local_sha256"] is None
    assert conflicts[0]["remote_sha256"] == CONTENT_SHA


@pytest.mark.asyncio
async def test_workspace_quota_rejects_before_engine_apply(
    store: SyncStore,
) -> None:
    engine = FakeEngine()
    gateway = SyncGateway(store, engine, workspace_quota_bytes=4)
    msg = upsert_message(path="big.txt", content=b"12345")

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, msg)

    assert excinfo.value.code == "quota_exceeded"
    assert excinfo.value.detail["limit"] == 4
    assert engine.calls == 0
    assert store.get_applied_revision(msg["event_id"]) is None


@pytest.mark.asyncio
async def test_on_applied_receives_metadata_only_on_upsert_and_delete(
    store: SyncStore,
) -> None:
    applied: list[tuple[str, dict]] = []

    async def callback(workspace_id: str, payload: dict) -> None:
        applied.append((workspace_id, dict(payload)))

    engine = FakeEngine(files={"src/a.py": CONTENT})
    gateway = SyncGateway(store, engine, on_applied=callback)
    store.upsert_file(
        WORKSPACE,
        "src/a.py",
        sha256=CONTENT_SHA,
        size=len(CONTENT),
        mode=0o644,
    )
    upsert = upsert_message(
        path="src/a.py", content=b"v2\n", base_sha256=CONTENT_SHA
    )
    delete = delete_message(path="src/a.py", base_sha256=CONTENT_SHA)

    upsert_ack = await gateway.handle_message(WORKSPACE, upsert)
    delete_ack = await gateway.handle_message(WORKSPACE, delete)

    assert upsert_ack["operation"] == "SYNC_ACK"
    assert delete_ack["operation"] == "SYNC_ACK"
    assert applied == [
        (
            WORKSPACE,
            {
                "op": "UPSERT",
                "path": "src/a.py",
                "revision": 1,
                "batch_id": upsert["msg_id"],
            },
        ),
        (
            WORKSPACE,
            {
                "op": "DELETE",
                "path": "src/a.py",
                "revision": 2,
                "batch_id": delete["msg_id"],
            },
        ),
    ]
    for _, payload in applied:
        assert set(payload) == {"op", "path", "revision", "batch_id"}
        assert "data_b64" not in json.dumps(payload)
        assert "patch_or_content" not in payload


@pytest.mark.asyncio
async def test_on_applied_not_called_on_conflict_or_apply_failure(
    store: SyncStore,
) -> None:
    applied: list[tuple[str, dict]] = []

    def callback(workspace_id: str, payload: dict) -> None:
        applied.append((workspace_id, dict(payload)))

    conflict_engine = FakeEngine(files={"src/a.py": CONTENT})
    conflict_gateway = SyncGateway(
        store, conflict_engine, on_applied=callback
    )
    with pytest.raises(HarnessError) as conflict:
        await conflict_gateway.handle_message(
            WORKSPACE, upsert_message(path="src/a.py", content=b"edge\n")
        )
    assert conflict.value.code == "sync_conflict"

    failure = {"path": "src/a.py", "error": "disk full"}
    failed_engine = FakeEngine(
        outcome=FileBatchResult(applied=0, revision=3, failed=[failure])
    )
    failed_gateway = SyncGateway(store, failed_engine, on_applied=callback)
    with pytest.raises(HarnessError) as failure_error:
        await failed_gateway.handle_message(WORKSPACE, upsert_message())

    assert failure_error.value.code == "sync_apply_failed"
    assert applied == []


@pytest.mark.asyncio
async def test_on_applied_failure_does_not_fail_the_ack(
    store: SyncStore,
) -> None:
    async def callback(workspace_id: str, payload: dict) -> None:
        await asyncio.sleep(0)
        raise RuntimeError("trace recorder down")

    engine = FakeEngine()
    gateway = SyncGateway(store, engine, on_applied=callback)
    msg = upsert_message()

    ack = await gateway.handle_message(WORKSPACE, msg)

    assert ack["operation"] == "SYNC_ACK"
    assert ack["applied_revision"] == 1
    assert engine.calls == 1
    assert store.get_applied_revision(msg["event_id"]) == 1


class _TransientEngine(FakeEngine):
    """Fake engine that fails the first apply, then succeeds."""

    async def apply_file_batch(
        self, workspace_id: str, batch_id: str, ops: list[dict]
    ) -> FileBatchResult:
        if self.calls == 0:
            self.calls += 1
            raise HarnessError(
                "engine_unavailable", "transient apply failure", retryable=True
            )
        return await super().apply_file_batch(workspace_id, batch_id, ops)


@pytest.mark.asyncio
async def test_retryable_engine_failure_keeps_chunk_buffer(
    store: SyncStore,
) -> None:
    data = b"A" * (262144 + 1000)
    engine = _TransientEngine()
    gateway = SyncGateway(store, engine)
    content = chunks_content(data)
    content["total_size"] = len(data)
    msg = upsert_patch_message(path="bin/blob.bin", content=content)

    with pytest.raises(HarnessError) as excinfo:
        await gateway.handle_message(WORKSPACE, msg)
    assert excinfo.value.code == "engine_unavailable"
    assert store.get_applied_revision(msg["event_id"]) is None

    acks = await gateway.handle_message(WORKSPACE, msg)

    assert isinstance(acks, list)
    assert acks[0]["operation"] == "SYNC_ACK"
    op = engine.batches[msg["event_id"]][0]
    assert base64.b64decode(op["patch_or_content"]["data_b64"]) == data
    assert store.get_applied_revision(msg["event_id"]) is not None


def test_create_app_fails_closed_without_token(store: SyncStore) -> None:
    with pytest.raises(RuntimeError, match="HARNESS_SYNC_TOKEN"):
        create_app(store=store, engine=FakeEngine(), token="", allow_insecure=False)


def test_create_app_allows_explicit_insecure_dev_mode(store: SyncStore) -> None:
    app = create_app(
        store=store, engine=FakeEngine(), token="", allow_insecure=True
    )

    assert app.state.sync_token == ""


def test_module_gateway_requires_persistent_sync_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from workspace.sync_server import _build_module_app

    monkeypatch.delenv("HARNESS_SYNC_DB", raising=False)

    with pytest.raises(RuntimeError, match="HARNESS_SYNC_DB"):
        _build_module_app()
