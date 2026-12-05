"""Cloud sync gateway: single writer through workspace-engine + ACK.

The gateway accepts edge envelopes over a WebSocket, validates them, and applies
file writes exclusively through ``WorkspaceEngineClient.apply_file_batch``.  It
never writes ``/data/workspaces`` itself and never treats its own revision as
authoritative; ``SyncStore`` only mirrors the revision returned by the engine.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import inspect
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Callable, Protocol

import jsonschema
import patch_ng
from fastapi import APIRouter, Depends, FastAPI, Header, Request, WebSocket
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from proto import validate_message

from .engine_client import EngineClient
from .models import FileBatchResult, HarnessError
from .paths import (
    assert_workspace_id,
    is_reparse_point,
    pinned_root,
    safe_relative_path,
)
from .sync_store import SyncStore

logger = logging.getLogger(__name__)

MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_FILE_BYTES = 100 * 1024 * 1024
DEFAULT_WORKSPACE_QUOTA_BYTES = 10 * 1024 * 1024 * 1024
CHUNK_SIZE = 262144
# Conservative number of 256 KiB chunks per outbound frame: ~5 MiB raw,
# ~6.7 MiB after base64, safely under the 8 MiB frame limit.
CHUNKS_PER_FRAME = 20
CHUNK_BUFFER_TTL_SEC = 300.0
MAX_CHUNK_BUFFERS = 8
DEFAULT_WORKSPACES_ROOT = "/data/workspaces"
DEFAULT_SEND_QUEUE_SIZE = 64
WORKSPACE_ID_PATTERN = r"^[a-zA-Z0-9_-]{1,64}$"
_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
# patch-ng applies hunks on disk and temporarily changes the process working
# directory; serialise the rare diff application to keep it isolated.
_DIFF_LOCK = threading.Lock()


class WorkspaceEngineClient(Protocol):
    async def apply_file_batch(
        self, workspace_id: str, batch_id: str, ops: list[dict]
    ) -> FileBatchResult: ...

    async def read_file(self, workspace_id: str, rel_path: str) -> bytes: ...

    async def list_files(self, workspace_id: str) -> list[dict]: ...

    async def create_checkpoint(self, workspace_id: str, step_id: str) -> str: ...


class NotifyCloudChangeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(pattern=WORKSPACE_ID_PATTERN)
    changed_paths: list[str] = Field(default_factory=list)


class _Connection:
    """One WebSocket with a bounded outbound queue."""

    def __init__(self, websocket: WebSocket, queue_size: int) -> None:
        self.websocket = websocket
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=queue_size)
        self.closed = asyncio.Event()
        self.sender_task = asyncio.create_task(self._send_loop())

    async def _send_loop(self) -> None:
        try:
            while True:
                payload = await self.queue.get()
                try:
                    await self.websocket.send_json(payload)
                except Exception:
                    # The receive loop owns cleanup; a dead socket ends the
                    # sender and wakes any producers blocked on the queue.
                    return
                finally:
                    self.queue.task_done()
        finally:
            self.closed.set()

    async def enqueue(self, payload: dict[str, Any]) -> bool:
        """Offer a frame, returning False if the connection closed first."""
        if self.closed.is_set():
            return False
        put_task = asyncio.create_task(self.queue.put(payload))
        closed_task = asyncio.create_task(self.closed.wait())
        try:
            await asyncio.wait(
                {put_task, closed_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (put_task, closed_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(put_task, closed_task, return_exceptions=True)
        return put_task.done() and not put_task.cancelled()


class ConnectionManager:
    """Tracks connections per workspace and applies queue backpressure."""

    def __init__(self, queue_size: int = DEFAULT_SEND_QUEUE_SIZE) -> None:
        self.queue_size = queue_size
        self._connections: dict[str, set[_Connection]] = {}

    async def connect(self, workspace_id: str, websocket: WebSocket) -> _Connection:
        connection = _Connection(websocket, self.queue_size)
        self._connections.setdefault(workspace_id, set()).add(connection)
        return connection

    def _remove(self, workspace_id: str, connection: _Connection) -> None:
        connections = self._connections.get(workspace_id)
        if connections is not None:
            connections.discard(connection)
            if not connections:
                self._connections.pop(workspace_id, None)

    async def disconnect(self, workspace_id: str, connection: _Connection) -> None:
        self._remove(workspace_id, connection)
        connection.sender_task.cancel()
        with suppress(asyncio.CancelledError):
            await connection.sender_task

    async def send(self, connection: _Connection, payload: dict[str, Any]) -> bool:
        # Bounded queue: a slow client blocks the producer instead of dropping
        # frames, but a closed connection never blocks.
        return await connection.enqueue(payload)

    async def broadcast(self, workspace_id: str, payload: dict[str, Any]) -> int:
        connections = list(self._connections.get(workspace_id, ()))
        delivered = 0
        for connection in connections:
            if connection.closed.is_set() or not await connection.enqueue(payload):
                self._remove(workspace_id, connection)
                continue
            delivered += 1
        return delivered

    def count(self, workspace_id: str) -> int:
        return len(self._connections.get(workspace_id, ()))


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sync_token() -> str:
    return os.environ.get("HARNESS_SYNC_TOKEN") or ""


def _authorized(
    authorization: str | None,
    query_token: str | None = None,
    expected_token: str | None = None,
) -> bool:
    expected = _sync_token() if expected_token is None else expected_token
    if not expected:
        return True
    candidates: list[str] = []
    if authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer" and value:
            candidates.append(value)
    if query_token:
        candidates.append(query_token)
    return any(
        candidate and hmac.compare_digest(candidate, expected)
        for candidate in candidates
    )


def require_bearer(
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
) -> None:
    if not _authorized(authorization):
        raise HarnessError("auth_failed", "invalid or missing bearer token")


def _validation_detail(exc: jsonschema.ValidationError) -> dict[str, Any]:
    return {
        "errors": [
            {
                "path": [str(part) for part in exc.path],
                "message": exc.message,
                "validator": exc.validator,
            }
        ]
    }


def _error_envelope(
    exc: HarnessError,
    workspace_id: str,
    msg: dict | None = None,
    *,
    ack_msg_id: str | None = None,
    event_id: str | None = None,
    msg_id: str | None = None,
) -> dict[str, Any]:
    source = msg if isinstance(msg, dict) else {}
    payload: dict[str, Any] = {
        "msg_id": msg_id or str(uuid.uuid4()),
        "workspace_id": workspace_id or str(source.get("workspace_id") or ""),
        "device_id": str(source.get("device_id") or "cloud-gateway"),
        "revision": source.get("revision", 0)
        if isinstance(source.get("revision", 0), int)
        else 0,
        "operation": "ERROR",
        "code": exc.code,
        "message": exc.message,
        "detail": exc.detail,
        "timestamp": _utc_timestamp(),
    }
    ack = ack_msg_id or source.get("msg_id")
    if ack:
        payload["ack_msg_id"] = str(ack)
    event = event_id or source.get("event_id")
    if event:
        payload["event_id"] = str(event)
    if exc.retryable:
        payload["retryable"] = True
    return payload


def _status_for(code: str) -> int:
    if code == "auth_failed":
        return 401
    if code.endswith("_not_found"):
        return 404
    if code in {"workspace_busy", "sync_conflict"}:
        return 409
    if code == "quota_exceeded":
        return 413
    if code in {
        "engine_unavailable",
        "engine_sync_failed",
        "checkpoint_failed",
        "sync_apply_failed",
    }:
        return 503
    if code == "internal_error":
        return 500
    return 400


def sync_http_status(code: str) -> int:
    """HTTP status for a sync ``HarnessError`` code.

    The co-hosted control plane delegates sync-prefixed routes to this mapping
    so a mounted gateway keeps the same status semantics as the standalone app.
    """
    return _status_for(code)


def _default_workspaces_root() -> str:
    return os.environ.get("HARNESS_WORKSPACES_ROOT", DEFAULT_WORKSPACES_ROOT)


def resolve_workspace_path(
    workspace_id: str,
    rel_path: str,
    workspaces_root: str | os.PathLike[str] | None = None,
) -> Path:
    """Pin an edge-supplied relative path under the workspace root.

    Reuses the Phase 1 containment helpers so absolute paths, drive prefixes,
    backslashes, NUL bytes, ``..`` segments, reserved engine directories and
    symlink/reparse escapes all raise ``HarnessError("path_escape")``.  The
    gateway calls this before every engine read/write; it never writes the
    workspace itself.
    """
    assert_workspace_id(workspace_id)
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise HarnessError("path_escape", "path must be a non-empty string")
    if "\x00" in rel_path:
        raise HarnessError("path_escape", "path must not contain NUL")
    if "\\" in rel_path:
        raise HarnessError(
            "path_escape", f"backslashes are not allowed: {rel_path!r}"
        )
    if rel_path.startswith("/") or re.match(r"^[a-zA-Z]:", rel_path):
        raise HarnessError(
            "path_escape", f"absolute paths are not allowed: {rel_path!r}"
        )

    root = pinned_root(
        workspaces_root if workspaces_root is not None else _default_workspaces_root()
    )
    workspace = root / workspace_id
    if os.path.lexists(workspace):
        if is_reparse_point(workspace):
            raise HarnessError(
                "path_escape",
                f"workspace {workspace_id!r} is a symlink or reparse point",
            )
        root_real = Path(os.path.realpath(root))
        real_workspace = Path(os.path.realpath(workspace))
        if not workspace.is_dir() or real_workspace.parent != root_real:
            raise HarnessError(
                "path_escape", f"workspace {workspace_id!r} escapes pinned root"
            )
    try:
        return safe_relative_path(workspace, rel_path)
    except HarnessError as exc:
        if exc.code == "invalid_argument":
            raise HarnessError("path_escape", exc.message) from exc
        raise


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _frame_size(msg: dict) -> int:
    try:
        payload = json.dumps(msg, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError):
        return 0
    return len(payload.encode("utf-8"))


def _decode_full_content(content: dict, expected_sha: str) -> bytes:
    data_b64 = content.get("data_b64")
    if not isinstance(data_b64, str):
        raise HarnessError("sync_protocol_invalid", "full content requires data_b64")
    try:
        data = base64.b64decode(data_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HarnessError(
            "sync_protocol_invalid",
            "data_b64 is not valid base64",
            detail={"cause": str(exc)},
        ) from exc
    if len(data) > MAX_FILE_BYTES:
        raise HarnessError(
            "quota_exceeded",
            "file exceeds the 100 MiB sync limit",
            detail={"size": len(data), "limit": MAX_FILE_BYTES},
        )
    digest = _sha256_hex(data)
    declared = content.get("sha256")
    if declared is not None and str(declared).lower() != digest:
        raise HarnessError(
            "sync_protocol_invalid",
            "sha256 mismatch",
            detail={"expected": declared, "actual": digest},
        )
    if expected_sha.lower() != digest:
        raise HarnessError(
            "sync_protocol_invalid",
            "sha256 mismatch",
            detail={"expected": expected_sha, "actual": digest},
        )
    return data


def _assemble_chunks(content: dict, expected_sha: str) -> bytes:
    chunk_size = content.get("chunk_size")
    if (
        not isinstance(chunk_size, int)
        or isinstance(chunk_size, bool)
        or chunk_size != CHUNK_SIZE
    ):
        raise HarnessError(
            "sync_protocol_invalid",
            f"chunks require chunk_size={CHUNK_SIZE}",
            detail={"chunk_size": chunk_size},
        )
    chunks = content.get("chunks")
    if not isinstance(chunks, list) or not chunks:
        raise HarnessError(
            "sync_protocol_invalid", "chunks content requires a non-empty chunks list"
        )

    buffer = bytearray()
    for index, chunk in enumerate(chunks):
        if not isinstance(chunk, dict):
            raise HarnessError(
                "sync_protocol_invalid",
                "chunk must be an object",
                detail={"index": index},
            )
        offset = chunk.get("offset")
        if not isinstance(offset, int) or isinstance(offset, bool):
            raise HarnessError(
                "sync_protocol_invalid",
                "chunk offset must be an integer",
                detail={"index": index, "offset": offset},
            )
        if offset != len(buffer):
            raise HarnessError(
                "sync_protocol_invalid",
                "chunk offsets must be contiguous from 0 without gaps or overlap",
                detail={
                    "index": index,
                    "expected_offset": len(buffer),
                    "actual_offset": offset,
                },
            )
        data_b64 = chunk.get("data_b64")
        if not isinstance(data_b64, str):
            raise HarnessError(
                "sync_protocol_invalid",
                "chunk requires data_b64",
                detail={"index": index},
            )
        try:
            data = base64.b64decode(data_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HarnessError(
                "sync_protocol_invalid",
                "chunk data_b64 is not valid base64",
                detail={"index": index, "cause": str(exc)},
            ) from exc
        if len(data) > chunk_size:
            raise HarnessError(
                "sync_protocol_invalid",
                f"chunk exceeds the {CHUNK_SIZE} byte limit",
                detail={"index": index, "size": len(data), "limit": chunk_size},
            )
        declared = chunk.get("sha256")
        if not isinstance(declared, str) or not _HEX64.match(declared):
            raise HarnessError(
                "sync_protocol_invalid",
                "chunk requires a 64 hex sha256",
                detail={"index": index},
            )
        actual = _sha256_hex(data)
        if declared.lower() != actual:
            raise HarnessError(
                "sync_protocol_invalid",
                "chunk sha256 mismatch",
                detail={"index": index, "expected": declared, "actual": actual},
            )
        buffer.extend(data)
        if len(buffer) > MAX_FILE_BYTES:
            raise HarnessError(
                "quota_exceeded",
                "file exceeds the 100 MiB sync limit",
                detail={"size": len(buffer), "limit": MAX_FILE_BYTES},
            )

    digest = _sha256_hex(bytes(buffer))
    declared_full = content.get("full_sha256")
    if not isinstance(declared_full, str) or not _HEX64.match(declared_full):
        raise HarnessError(
            "sync_protocol_invalid", "chunks require full_sha256"
        )
    if declared_full.lower() != digest or expected_sha.lower() != digest:
        raise HarnessError(
            "sync_protocol_invalid",
            "assembled full_sha256 mismatch",
            detail={
                "expected": expected_sha,
                "declared_full_sha256": declared_full,
                "actual": digest,
            },
        )
    return bytes(buffer)


def _chunks_payload(data: bytes) -> dict[str, Any]:
    """Build a spec-shaped ``chunks`` payload for outbound pushes."""
    chunks: list[dict[str, Any]] = []
    for offset in range(0, len(data), CHUNK_SIZE):
        piece = data[offset : offset + CHUNK_SIZE]
        chunks.append(
            {
                "offset": offset,
                "sha256": _sha256_hex(piece),
                "data_b64": base64.b64encode(piece).decode("ascii"),
            }
        )
    return {
        "kind": "chunks",
        "chunk_size": CHUNK_SIZE,
        "full_sha256": _sha256_hex(data),
        "chunks": chunks,
    }


def _apply_unified_diff(current: bytes, diff_text: str) -> bytes:
    """Apply a single-file unified diff in an isolated temp directory."""
    patch = patch_ng.fromstring(diff_text.encode("utf-8"))
    if not isinstance(patch, patch_ng.PatchSet) or len(patch.items) != 1:
        raise ValueError("unified diff must modify exactly one file")
    item = patch.items[0]
    source = item.source or b""
    target = item.target or b""
    if b"/dev/null" in source or b"/dev/null" in target:
        raise ValueError("unified diff must modify an existing file")
    if getattr(item, "mode", None) == "rename":
        raise ValueError("unified diff must not rename files")
    # Rewrite the headers to a controlled name so a hostile diff can never
    # address a path outside the temp directory.
    item.source = b"a/target"
    item.target = b"b/target"
    with _DIFF_LOCK:
        previous_cwd = os.getcwd()
        with tempfile.TemporaryDirectory(prefix="harness-diff-") as tmp:
            try:
                target_path = Path(tmp) / "target"
                target_path.write_bytes(current)
                applied = patch.apply(strip=1, root=tmp, fuzz=False)
                if not applied or not target_path.is_file():
                    raise ValueError("unified diff did not apply")
                return target_path.read_bytes()
            finally:
                # patch-ng changes the process cwd and does not restore it when
                # it raises; restore before the temp dir is removed.
                os.chdir(previous_cwd)


def _canonical_relative_path(rel_path: str) -> str:
    """Canonicalise a validated path (``a/./b`` -> ``a/b``)."""
    parts: list[str] = []
    for part in rel_path.strip().replace("\\", "/").split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            raise HarnessError(
                "path_escape", f"path must not contain '..': {rel_path!r}"
            )
        parts.append(part)
    if not parts:
        raise HarnessError("path_escape", f"path must point to a file: {rel_path!r}")
    return "/".join(parts)


_RESERVED_SEGMENTS = frozenset({".git", ".harness_git"})


def _manifest_path(raw: object) -> str:
    """Validate a path that appears in a manifest (no filesystem access)."""
    if not isinstance(raw, str):
        raise HarnessError("sync_protocol_invalid", "manifest path must be a string")
    if not raw or "\x00" in raw or "\\" in raw:
        raise HarnessError(
            "path_escape", f"manifest path must be a POSIX relative path: {raw!r}"
        )
    if raw.startswith("/") or re.match(r"^[a-zA-Z]:", raw):
        raise HarnessError(
            "path_escape", f"manifest path must be relative: {raw!r}"
        )
    canonical = _canonical_relative_path(raw)
    if any(part in _RESERVED_SEGMENTS for part in canonical.split("/")):
        raise HarnessError(
            "path_escape", f"manifest path targets a reserved directory: {raw!r}"
        )
    return canonical


def _normalise_manifest(manifest: object) -> list[dict[str, Any]]:
    """Validate and normalise a protocol manifest array into canonical entries."""
    if not isinstance(manifest, list):
        raise HarnessError("sync_protocol_invalid", "manifest must be an array")
    entries: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(manifest):
        if not isinstance(item, dict):
            raise HarnessError(
                "sync_protocol_invalid",
                "manifest entry must be an object",
                detail={"index": index},
            )
        path = _manifest_path(item.get("path"))
        sha = item.get("sha256") or ""
        if sha and (not isinstance(sha, str) or not _HEX64.match(sha)):
            raise HarnessError(
                "sync_protocol_invalid",
                "manifest sha256 must be 64 hex characters",
                detail={"path": path},
            )
        base = item.get("last_synced_sha256") or ""
        if base and (not isinstance(base, str) or not _HEX64.match(base)):
            raise HarnessError(
                "sync_protocol_invalid",
                "manifest last_synced_sha256 must be 64 hex characters",
                detail={"path": path},
            )
        deleted = bool(item.get("deleted")) or not sha
        size = item.get("size", 0)
        mode = item.get("mode", 0)
        entries[path] = {
            "path": path,
            "sha256": "" if deleted else str(sha),
            "last_synced_sha256": str(base),
            "deleted": deleted,
            "size": int(size) if isinstance(size, int) and not isinstance(size, bool) else 0,
            "mode": int(mode) if isinstance(mode, int) and not isinstance(mode, bool) else 0,
        }
    return [entries[path] for path in sorted(entries)]


def manifest_root(entries: list[dict[str, Any]]) -> str:
    """Compute the §7.1.3 Merkle root over canonical manifest entries."""
    digest = hashlib.sha256()
    for entry in sorted(entries, key=lambda item: item["path"]):
        sha = "" if entry.get("deleted") else str(entry.get("sha256") or "")
        digest.update(entry["path"].encode("utf-8"))
        digest.update(b"\x00")
        digest.update(sha.encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _store_manifest(store: SyncStore | None, workspace_id: str) -> list[dict[str, Any]]:
    """Build the cloud-side manifest from the gateway's mirrored index."""
    if store is None:
        return []
    entries: dict[str, dict[str, Any]] = {}
    for item in store.list_files(workspace_id):
        entries[item["path"]] = {
            "path": item["path"],
            "sha256": item["sha256"],
            "last_synced_sha256": "",
            "deleted": False,
            "size": int(item["size"]),
            "mode": int(item["mode"]),
        }
    for item in store.list_tombstones(workspace_id):
        path = item["path"]
        if path in entries:
            continue
        entries[path] = {
            "path": path,
            "sha256": "",
            "last_synced_sha256": item.get("sha256") or "",
            "deleted": True,
            "size": 0,
            "mode": 0,
        }
    return [entries[path] for path in sorted(entries)]


