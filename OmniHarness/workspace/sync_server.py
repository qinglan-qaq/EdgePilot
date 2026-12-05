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
import json
import logging
import os
import re
import tempfile
import threading
import uuid
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Protocol

import jsonschema
import patch_ng
from fastapi import Depends, FastAPI, Header, Request, WebSocket
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from proto import validate_message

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
CHUNK_SIZE = 262144
# Conservative number of 256 KiB chunks per outbound frame: ~5 MiB raw,
# ~6.7 MiB after base64, safely under the 8 MiB frame limit.
CHUNKS_PER_FRAME = 20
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


def _authorized(authorization: str | None, query_token: str | None = None) -> bool:
    expected = _sync_token()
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


def _error_envelope(exc: HarnessError) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "operation": "ERROR",
        "code": exc.code,
        "message": exc.message,
        "detail": exc.detail,
    }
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
    ) -> None:
        self.store = store
        self.engine = engine
        self.checkpoint_on_sync = checkpoint_on_sync
        self.workspaces_root = workspaces_root
        self.connections: ConnectionManager | None = None

    async def handle_message(self, workspace_id: str, msg: dict) -> dict:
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
        if preview_operation in {"UPSERT", "DELETE"} and isinstance(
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

    async def _handle_upsert(self, workspace_id: str, msg: dict) -> dict:
        content = msg.get("patch_or_content")
        if not isinstance(content, dict):
            raise HarnessError(
                "sync_protocol_invalid", "patch_or_content must be an object"
            )
        path = _canonical_relative_path(msg["path"])
        kind = content.get("kind", "full" if "data_b64" in content else "")
        expected_sha = msg["sha256"]
        base_for_op = msg.get("base_sha256")

        if kind == "full":
            data = _decode_full_content(content, expected_sha)
        elif kind == "chunks":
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
        return await self._apply_batch(workspace_id, msg, op, data)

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
        if base_sha is not None:
            if not isinstance(base_sha, str) or not _HEX64.match(base_sha):
                raise HarnessError(
                    "sync_protocol_invalid",
                    "base_sha256 must be 64 hex characters",
                )
            current = await self._read_optional(workspace_id, path)
            actual = None if current is None else _sha256_hex(current)
            if actual != base_sha.lower():
                if self.store is not None:
                    self.store.add_conflict(
                        workspace_id,
                        msg["event_id"],
                        path=path,
                        local_sha256=actual,
                        remote_sha256=base_sha,
                        base_sha256=base_sha,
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
            if exc.code in {"file_not_found", "not_found"}:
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
        self, workspace_id: str, msg: dict, op: dict, data: bytes | None
    ) -> dict:
        assert self.engine is not None
        batch_id = msg["msg_id"]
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

        return self._ack(msg, workspace_id, result.revision)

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
    ) -> list[dict[str, Any]]:
        """Split a too-large full UPSERT into chunks that fit one frame each."""
        chunks = _chunks_payload(data)["chunks"]
        messages: list[dict[str, Any]] = []
        start = 0
        batch_size = CHUNKS_PER_FRAME
        while start < len(chunks):
            batch = chunks[start : start + batch_size]
            message = {
                "msg_id": str(uuid.uuid4()),
                "event_id": str(uuid.uuid4()),
                "workspace_id": workspace_id,
                "device_id": "cloud-gateway",
                "revision": revision,
                "operation": "UPSERT",
                "path": rel_path,
                "sha256": digest,
                "base_sha256": base_sha if not messages else None,
                "patch_or_content": {
                    "kind": "chunks",
                    "chunk_size": CHUNK_SIZE,
                    "full_sha256": digest,
                    "chunks": batch,
                },
                "timestamp": _utc_timestamp(),
            }
            if _frame_size(message) > MAX_FRAME_BYTES and len(batch) > 1:
                # Should not happen with CHUNKS_PER_FRAME, but guarantee the
                # frame limit even for unusually long paths.
                batch_size = max(1, batch_size // 2)
                continue
            messages.append(message)
            start += len(batch)
        return messages


def create_app(
    store: SyncStore | None = None,
    engine: WorkspaceEngineClient | None = None,
    checkpoint_on_sync: bool = False,
    workspaces_root: str | os.PathLike[str] | None = None,
) -> FastAPI:
    """Build the gateway FastAPI app (module-level ``app`` is for uvicorn)."""
    sync_store = store if store is not None else SyncStore(":memory:")
    gateway = SyncGateway(
        sync_store,
        engine,
        checkpoint_on_sync=checkpoint_on_sync,
        workspaces_root=workspaces_root,
    )
    connections = ConnectionManager()
    gateway.connections = connections

    application = FastAPI(title="OmniHarness sync gateway", version="0.1.0")
    application.state.sync_store = sync_store
    application.state.sync_gateway = gateway
    application.state.connections = connections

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

    @application.post(
        "/internal/notify_cloud_change",
        dependencies=[Depends(require_bearer)],
    )
    async def notify_cloud_change(body: NotifyCloudChangeBody) -> dict[str, int]:
        notified = await gateway.notify_cloud_change(
            body.workspace_id, body.changed_paths
        )
        return {"notified": notified}

    @application.get(
        "/internal/conflicts/{workspace_id}",
        dependencies=[Depends(require_bearer)],
    )
    def list_conflicts(workspace_id: str) -> dict[str, list[dict[str, Any]]]:
        return {"conflicts": sync_store.list_conflicts(workspace_id)}

    @application.post(
        "/internal/conflicts/{workspace_id}/{event_id}/resolve",
        dependencies=[Depends(require_bearer)],
    )
    def resolve_conflict(workspace_id: str, event_id: str) -> dict[str, Any]:
        if not sync_store.resolve_conflict(workspace_id, event_id):
            raise HarnessError(
                "conflict_not_found",
                f"conflict {event_id!r} was not found",
                detail={"workspace_id": workspace_id, "event_id": event_id},
            )
        return {"resolved": True, "event_id": event_id}

    @application.websocket("/ws/sync/{workspace_id}")
    async def sync_websocket(websocket: WebSocket, workspace_id: str) -> None:
        if not _authorized(
            websocket.headers.get("authorization"),
            websocket.query_params.get("token"),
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
                            )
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
                            )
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
                            )
                        ),
                    )
                    continue

                try:
                    ack = await gateway.handle_message(workspace_id, msg)
                except HarnessError as exc:
                    await connections.send(connection, _error_envelope(exc))
                except Exception:
                    logger.exception("unhandled error while applying sync message")
                    await connections.send(
                        connection,
                        _error_envelope(
                            HarnessError(
                                "internal_error", "internal server error"
                            )
                        ),
                    )
                else:
                    await connections.send(connection, ack)
        except Exception:
            # A closed/reset WebSocket ends the receive loop; the finally
            # clause removes the connection.
            logger.debug("sync websocket closed", exc_info=True)
        finally:
            await connections.disconnect(workspace_id, connection)

    return application


app = create_app()
