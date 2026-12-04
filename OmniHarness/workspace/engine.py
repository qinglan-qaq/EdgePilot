"""workspace-engine: 内网 HTTP 契约，唯一持有 Docker socket 与工作区写权限。

该模块实现 spec §6.8 的 9 条 ``/internal/v1`` 路由、Bearer 鉴权与统一错误信封。
所有业务调用都委托给 Task 2–8 已实现的领域对象，本层只做参数校验、幂等与
错误码映射。
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal

import docker
from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .models import HarnessError, SandboxSpec
from .sandbox import SandboxManager
from .snapshot import WorkspaceSnapshotter
from .swarm_merge import SwarmWorkspaceCoordinator

logger = logging.getLogger(__name__)

TOKEN = os.environ.get("HARNESS_ENGINE_TOKEN", "dev-token")
ROOT = Path(os.environ.get("HARNESS_WORKSPACES_ROOT", "/data/workspaces"))

_WORKSPACE_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_HASH_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
_DIFF_LIMIT = 256 * 1024


def require_token(
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
) -> None:
    """校验 ``Authorization: Bearer <HARNESS_ENGINE_TOKEN>``。"""
    if authorization != f"Bearer {TOKEN}":
        raise HarnessError("auth_failed", "invalid or missing bearer token")


app = FastAPI(title="OmniHarness workspace-engine", version="0.1.0", dependencies=[Depends(require_token)])

_manager: SandboxManager | None = None
_manager_lock = threading.Lock()
_checkpoint_cache: dict[tuple[str, str], dict[str, Any]] = {}
_batch_cache: dict[tuple[str, str], dict[str, Any]] = {}
_revisions: dict[str, int] = {}
_state_lock = threading.Lock()


class ExecBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cmd: str | list[str]
    timeout_sec: float = Field(gt=0, le=3600)
    cwd: str | None = None
    env: dict[str, str] | None = None


class CheckpointBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_id: str = Field(min_length=1, max_length=128)
    metadata: dict = Field(default_factory=dict)


class RollbackBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_id: str = Field(min_length=1, max_length=128)


class KillPgidBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pgid: int | None = Field(default=None, ge=1)


class FileOpBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["UPSERT", "DELETE"]
    path: str
    sha256: str | None = None
    base_sha256: str | None = None
    patch_or_content: dict | None = None


class FileBatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: str = Field(min_length=1, max_length=128)
    ops: list[FileOpBody] = Field(min_length=1)


class MergeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(min_length=1, max_length=64)
    verify_cmd: str | None = None


def _trace_id(request: Request) -> str:
    return getattr(request.state, "request_id", "") or request.headers.get("X-Request-Id", "")


def _status_for(code: str) -> int:
    if code == "auth_failed":
        return 401
    if code.endswith("_not_found"):
        return 404
    if code == "workspace_busy":
        return 409
    if code in {"internal_error", "docker_unavailable"}:
        return 500
    return 400


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex
    request.state.request_id = request_id
    response = await call_next(request)
    response.headers["X-Request-Id"] = request_id
    return response


@app.exception_handler(HarnessError)
async def harness_error_handler(request: Request, exc: HarnessError) -> JSONResponse:
    body: dict[str, Any] = {
        "code": exc.code,
        "message": exc.message,
        "detail": exc.detail,
        "trace_id": _trace_id(request),
    }
    if exc.retryable:
        body["retryable"] = True
    return JSONResponse(status_code=_status_for(exc.code), content=jsonable_encoder(body))


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "code": "invalid_argument",
            "message": "request validation failed",
            "detail": {"errors": jsonable_encoder(exc.errors())},
            "trace_id": _trace_id(request),
        },
    )


def _docker_client() -> Any:
    try:
        return docker.from_env()
    except Exception as exc:  # pragma: no cover - depends on host Docker configuration
        raise HarnessError(
            "docker_unavailable",
            "cannot create Docker client",
            retryable=True,
            detail={"cause": str(exc)},
        ) from exc


def manager() -> SandboxManager:
    """延迟创建 ``SandboxManager``，避免仅导入模块就连接 Docker。"""
    global _manager
    if _manager is None:
        with _manager_lock:
            if _manager is None:
                _manager = SandboxManager(_docker_client(), workspaces_root=ROOT)
    return _manager


def _assert_workspace_id(workspace_id: str) -> None:
    if not _WORKSPACE_RE.match(workspace_id):
        raise HarnessError("invalid_argument", f"invalid workspace_id: {workspace_id!r}")


def _workspace_root(workspace_id: str) -> Path:
    _assert_workspace_id(workspace_id)
    root = (ROOT / workspace_id).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _snapshotter(workspace_id: str) -> WorkspaceSnapshotter:
    snapshotter = WorkspaceSnapshotter(_workspace_root(workspace_id))
    snapshotter.init()
    return snapshotter


def _safe_path(workspace_id: str, rel_path: str) -> Path:
    root = _workspace_root(workspace_id)
    normalized = rel_path.replace("\\", "/").strip()
    if not normalized or normalized in {".", "/"}:
        raise HarnessError("invalid_argument", "path must not be empty")
    target = (root / normalized).resolve()
    if target != root and root not in target.parents:
        raise HarnessError("path_escape", f"path escapes workspace: {rel_path}")
    if target == root:
        raise HarnessError("invalid_argument", "path must point to a file")
    return target


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    return _sha256(path.read_bytes())


def _decode_content(payload: dict | None) -> bytes:
    if not payload:
        raise ValueError("missing patch_or_content")
    kind = payload.get("kind", "full" if "data_b64" in payload else "")
    if kind == "full" or "data_b64" in payload:
        data_b64 = payload.get("data_b64")
        if data_b64 is None:
            raise ValueError("full content requires data_b64")
        return base64.b64decode(data_b64, validate=True)
    if kind == "chunks":
        chunks = payload.get("chunks")
        if not isinstance(chunks, list):
            raise ValueError("chunks content requires a chunks list")
        buffer = bytearray()
        for chunk in sorted(chunks, key=lambda item: int(item.get("offset", 0))):
            offset = int(chunk.get("offset", -1))
            if offset != len(buffer):
                raise ValueError("chunk offsets must be contiguous from 0")
            data = base64.b64decode(chunk["data_b64"], validate=True)
            expected = chunk.get("sha256")
            if expected and _sha256(data) != expected.lower():
                raise ValueError("chunk sha256 mismatch")
            buffer.extend(data)
        return bytes(buffer)
    if kind == "unified_diff":
        raise ValueError("unified_diff is not supported in Phase 1; send full content")
    raise ValueError(f"unsupported content kind: {kind!r}")


def _atomic_write(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".harness-")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _normalize_sandbox_spec(spec: SandboxSpec) -> SandboxSpec:
    """把调用方默认的 ``/data/workspaces`` 路径改写为 engine 实际根目录。"""
    raw = spec.model_dump(mode="python")
    raw["workspaces_root"] = str(ROOT)
    current = str(raw.get("workdir", "")).replace("\\", "/").rstrip("/")
    legacy_base = str(spec.workspaces_root).replace("\\", "/").rstrip("/")
    engine_base = str(ROOT).replace("\\", "/").rstrip("/")
    legacy_default = f"{legacy_base}/{spec.workspace_id}"
    engine_default = f"{engine_base}/{spec.workspace_id}"
    if current in {"", legacy_default, engine_default}:
        raw["workdir"] = ""
    try:
        return SandboxSpec.model_validate(raw)
    except ValidationError as exc:
        raise HarnessError(
            "invalid_argument",
            "invalid sandbox spec",
            detail={"errors": exc.errors(include_url=False)},
        ) from exc


def _validate_exec_env(env: dict[str, str] | None) -> None:
    for key in (env or {}):
        if key in {"PATH", "LANG", "CI"} or key.startswith("LC_") or key.startswith("HARNESS_"):
            continue
        raise HarnessError("invalid_argument", f"environment key is not allowed: {key}")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "docker": "ok"}


@app.post("/internal/v1/sandboxes")
async def create_sandbox(spec: SandboxSpec) -> dict[str, Any]:
    normalized = _normalize_sandbox_spec(spec)
    info = await manager().create(normalized)
    info = await manager().start(info.sandbox_id)
    return info.model_dump(mode="json")


@app.post("/internal/v1/sandboxes/{sandbox_id}/exec")
async def exec_sandbox(sandbox_id: str, body: ExecBody) -> dict[str, Any]:
    _validate_exec_env(body.env)
    result = await manager().exec_command(
        sandbox_id, body.cmd, body.timeout_sec, cwd=body.cwd, env=body.env
    )
    return result.model_dump(mode="json")


@app.post("/internal/v1/sandboxes/{sandbox_id}/kill_pgid")
async def kill_pgid(sandbox_id: str, body: KillPgidBody) -> dict[str, Any]:
    if body.pgid is None:
        active = sorted(
            {
                pgid
                for _, pgid in manager().active_execs.get(sandbox_id, [])
                if pgid is not None
            }
        )
        if not active:
            return {"killed": False, "pgid": None}
        await manager().kill_process_group(sandbox_id, None)
        return {"killed": True, "pgid": active[0]}
    await manager().kill_process_group(sandbox_id, body.pgid)
    return {"killed": True, "pgid": body.pgid}


@app.delete("/internal/v1/sandboxes/{sandbox_id}", response_model=None)
async def delete_sandbox(sandbox_id: str, remove_volume: bool = False) -> Any:
    try:
        await manager().stop(sandbox_id, remove_volume=remove_volume)
    except HarnessError as exc:
        if exc.code == "sandbox_not_found":
            return Response(status_code=204)
        raise
    return {"removed": True}


@app.post("/internal/v1/workspaces/{workspace_id}/checkpoints")
def checkpoint(workspace_id: str, body: CheckpointBody) -> dict[str, Any]:
    key = (workspace_id, body.step_id)
    with _state_lock:
        cached = _checkpoint_cache.get(key)
    if cached is not None:
        return cached
    result = _snapshotter(workspace_id).create_checkpoint(body.step_id, body.metadata)
    payload = result.model_dump(mode="json")
    with _state_lock:
        _checkpoint_cache.setdefault(key, payload)
    return payload


@app.post("/internal/v1/workspaces/{workspace_id}/rollback")
def rollback(workspace_id: str, body: RollbackBody) -> dict[str, Any]:
    snapshotter = _snapshotter(workspace_id)
    snapshotter.rollback_to_step(body.step_id)
    return {"rolled_back": True, "commit_hash": snapshotter.current_head()}


@app.get("/internal/v1/workspaces/{workspace_id}/diff")
def diff(workspace_id: str, from_hash: str, to_hash: str) -> dict[str, Any]:
    if not _HASH_RE.match(from_hash or "") or not _HASH_RE.match(to_hash or ""):
        raise HarnessError("invalid_argument", "from_hash and to_hash must be 40 or 64 hex characters")
    text = _snapshotter(workspace_id).get_diff(from_hash, to_hash)
    return {"diff": text[:_DIFF_LIMIT], "truncated": len(text) > _DIFF_LIMIT}


@app.post("/internal/v1/workspaces/{workspace_id}/files/batch")
def files_batch(workspace_id: str, body: FileBatchBody) -> dict[str, Any]:
    key = (workspace_id, body.batch_id)
    with _state_lock:
        cached = _batch_cache.get(key)
    if cached is not None:
        return cached

    targets: list[tuple[FileOpBody, Path]] = []
    conflicts: list[dict[str, Any]] = []
    for op in body.ops:
        target = _safe_path(workspace_id, op.path)
        targets.append((op, target))
        if op.base_sha256 is not None:
            current = _file_sha256(target)
            if current != op.base_sha256.lower():
                conflicts.append(
                    {
                        "path": op.path,
                        "base_sha256": op.base_sha256,
                        "actual_sha256": current,
                    }
                )

    if conflicts:
        result: dict[str, Any] = {
            "applied": 0,
            "revision": _revisions.get(workspace_id, 0),
            "failed": [],
            "conflicts": conflicts,
        }
        with _state_lock:
            _batch_cache.setdefault(key, result)
        return result

    applied = 0
    failed: list[dict[str, Any]] = []
    for op, target in targets:
        try:
            if op.op == "DELETE":
                target.unlink(missing_ok=True)
            else:
                data = _decode_content(op.patch_or_content)
                expected = op.sha256 or (op.patch_or_content or {}).get("sha256")
                if expected and _sha256(data) != expected.lower():
                    raise ValueError("sha256 mismatch")
                _atomic_write(target, data)
            applied += 1
        except Exception as exc:
            failed.append({"path": op.path, "error": str(exc)})
            break

    if applied:
        _revisions[workspace_id] = _revisions.get(workspace_id, 0) + 1
    result = {
        "applied": applied,
        "revision": _revisions.get(workspace_id, 0),
        "failed": failed,
        "conflicts": [],
    }
    with _state_lock:
        _batch_cache.setdefault(key, result)
    return result


@app.post("/internal/v1/workspaces/{workspace_id}/swarm/merge")
def swarm_merge(workspace_id: str, body: MergeBody) -> dict[str, Any]:
    snapshotter = _snapshotter(workspace_id)
    coordinator = SwarmWorkspaceCoordinator(
        snapshotter,
        _workspace_root(workspace_id),
        workspaces_root=ROOT,
        sandbox_manager=manager(),
    )
    result = coordinator.merge_agent_branch(body.agent_id, body.verify_cmd)
    return result.model_dump(mode="json")