def _plan_sync(
    local: list[dict[str, Any]], remote: list[dict[str, Any]]
) -> dict[str, Any]:
    """Port of the §7.1.4 three-way matrix used by the Go reconciler."""
    local_map = {entry["path"]: entry for entry in local}
    remote_map = {entry["path"]: entry for entry in remote}
    to_upload: list[str] = []
    to_download: list[str] = []
    conflicts: list[dict[str, Any]] = []

    for path in sorted(set(local_map) | set(remote_map)):
        l_entry = local_map.get(path)
        r_entry = remote_map.get(path)
        if l_entry is not None and r_entry is None:
            if not l_entry.get("deleted"):
                to_upload.append(path)
            continue
        if l_entry is None and r_entry is not None:
            if not r_entry.get("deleted"):
                to_download.append(path)
            continue
        assert l_entry is not None and r_entry is not None
        base = l_entry.get("last_synced_sha256") or ""
        local_deleted = bool(l_entry.get("deleted"))
        remote_deleted = bool(r_entry.get("deleted"))
        local_sha = "" if local_deleted else str(l_entry.get("sha256") or "")
        remote_sha = "" if remote_deleted else str(r_entry.get("sha256") or "")
        local_changed = local_deleted or local_sha != base
        remote_changed = remote_deleted or remote_sha != base
        if not local_changed and not remote_changed:
            continue
        if local_changed and not remote_changed:
            to_upload.append(path)
        elif not local_changed and remote_changed:
            to_download.append(path)
        elif not local_deleted and not remote_deleted and local_sha == remote_sha:
            continue
        elif local_deleted and remote_deleted:
            continue
        else:
            conflicts.append(
                {
                    "path": path,
                    "local_sha256": local_sha,
                    "remote_sha256": remote_sha,
                    "base_sha256": base,
                    "local_conflict_path": f"{path}.local.conflict",
                }
            )
    return {
        "to_upload": to_upload,
        "to_download": to_download,
        "conflicts": conflicts,
    }


def _error_body(exc: HarnessError, request: Request) -> dict[str, Any]:
    body: dict[str, Any] = {
        "code": exc.code,
        "message": exc.message,
        "detail": exc.detail,
        "trace_id": request.headers.get("X-Request-Id", ""),
    }
    if exc.retryable:
        body["retryable"] = True
    return body


class SyncGateway:
    """Validates edge messages and delegates every write to the engine."""

    def __init__(
        self,
        store: SyncStore | None,
        engine: WorkspaceEngineClient | None,
        checkpoint_on_sync: bool = False,
        workspaces_root: str | os.PathLike[str] | None = None,
        workspace_quota_bytes: int = DEFAULT_WORKSPACE_QUOTA_BYTES,
        on_applied: Callable[[str, dict[str, Any]], Any] | None = None,
    ) -> None:
        self.store = store
        self.engine = engine
        self.checkpoint_on_sync = checkpoint_on_sync
        self.workspaces_root = workspaces_root
        self.workspace_quota_bytes = int(workspace_quota_bytes)
        # Optional observability sink.  It receives metadata only and must never
        # be able to fail delivery: apply errors are logged and swallowed.
        self.on_applied = on_applied
        self.connections: ConnectionManager | None = None
        self._seeded_workspaces: set[str] = set()
        # Multi-frame chunk accumulation for edge -> cloud pushes:
        # event_id -> {path, full_sha256, total_size, chunks{offset: bytes},
        #              msg_ids[], base_sha256}
        self._chunk_buffers: dict[str, dict[str, Any]] = {}

    async def handle_message(
        self, workspace_id: str, msg: dict
    ) -> dict | list[dict] | None:
        if not isinstance(msg, dict):
            raise HarnessError("sync_protocol_invalid", "message must be a JSON object")

        if _frame_size(msg) > MAX_FRAME_BYTES:
            raise HarnessError(
                "sync_protocol_invalid",
                "frame exceeds the 8 MiB limit",
                detail={"limit": MAX_FRAME_BYTES},
            )

        # Containment is checked before schema validation so an escaping path
        # is always reported as ``path_escape`` rather than a generic schema
        # error, and before any engine read/write.
        preview_operation = msg.get("operation")
        preview_path = msg.get("path")
        if preview_operation in {"UPSERT", "DELETE", "CONFLICT"} and isinstance(
            preview_path, str
        ):
            resolve_workspace_path(
                workspace_id, preview_path, self.workspaces_root
            )

        try:
            validate_message(msg)
        except jsonschema.ValidationError as exc:
            raise HarnessError(
                "sync_protocol_invalid",
                "invalid sync envelope",
                detail=_validation_detail(exc),
            ) from exc

        if msg.get("workspace_id") != workspace_id:
            raise HarnessError(
                "sync_protocol_invalid",
                "workspace mismatch",
                detail={
                    "expected": workspace_id,
                    "actual": msg.get("workspace_id"),
                },
            )

        operation = msg.get("operation")
        if operation == "HELLO":
            return await self._handle_hello(workspace_id, msg)
        if operation == "SYNC_ACK":
            self._handle_sync_ack(workspace_id, msg)
            return None
        if operation == "CONFLICT":
            return self._handle_conflict(workspace_id, msg)
        if operation not in {"UPSERT", "DELETE"}:
            raise HarnessError(
                "sync_protocol_invalid",
                f"unsupported operation: {operation}",
            )

        event_id = msg["event_id"]
        if self.store is not None:
            previous = self.store.get_applied_revision(event_id)
            if previous is not None:
                # Idempotent replay: no second engine call, same revision.
                return self._ack(msg, workspace_id, previous)

        if self.engine is None:
            raise HarnessError(
                "engine_unavailable",
                "workspace engine client is not configured",
                retryable=True,
            )

        if operation == "DELETE":
            return await self._handle_delete(workspace_id, msg)
        return await self._handle_upsert(workspace_id, msg)

    async def _handle_upsert(
        self, workspace_id: str, msg: dict
    ) -> dict | list[dict] | None:
        content = msg.get("patch_or_content")
        if not isinstance(content, dict):
            raise HarnessError(
                "sync_protocol_invalid", "patch_or_content must be an object"
            )
        path = _canonical_relative_path(msg["path"])
        kind = content.get("kind", "full" if "data_b64" in content else "")
        expected_sha = msg["sha256"]
        base_for_op = msg.get("base_sha256")
        pending_acks: list[str] = []
        chunk_event_id: str | None = None

        if kind == "full":
            data = _decode_full_content(content, expected_sha)
        elif kind == "chunks":
            if content.get("total_size") is not None:
                collected = self._collect_chunks(workspace_id, msg, content, path)
                if collected is None:
                    return None
                data, pending_acks, chunk_base = collected
                chunk_event_id = msg["event_id"]
                base_for_op = content.get("base_sha256") or base_for_op or chunk_base
            else:
                data = _assemble_chunks(content, expected_sha)
        elif kind == "unified_diff":
            data, reason = await self._apply_diff_content(
                workspace_id, path, msg, content
            )
            if data is None:
                return self._fallback_ack(workspace_id, msg, reason)
            base_for_op = content.get("base_sha256") or base_for_op
        else:
            raise HarnessError(
                "sync_protocol_invalid",
                f"unsupported content kind: {kind!r}",
            )

        if len(data) > MAX_FILE_BYTES:
            raise HarnessError(
                "quota_exceeded",
                "file exceeds the 100 MiB sync limit",
                detail={"size": len(data), "limit": MAX_FILE_BYTES},
            )
        digest = _sha256_hex(data)
        if base_for_op is None:
            current = await self._read_optional(workspace_id, path)
            actual = None if current is None else _sha256_hex(current)
            if actual is not None and actual != digest:
                if self.store is not None:
                    self.store.add_conflict(
                        workspace_id,
                        msg["event_id"],
                        path=path,
                        local_sha256=None,
                        remote_sha256=actual,
                        base_sha256=None,
                        local_conflict_path=f"{path}.local.conflict",
                    )
                raise HarnessError(
                    "sync_conflict",
                    "create-only upsert would overwrite existing cloud content",
                    detail={
                        "path": path,
                        "base_sha256": None,
                        "actual_sha256": actual,
                        "incoming_sha256": digest,
                    },
                )
        self._check_workspace_quota(workspace_id, path, len(data))
        op = {
            "op": "UPSERT",
            "path": path,
            "sha256": digest,
            "base_sha256": base_for_op,
            # The engine always receives canonical full bytes; unified diffs and
            # chunks are resolved by the gateway.  This also means a diff is
            # never re-applied by the engine, which only speaks full/chunks.
            "patch_or_content": {
                "kind": "full",
                "sha256": digest,
                "data_b64": base64.b64encode(data).decode("ascii"),
            },
        }
        batch_id = msg["event_id"] if pending_acks else msg["msg_id"]
        ack = await self._apply_batch(workspace_id, msg, op, data, batch_id)
        if chunk_event_id is not None:
            # Only a successful apply may release the assembled chunk buffer.
            self._chunk_buffers.pop(chunk_event_id, None)
        if not pending_acks:
            return ack
        revision = ack["applied_revision"]
        acks: list[dict] = [ack]
        for ack_msg_id in pending_acks:
            if ack_msg_id == msg["msg_id"]:
                continue
            acks.append(
                self._ack({**msg, "msg_id": ack_msg_id}, workspace_id, revision)
            )
        return acks

    def _check_workspace_quota(
        self, workspace_id: str, path: str, incoming_size: int
    ) -> None:
        if self.store is None:
            return
        used = sum(int(item["size"]) for item in self.store.list_files(workspace_id))
        previous = self.store.get_file(workspace_id, path)
        if previous is not None:
            used -= int(previous["size"])
        if used + incoming_size > self.workspace_quota_bytes:
            raise HarnessError(
                "quota_exceeded",
                "workspace exceeds the sync quota",
                detail={
                    "workspace_id": workspace_id,
                    "used": used,
                    "incoming": incoming_size,
                    "limit": self.workspace_quota_bytes,
                },
            )

    def _prune_chunk_buffers(self) -> None:
        now = time.monotonic()
        for key, buffer in list(self._chunk_buffers.items()):
            if now - buffer["updated"] > CHUNK_BUFFER_TTL_SEC:
                self._chunk_buffers.pop(key, None)

    def _collect_chunks(
        self, workspace_id: str, msg: dict, content: dict, path: str
    ) -> tuple[bytes, list[str], str | None] | None:
        """Accumulate one multi-frame chunk push.

        Frames share ``event_id``; sequence metadata lives in
        ``patch_or_content`` (``total_size`` plus chunk offsets).  Returns None
        until the last byte is present, then the assembled bytes and every
        msg_id that must be ACKed.
        """
        event_id = msg["event_id"]
        full_sha = str(content.get("full_sha256") or "")
        expected_sha = str(msg["sha256"])
        if not _HEX64.match(full_sha) or full_sha.lower() != expected_sha.lower():
            raise HarnessError(
                "sync_protocol_invalid",
                "chunk frame full_sha256 must match envelope sha256",
            )
        total_size = content.get("total_size")
        if not isinstance(total_size, int) or isinstance(total_size, bool) or total_size < 0:
            raise HarnessError(
                "sync_protocol_invalid", "chunk frames require an integer total_size"
            )
        if total_size > MAX_FILE_BYTES:
            raise HarnessError(
                "quota_exceeded",
                "file exceeds the 100 MiB sync limit",
                detail={"size": total_size, "limit": MAX_FILE_BYTES},
            )
        chunk_size = content.get("chunk_size")
        if chunk_size != CHUNK_SIZE:
            raise HarnessError(
                "sync_protocol_invalid",
                f"chunks require chunk_size={CHUNK_SIZE}",
                detail={"chunk_size": chunk_size},
            )

        self._prune_chunk_buffers()
        buffer = self._chunk_buffers.get(event_id)
        frame_base = msg.get("base_sha256")
        if frame_base == "":
            frame_base = None
        if buffer is None:
            if len(self._chunk_buffers) >= MAX_CHUNK_BUFFERS:
                oldest = min(
                    self._chunk_buffers,
                    key=lambda key: self._chunk_buffers[key]["updated"],
                )
                self._chunk_buffers.pop(oldest, None)
            buffer = {
                "path": path,
                "full_sha256": full_sha.lower(),
                "total_size": total_size,
                "chunks": {},
                "msg_ids": [],
                "base_sha256": frame_base,
                "updated": time.monotonic(),
            }
            self._chunk_buffers[event_id] = buffer
        elif (
            buffer["path"] != path
            or buffer["full_sha256"] != full_sha.lower()
            or buffer["total_size"] != total_size
        ):
            self._chunk_buffers.pop(event_id, None)
            raise HarnessError(
                "sync_protocol_invalid",
                "chunk frames disagree on path, sha256 or total_size",
                detail={"event_id": event_id},
            )
        else:
            if (
                buffer["base_sha256"] is not None
                and frame_base is not None
                and buffer["base_sha256"] != frame_base
            ):
                self._chunk_buffers.pop(event_id, None)
                raise HarnessError(
                    "sync_protocol_invalid",
                    "chunk frames disagree on base_sha256",
                    detail={"event_id": event_id},
                )
            if buffer["base_sha256"] is None:
                buffer["base_sha256"] = frame_base
            buffer["updated"] = time.monotonic()

        chunks = content.get("chunks")
        if not isinstance(chunks, list) or not chunks:
            raise HarnessError(
                "sync_protocol_invalid", "chunk frames require a non-empty chunks list"
            )
        for chunk in chunks:
            if not isinstance(chunk, dict):
                raise HarnessError("sync_protocol_invalid", "chunk must be an object")
            offset = chunk.get("offset")
            if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
                raise HarnessError(
                    "sync_protocol_invalid", "chunk offset must be a non-negative integer"
                )
            data_b64 = chunk.get("data_b64")
            if not isinstance(data_b64, str):
                raise HarnessError("sync_protocol_invalid", "chunk requires data_b64")
            try:
                piece = base64.b64decode(data_b64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise HarnessError(
                    "sync_protocol_invalid", "chunk data_b64 is not valid base64"
                ) from exc
            if len(piece) > chunk_size:
                raise HarnessError(
                    "sync_protocol_invalid",
                    f"chunk exceeds the {CHUNK_SIZE} byte limit",
                )
            declared = chunk.get("sha256")
            if not isinstance(declared, str) or not _HEX64.match(declared):
                raise HarnessError(
                    "sync_protocol_invalid", "chunk requires a 64 hex sha256"
                )
            if declared.lower() != _sha256_hex(piece):
                raise HarnessError(
                    "sync_protocol_invalid", "chunk sha256 mismatch"
                )
            if offset + len(piece) > total_size:
                self._chunk_buffers.pop(event_id, None)
                raise HarnessError(
                    "sync_protocol_invalid", "chunk extends past total_size"
                )
            existing = buffer["chunks"].get(offset)
            if existing is not None and existing != piece:
                self._chunk_buffers.pop(event_id, None)
                raise HarnessError(
                    "sync_protocol_invalid",
                    "chunk offset was reused with different bytes",
                )
            buffer["chunks"][offset] = piece
        buffer["msg_ids"].append(msg["msg_id"])

        assembled = bytearray()
        for offset in sorted(buffer["chunks"]):
            if offset != len(assembled):
                return None
            assembled.extend(buffer["chunks"][offset])
        if len(assembled) != total_size:
            return None
        digest = _sha256_hex(bytes(assembled))
        if digest != full_sha.lower():
            self._chunk_buffers.pop(event_id, None)
            raise HarnessError(
                "sync_protocol_invalid",
                "assembled full_sha256 mismatch",
                detail={"expected": full_sha, "actual": digest},
            )
        base_sha = buffer["base_sha256"]
        # Keep the assembled buffer until _handle_upsert confirms the engine
        # apply succeeded; a transient engine failure is retried with the same
        # frames and must find the data still assembled.
        return bytes(assembled), list(buffer["msg_ids"]), base_sha

    async def _apply_diff_content(
        self,
        workspace_id: str,
        path: str,
        msg: dict,
        content: dict,
    ) -> tuple[bytes | None, str | None]:
        diff_text = content.get("diff")
        base_sha = content.get("base_sha256")
        if (
            not isinstance(diff_text, str)
            or not isinstance(base_sha, str)
            or not _HEX64.match(base_sha)
        ):
            return None, "base_sha256_missing_or_invalid"
        current = await self._read_optional(workspace_id, path)
        if current is None:
            return None, "file_not_found"
        actual = _sha256_hex(current)
        if actual != base_sha.lower():
            return None, "base_sha256_mismatch"
        try:
            patched = _apply_unified_diff(current, diff_text)
        except Exception as exc:
            logger.debug("unified diff did not apply for %s: %s", path, exc)
            return None, "patch_failed"
        if _sha256_hex(patched) != msg["sha256"].lower():
            return None, "sha256_mismatch_after_patch"
        return patched, None

    async def _handle_delete(self, workspace_id: str, msg: dict) -> dict:
        path = _canonical_relative_path(msg["path"])
        base_sha = msg.get("base_sha256")
        current = await self._read_optional(workspace_id, path)
        actual = None if current is None else _sha256_hex(current)
        conflict = False
        if base_sha is not None:
            if not isinstance(base_sha, str) or not _HEX64.match(base_sha):
                raise HarnessError(
                    "sync_protocol_invalid",
                    "base_sha256 must be 64 hex characters",
                )
            conflict = actual != base_sha.lower()
        else:
            # Absent base is absent-only: deleting an existing cloud file
            # without a trusted base is a conflict.
            conflict = actual is not None
        if conflict:
            if self.store is not None:
                self.store.add_conflict(
                    workspace_id,
                    msg["event_id"],
                    path=path,
                    # local = what the edge believed, remote = current cloud.
                    local_sha256=base_sha if isinstance(base_sha, str) else None,
                    remote_sha256=actual,
                    base_sha256=base_sha if isinstance(base_sha, str) else None,
                    local_conflict_path=f"{path}.local.conflict",
                )
            raise HarnessError(
                "sync_conflict",
                "delete base_sha256 does not match current content",
                detail={
                    "path": path,
                    "base_sha256": base_sha,
                    "actual_sha256": actual,
                },
            )
        op = {
            "op": "DELETE",
            "path": path,
            "sha256": None,
            "base_sha256": base_sha,
            "patch_or_content": None,
        }
        return await self._apply_batch(workspace_id, msg, op, None)

    async def _read_optional(
        self, workspace_id: str, rel_path: str
    ) -> bytes | None:
        assert self.engine is not None
        try:
            return await self.engine.read_file(workspace_id, rel_path)
        except FileNotFoundError:
            return None
        except HarnessError as exc:
            if exc.code in {"file_not_found", "not_found", "workspace_not_found"}:
                return None
            raise
        except Exception as exc:
            raise HarnessError(
                "engine_sync_failed",
                "workspace engine failed to read file",
                retryable=True,
                detail={"path": rel_path, "cause": str(exc)},
            ) from exc

    async def _apply_batch(
        self,
        workspace_id: str,
        msg: dict,
        op: dict,
        data: bytes | None,
        batch_id: str | None = None,
    ) -> dict:
        assert self.engine is not None
        batch_id = batch_id or msg["msg_id"]
        try:
            result = await self.engine.apply_file_batch(
                workspace_id, batch_id, [op]
            )
        except HarnessError:
            raise
        except Exception as exc:
            raise HarnessError(
                "engine_sync_failed",
                "workspace engine failed to apply batch",
                retryable=True,
                detail={"cause": str(exc)},
            ) from exc

        event_id = msg["event_id"]
        if result.conflicts:
            if self.store is not None:
                self._persist_conflicts(
                    workspace_id, event_id, msg, result.conflicts
                )
            raise HarnessError(
                "sync_conflict",
                "workspace engine reported sync conflicts",
                detail={
                    "conflicts": result.conflicts,
                    "revision": result.revision,
                },
            )

        if result.failed:
            raise HarnessError(
                "sync_apply_failed",
                "workspace engine failed to apply sync batch",
                detail={
                    "failed": result.failed,
                    "revision": result.revision,
                },
            )

        if self.checkpoint_on_sync:
            try:
                await self.engine.create_checkpoint(
                    workspace_id, f"sync-{batch_id}"
                )
            except HarnessError:
                raise
            except Exception as exc:
                raise HarnessError(
                    "checkpoint_failed",
                    "workspace engine failed to create sync checkpoint",
                    retryable=True,
                    detail={"cause": str(exc)},
                ) from exc

        if self.store is not None:
            if result.applied:
                self.store.record_applied(event_id, result.revision)
                if op["op"] == "UPSERT" and data is not None:
                    self.store.upsert_file(
                        workspace_id,
                        op["path"],
                        sha256=op["sha256"],
                        size=len(data),
                        mode=0o644,
                    )
                elif op["op"] == "DELETE":
                    self.store.remove_file(workspace_id, op["path"])
            self.store.update_revision(workspace_id, result.revision)

        if result.applied:
            await self._notify_applied(
                workspace_id, op, result.revision, batch_id
            )
        return self._ack(msg, workspace_id, result.revision)

    async def _notify_applied(
        self,
        workspace_id: str,
        op: dict[str, Any],
        revision: int,
        batch_id: str,
    ) -> None:
        """Fan out a metadata-only applied event without affecting the ACK."""
        callback = self.on_applied
        if callback is None:
            return
        payload = {
            "op": op["op"],
            "path": op["path"],
            "revision": revision,
            "batch_id": batch_id,
        }
        try:
            outcome = callback(workspace_id, payload)
            if inspect.isawaitable(outcome):
                await outcome
        except Exception:  # noqa: BLE001 - sink failure must not fail sync
            logger.exception(
                "sync on_applied callback failed for workspace %s",
                workspace_id,
            )

    async def _ensure_index_seeded(self, workspace_id: str) -> None:
        """Bootstrap the SQLite index from the authoritative engine listing.

        A fresh/lost gateway DB must not look like an empty cloud: that would
        make HELLO hide existing files and make client uploads base-less.
        """
        if workspace_id in self._seeded_workspaces:
            return
        if self.engine is None:
            raise HarnessError(
                "engine_unavailable",
                "workspace engine client is not configured",
                retryable=True,
            )
        try:
            listing = await self.engine.list_files(workspace_id)
        except HarnessError as exc:
            if exc.code in {"workspace_not_found", "not_found"}:
                # A brand-new workspace has no directory yet; the authoritative
                # cloud listing is empty, so the first edge upload may create it.
                listing = []
            else:
                raise
        except Exception as exc:
            raise HarnessError(
                "engine_unavailable",
                "workspace engine failed to list files",
                retryable=True,
                detail={"cause": str(exc)},
            ) from exc
        if self.store is None:
            self._seeded_workspaces.add(workspace_id)
            return
        listed: set[str] = set()
        for item in listing:
            if not isinstance(item, dict):
                raise HarnessError(
                    "engine_sync_failed",
                    "workspace engine returned an invalid file listing",
                    retryable=True,
                )
            path = _manifest_path(item.get("path"))
            sha = str(item.get("sha256") or "")
            if not _HEX64.match(sha):
                raise HarnessError(
                    "engine_sync_failed",
                    f"engine listing has an invalid sha256 for {path}",
                    retryable=True,
                )
            size = item.get("size", 0)
            mode = item.get("mode", 0o644)
            self.store.upsert_file(
                workspace_id,
                path,
                sha256=sha,
                size=size if isinstance(size, int) else 0,
                mode=mode if isinstance(mode, int) else 0o644,
            )
            listed.add(path)
        for existing in self.store.list_files(workspace_id):
            if existing["path"] not in listed:
                self.store.remove_file(workspace_id, existing["path"])
        self._seeded_workspaces.add(workspace_id)

    async def _handle_hello(self, workspace_id: str, msg: dict) -> list[dict]:
        """Answer HELLO with RECONCILE plus any cloud content the edge lacks.

        The edge manifest carries current hashes and ``last_synced_sha256``
        bases, so the gateway can run the same §7.1.4 matrix as the Go
        reconciler and push exactly the remote-changed paths.  Conflicts are
        pushed with explicit metadata; the edge renames its local copy before
        applying the cloud bytes.
        """
        edge_manifest = _normalise_manifest(msg.get("manifest"))
        computed_root = manifest_root(edge_manifest)
        declared_root = msg.get("manifest_root")
        if declared_root is not None and str(declared_root) != computed_root:
            raise HarnessError(
                "sync_protocol_invalid",
                "manifest_root does not match the manifest",
                detail={"declared": declared_root, "computed": computed_root},
            )

        await self._ensure_index_seeded(workspace_id)
        remote_manifest = _store_manifest(self.store, workspace_id)
        plan = _plan_sync(edge_manifest, remote_manifest)
        revision = self._current_revision(workspace_id)
        reconcile = {
            "msg_id": str(uuid.uuid4()),
            "workspace_id": workspace_id,
            "device_id": msg.get("device_id") or "edge",
            "revision": revision,
            "operation": "RECONCILE",
            "manifest_root": manifest_root(remote_manifest),
            "manifest": remote_manifest,
            "timestamp": _utc_timestamp(),
        }
        validate_message(reconcile)

        frames: list[dict] = [reconcile]
        edge_map = {entry["path"]: entry for entry in edge_manifest}
        conflicts = {entry["path"]: entry for entry in plan["conflicts"]}
        for path in sorted(set(plan["to_download"]) | set(conflicts)):
            frames.extend(
                await self._push_manifest_path(
                    workspace_id,
                    path,
                    edge_map.get(path),
                    conflicts.get(path),
                    revision,
                )
            )
        return frames

    async def _push_manifest_path(
        self,
        workspace_id: str,
        path: str,
        edge_entry: dict[str, Any] | None,
        conflict: dict[str, Any] | None,
        revision: int,
    ) -> list[dict]:
        """Build the UPSERT/DELETE frames for one remote-changed path."""
        base_sha = None
        if edge_entry is not None and not edge_entry.get("deleted"):
            base_sha = edge_entry.get("sha256") or None
        data = await self._read_optional(workspace_id, path)
        if data is None:
            message: dict[str, Any] = {
                "msg_id": str(uuid.uuid4()),
                "event_id": str(uuid.uuid4()),
                "workspace_id": workspace_id,
                "device_id": "cloud-gateway",
                "revision": revision,
                "operation": "DELETE",
                "path": path,
                "base_sha256": base_sha,
                "timestamp": _utc_timestamp(),
            }
            if conflict is not None:
                message["conflict"] = conflict
            validate_message(message)
            return [message]

        digest = _sha256_hex(data)
        event_id = str(uuid.uuid4())
        full_message: dict[str, Any] = {
            "msg_id": str(uuid.uuid4()),
            "event_id": event_id,
            "workspace_id": workspace_id,
            "device_id": "cloud-gateway",
            "revision": revision,
            "operation": "UPSERT",
            "path": path,
            "sha256": digest,
            "base_sha256": base_sha,
            "patch_or_content": {
                "kind": "full",
                "sha256": digest,
                "data_b64": base64.b64encode(data).decode("ascii"),
            },
            "timestamp": _utc_timestamp(),
        }
        if conflict is not None:
            full_message["conflict"] = conflict
        if _frame_size(full_message) <= MAX_FRAME_BYTES:
            validate_message(full_message)
            return [full_message]

        messages = self._chunked_upsert_messages(
            workspace_id,
            path,
            data,
            digest,
            revision,
            base_sha,
            event_id=event_id,
            conflict=conflict,
        )
        for message in messages:
            validate_message(message)
        return messages

    def _handle_conflict(self, workspace_id: str, msg: dict) -> dict:
        conflict = msg.get("conflict")
        if not isinstance(conflict, dict):
            raise HarnessError(
                "sync_protocol_invalid", "CONFLICT requires a conflict object"
            )
        path = _manifest_path(msg.get("path"))
        local_sha = conflict.get("local_sha256")
        remote_sha = conflict.get("remote_sha256")
        base_sha = conflict.get("base_sha256")
        local_path = conflict.get("local_conflict_path") or f"{path}.local.conflict"
        if self.store is not None:
            self.store.add_conflict(
                workspace_id,
                msg["event_id"],
                path=path,
                local_sha256=str(local_sha) if local_sha else None,
                remote_sha256=str(remote_sha) if remote_sha else None,
                base_sha256=str(base_sha) if base_sha else None,
                local_conflict_path=str(local_path),
            )
        return self._ack(msg, workspace_id, self._current_revision(workspace_id))

    def _handle_sync_ack(self, workspace_id: str, msg: dict) -> None:
        """Record an edge ACK for a cloud push (best-effort revision mirror)."""
        revision = msg.get("applied_revision")
        if (
            self.store is not None
            and isinstance(revision, int)
            and not isinstance(revision, bool)
        ):
            self.store.update_revision(workspace_id, revision)

    def _current_revision(self, workspace_id: str) -> int:
        return self.store.get_revision(workspace_id) if self.store else 0

    def _fallback_ack(
        self, workspace_id: str, msg: dict, reason: str | None
    ) -> dict[str, Any]:
        return self._ack(
            msg,
            workspace_id,
            self._current_revision(workspace_id),
            needs_full=True,
            needs_full_reason=reason or "unknown",
        )

    def _persist_conflicts(
        self,
        workspace_id: str,
        event_id: str,
        msg: dict,
        conflicts: list[dict],
    ) -> None:
        if self.store is None:
            return
        for item in conflicts:
            path = str(item.get("path") or msg["path"])
            self.store.add_conflict(
                workspace_id,
                str(item.get("event_id") or event_id),
                path=path,
                local_sha256=item.get("local_sha256") or msg.get("sha256"),
                remote_sha256=item.get("remote_sha256")
                or item.get("actual_sha256"),
                base_sha256=item.get("base_sha256") or msg.get("base_sha256"),
                local_conflict_path=item.get("local_conflict_path")
                or f"{path}.local.conflict",
            )

    def _ack(
        self,
        msg: dict,
        workspace_id: str,
        revision: int,
        *,
        needs_full: bool = False,
        needs_full_reason: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "msg_id": str(uuid.uuid4()),
            "workspace_id": workspace_id,
            "device_id": msg["device_id"],
            "revision": revision,
            "operation": "SYNC_ACK",
            "ack_msg_id": msg["msg_id"],
            "applied_revision": revision,
            "needs_full": needs_full,
            "timestamp": _utc_timestamp(),
        }
        if needs_full_reason:
            payload["needs_full_reason"] = needs_full_reason
        return payload

    async def notify_cloud_change(
        self, workspace_id: str, changed_paths: list[str]
    ) -> int:
        """Push cloud-side file contents to connected edge clients."""
        if not changed_paths:
            return 0
        if self.connections is None:
            return 0
        if self.engine is None:
            raise HarnessError(
                "engine_unavailable",
                "workspace engine client is not configured",
                retryable=True,
            )

        revision = self.store.get_revision(workspace_id) if self.store else 0
        notified = 0
        for raw_path in changed_paths:
            # Validate before touching the engine. The gateway must never hand
            # an escaping/absolute/backslash/NUL path to read_file.
            resolve_workspace_path(workspace_id, raw_path, self.workspaces_root)
            rel_path = _canonical_relative_path(raw_path)
            previous = (
                self.store.get_file(workspace_id, rel_path)
                if self.store is not None
                else None
            )
            base_sha = previous["sha256"] if previous is not None else None
            data = await self._read_optional(workspace_id, rel_path)

            if data is None:
                messages = [
                    {
                        "msg_id": str(uuid.uuid4()),
                        "event_id": str(uuid.uuid4()),
                        "workspace_id": workspace_id,
                        "device_id": "cloud-gateway",
                        "revision": revision,
                        "operation": "DELETE",
                        "path": rel_path,
                        "base_sha256": base_sha,
                        "timestamp": _utc_timestamp(),
                    }
                ]
            else:
                if len(data) > MAX_FILE_BYTES:
                    logger.warning(
                        "cloud change exceeds the 100 MiB sync limit",
                        extra={
                            "workspace_id": workspace_id,
                            "path": rel_path,
                            "size": len(data),
                            "limit": MAX_FILE_BYTES,
                        },
                    )
                    raise HarnessError(
                        "quota_exceeded",
                        "file exceeds the 100 MiB sync limit",
                        detail={
                            "path": rel_path,
                            "size": len(data),
                            "limit": MAX_FILE_BYTES,
                        },
                    )
                digest = _sha256_hex(data)
                full_message = {
                    "msg_id": str(uuid.uuid4()),
                    "event_id": str(uuid.uuid4()),
                    "workspace_id": workspace_id,
                    "device_id": "cloud-gateway",
                    "revision": revision,
                    "operation": "UPSERT",
                    "path": rel_path,
                    "sha256": digest,
                    "base_sha256": base_sha,
                    "patch_or_content": {
                        "kind": "full",
                        "sha256": digest,
                        "data_b64": base64.b64encode(data).decode("ascii"),
                    },
                    "timestamp": _utc_timestamp(),
                }
                if _frame_size(full_message) <= MAX_FRAME_BYTES:
                    messages = [full_message]
                else:
                    messages = self._chunked_upsert_messages(
                        workspace_id,
                        rel_path,
                        data,
                        digest,
                        revision,
                        base_sha,
                    )

            for message in messages:
                try:
                    validate_message(message)
                except jsonschema.ValidationError as exc:
                    raise HarnessError(
                        "sync_protocol_invalid",
                        "cloud change produced an invalid sync envelope",
                        detail=_validation_detail(exc),
                    ) from exc
                await self.connections.broadcast(workspace_id, message)

            if self.store is not None:
                if data is None:
                    self.store.remove_file(workspace_id, rel_path)
                else:
                    self.store.upsert_file(
                        workspace_id,
                        rel_path,
                        sha256=digest,
                        size=len(data),
                        mode=0o644,
                    )
            notified += 1
        return notified

    def _chunked_upsert_messages(
        self,
        workspace_id: str,
        rel_path: str,
        data: bytes,
        digest: str,
        revision: int,
        base_sha: str | None,
        *,
        event_id: str | None = None,
        conflict: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Split a too-large full UPSERT into chunks that fit one frame each.

        Every frame shares one ``event_id`` and carries ``total_size`` plus
        chunk offsets, so a receiver can accumulate frames and ACK each msg_id
        once the whole file is present.
        """
        chunks = _chunks_payload(data)["chunks"]
        event = event_id or str(uuid.uuid4())
        messages: list[dict[str, Any]] = []
        total_frames = (len(chunks) + CHUNKS_PER_FRAME - 1) // CHUNKS_PER_FRAME
        start = 0
        batch_size = CHUNKS_PER_FRAME
        while start < len(chunks):
            batch = chunks[start : start + batch_size]
            message = {
                "msg_id": str(uuid.uuid4()),
                "event_id": event,
                "workspace_id": workspace_id,
                "device_id": "cloud-gateway",
                "revision": revision,
                "operation": "UPSERT",
                "path": rel_path,
                "sha256": digest,
                "base_sha256": base_sha,
                "patch_or_content": {
                    "kind": "chunks",
                    "chunk_size": CHUNK_SIZE,
                    "full_sha256": digest,
                    "total_size": len(data),
                    "chunks": batch,
                },
                "chunk_index": len(messages),
                "chunk_count": total_frames,
                "timestamp": _utc_timestamp(),
            }
            if conflict is not None:
                message["conflict"] = conflict
            if _frame_size(message) > MAX_FRAME_BYTES and len(batch) > 1:
                # Should not happen with CHUNKS_PER_FRAME, but guarantee the
                # frame limit even for unusually long paths.
                batch_size = max(1, batch_size // 2)
                continue
            messages.append(message)
            start += len(batch)
        return messages


def _build_sync_gateway(
    store: SyncStore | None,
    engine: WorkspaceEngineClient | None,
    checkpoint_on_sync: bool,
    workspaces_root: str | os.PathLike[str] | None,
    token: str | None,
    allow_insecure: bool | None,
    workspace_quota_bytes: int,
    on_applied: Callable[[str, dict[str, Any]], Any] | None = None,
) -> tuple[SyncStore, str, SyncGateway, ConnectionManager]:
    """Resolve auth/store configuration and build the gateway state."""
    sync_store = store if store is not None else SyncStore(":memory:")
    expected_token = _sync_token() if token is None else token
    if allow_insecure is None:
        allow_insecure = os.environ.get("HARNESS_ALLOW_INSECURE") == "1"
    if not expected_token and not allow_insecure:
        raise RuntimeError(
            "HARNESS_SYNC_TOKEN is required; set HARNESS_ALLOW_INSECURE=1 "
            "only for an unauthenticated development gateway"
        )
    gateway = SyncGateway(
        sync_store,
        engine,
        checkpoint_on_sync=checkpoint_on_sync,
        workspaces_root=workspaces_root,
        workspace_quota_bytes=workspace_quota_bytes,
        on_applied=on_applied,
    )
    connections = ConnectionManager()
    gateway.connections = connections
    return sync_store, expected_token, gateway, connections


def create_sync_router(
    store: SyncStore | None = None,
    engine: WorkspaceEngineClient | None = None,
    checkpoint_on_sync: bool = False,
    workspaces_root: str | os.PathLike[str] | None = None,
    token: str | None = None,
    allow_insecure: bool | None = None,
    workspace_quota_bytes: int = DEFAULT_WORKSPACE_QUOTA_BYTES,
    on_applied: Callable[[str, dict[str, Any]], Any] | None = None,
) -> APIRouter:
    """Build the sync gateway routes for mounting into another FastAPI app.

    The returned router owns no ``/health`` route, so a control-plane app can
    keep its own healthcheck while serving ``/ws/sync/{workspace_id}`` in the
    same process.  The store, gateway, connection manager and resolved token
    are attached to the router for the caller to publish as app state.

    Auth semantics match :func:`create_app`: ``token`` overrides
    ``HARNESS_SYNC_TOKEN`` and a missing token fails closed unless
    ``HARNESS_ALLOW_INSECURE=1`` (or ``allow_insecure=True``) explicitly opts
    into an unauthenticated development gateway.
    """
    sync_store, expected_token, gateway, connections = _build_sync_gateway(
        store,
        engine,
        checkpoint_on_sync,
        workspaces_root,
        token,
        allow_insecure,
        workspace_quota_bytes,
        on_applied,
    )
    router = APIRouter()

    def require_app_bearer(
        authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    ) -> None:
        if not _authorized(authorization, expected_token=expected_token):
            raise HarnessError("auth_failed", "invalid or missing bearer token")

    @router.post(
        "/internal/notify_cloud_change",
        dependencies=[Depends(require_app_bearer)],
    )
    async def notify_cloud_change(body: NotifyCloudChangeBody) -> dict[str, int]:
        notified = await gateway.notify_cloud_change(
            body.workspace_id, body.changed_paths
        )
        return {"notified": notified}

    @router.get(
        "/internal/conflicts/{workspace_id}",
        dependencies=[Depends(require_app_bearer)],
    )
    def list_conflicts(workspace_id: str) -> dict[str, list[dict[str, Any]]]:
        return {"conflicts": sync_store.list_conflicts(workspace_id)}

    @router.post(
        "/internal/conflicts/{workspace_id}/{event_id}/resolve",
        dependencies=[Depends(require_app_bearer)],
    )
    def resolve_conflict(workspace_id: str, event_id: str) -> dict[str, Any]:
        if not sync_store.resolve_conflict(workspace_id, event_id):
            raise HarnessError(
                "conflict_not_found",
                f"conflict {event_id!r} was not found",
                detail={"workspace_id": workspace_id, "event_id": event_id},
            )
        return {"resolved": True, "event_id": event_id}

    @router.websocket("/ws/sync/{workspace_id}")
    async def sync_websocket(websocket: WebSocket, workspace_id: str) -> None:
        if not _authorized(
            websocket.headers.get("authorization"),
            websocket.query_params.get("token"),
            expected_token=expected_token,
        ):
            await websocket.close(code=4401, reason="invalid or missing bearer token")
            return

        await websocket.accept()
        connection = await connections.connect(workspace_id, websocket)
        try:
            while True:
                frame = await websocket.receive()
                if frame["type"] == "websocket.disconnect":
                    break
                text = frame.get("text")
                if text is None:
                    await connections.send(
                        connection,
                        _error_envelope(
                            HarnessError(
                                "sync_protocol_invalid",
                                "binary frames are not supported",
                            ),
                            workspace_id,
                        ),
                    )
                    continue
                if len(text.encode("utf-8")) > MAX_FRAME_BYTES:
                    await connections.send(
                        connection,
                        _error_envelope(
                            HarnessError(
                                "sync_protocol_invalid",
                                "frame exceeds the 8 MiB limit",
                            ),
                            workspace_id,
                        ),
                    )
                    continue

                try:
                    msg = json.loads(text)
                except json.JSONDecodeError as exc:
                    await connections.send(
                        connection,
                        _error_envelope(
                            HarnessError(
                                "sync_protocol_invalid",
                                "frame is not valid JSON",
                                detail={"cause": str(exc)},
                            ),
                            workspace_id,
                        ),
                    )
                    continue

                try:
                    ack = await gateway.handle_message(workspace_id, msg)
                except HarnessError as exc:
                    await connections.send(
                        connection,
                        _error_envelope(
                            exc,
                            workspace_id,
                            msg if isinstance(msg, dict) else None,
                        ),
                    )
                except Exception:
                    logger.exception("unhandled error while applying sync message")
                    await connections.send(
                        connection,
                        _error_envelope(
                            HarnessError(
                                "internal_error", "internal server error"
                            ),
                            workspace_id,
                            msg if isinstance(msg, dict) else None,
                        ),
                    )
                else:
                    if ack is None:
                        continue
                    frames = ack if isinstance(ack, list) else [ack]
                    for reply in frames:
                        await connections.send(connection, reply)
        except Exception:
            # A closed/reset WebSocket ends the receive loop; the finally
            # clause removes the connection.
            logger.debug("sync websocket closed", exc_info=True)
        finally:
            await connections.disconnect(workspace_id, connection)

    # The caller publishes these as app state; keeping them on the router lets
    # both create_app and the production control plane share one construction
    # path without exposing a second public entrypoint.
    router.sync_store = sync_store  # type: ignore[attr-defined]
    router.sync_gateway = gateway  # type: ignore[attr-defined]
    router.sync_connections = connections  # type: ignore[attr-defined]
    router.sync_token = expected_token  # type: ignore[attr-defined]
    return router


def create_app(
    store: SyncStore | None = None,
    engine: WorkspaceEngineClient | None = None,
    checkpoint_on_sync: bool = False,
    workspaces_root: str | os.PathLike[str] | None = None,
    token: str | None = None,
    allow_insecure: bool | None = None,
    workspace_quota_bytes: int = DEFAULT_WORKSPACE_QUOTA_BYTES,
    on_applied: Callable[[str, dict[str, Any]], Any] | None = None,
) -> FastAPI:
    """Build the standalone gateway FastAPI app.

    ``token`` overrides ``HARNESS_SYNC_TOKEN`` for this app instance; the
    module-level ``app`` reads the environment so production and E2E can inject
    a real SQLite store and a real engine client via ``HARNESS_SYNC_DB`` /
    ``HARNESS_ENGINE_URL``.  Missing sync auth fails closed unless
    ``HARNESS_ALLOW_INSECURE=1`` (or ``allow_insecure=True``) explicitly opts
    into an unauthenticated development gateway.
    """
    router = create_sync_router(
        store=store,
        engine=engine,
        checkpoint_on_sync=checkpoint_on_sync,
        workspaces_root=workspaces_root,
        token=token,
        allow_insecure=allow_insecure,
        workspace_quota_bytes=workspace_quota_bytes,
        on_applied=on_applied,
    )
    sync_store = router.sync_store  # type: ignore[attr-defined]
    expected_token = router.sync_token  # type: ignore[attr-defined]

    application = FastAPI(title="OmniHarness sync gateway", version="0.1.0")
    application.state.sync_store = sync_store
    application.state.sync_gateway = router.sync_gateway  # type: ignore[attr-defined]
    application.state.connections = router.sync_connections  # type: ignore[attr-defined]
    application.state.sync_token = expected_token

    @application.exception_handler(HarnessError)
    async def harness_error_handler(
        request: Request, exc: HarnessError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=_status_for(exc.code), content=_error_body(exc, request)
        )

    @application.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "code": "invalid_argument",
                "message": "request validation failed",
                "detail": {"errors": jsonable_encoder(exc.errors())},
                "trace_id": request.headers.get("X-Request-Id", ""),
            },
        )

    @application.exception_handler(StarletteHTTPException)
    async def http_error_handler(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        detail = exc.detail
        if isinstance(detail, dict):
            code = str(detail.get("code") or "http_error")
            message = str(detail.get("message") or detail.get("detail") or detail)
        else:
            code = "http_error"
            message = str(detail)
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "code": code,
                "message": message,
                "detail": {},
                "trace_id": request.headers.get("X-Request-Id", ""),
            },
        )

    @application.exception_handler(Exception)
    async def unhandled_exception_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        logger.exception("unhandled sync gateway error")
        return JSONResponse(
            status_code=500,
            content={
                "code": "internal_error",
                "message": "internal server error",
                "detail": None,
                "trace_id": request.headers.get("X-Request-Id", ""),
            },
        )

    @application.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    application.include_router(router)
    return application


def _build_module_app() -> FastAPI:
    """Build the uvicorn app from environment (production / E2E entrypoint)."""
    db_path = os.environ.get("HARNESS_SYNC_DB")
    if not db_path:
        raise RuntimeError(
            "HARNESS_SYNC_DB is required for the production sync gateway; "
            "use HARNESS_SYNC_DB=:memory: only for explicit dev/test runs"
        )
    sync_store = SyncStore(db_path)
    engine_url = os.environ.get("HARNESS_ENGINE_URL")
    engine: EngineClient | None = None
    if engine_url:
        engine = EngineClient(
            engine_url,
            os.environ.get("HARNESS_ENGINE_TOKEN", ""),
        )
    else:
        # Do not silently pretend writes can succeed: every UPSERT/DELETE will
        # return engine_unavailable until an engine URL is configured.
        logger.warning(
            "HARNESS_ENGINE_URL is not set; the sync gateway has no workspace "
            "engine and will reject UPSERT/DELETE with engine_unavailable"
        )
    return create_app(
        store=sync_store,
        engine=engine,
        workspaces_root=os.environ.get("HARNESS_WORKSPACES_ROOT"),
        token=os.environ.get("HARNESS_SYNC_TOKEN"),
    )


app = _build_module_app()
