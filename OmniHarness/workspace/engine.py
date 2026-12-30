"""workspace-engine: 内网 HTTP 契约，唯一持有 Docker socket 与工作区写权限。

该模块实现 spec §6.8 的 9 条 ``/internal/v1`` 路由、Bearer 鉴权与统一错误信封。
所有业务调用都委托给 Task 2–8 已实现的领域对象，本层只做参数校验、幂等与
错误码映射。

并发写语义（明确声明）：``exec`` 与 ``files/batch`` 对同一路径的写入是
last-writer-wins。Same-path writes from exec and files/batch are
last-writer-wins: there is no cross-process per-path CAS, and no
``.local.conflict`` sidecar guarantee. 需要协调的调用方必须自己串行化或使用
``base_sha256`` 做乐观校验；不要把 ``files/batch`` 当作跨进程写锁。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import socket
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Annotated, Any, Iterator, Literal

import docker
from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from .ledger import JsonLedger
from .logging_utils import bind_context, configure_logging, log_context, reset_context
from .models import HarnessError, SandboxSpec
from .paths import (
    assert_safe_leaf,
    ensure_workspace_dir,
    is_reparse_point,
    nofollow_check,
    pinned_root,
    safe_relative_path,
    unlink_nofollow,
)
from .sandbox import SandboxManager
from .snapshot import WorkspaceSnapshotter
from .swarm_merge import SwarmWorkspaceCoordinator

logger = configure_logging()


def _load_engine_token() -> str:
    """读取引擎 Bearer token；缺失时 fail closed（本地开发需显式开启 dev mode）。"""
    token = os.environ.get("HARNESS_ENGINE_TOKEN")
    if token:
        return token
    if os.environ.get("HARNESS_DEV_MODE") == "1":
        return "dev-token"
    raise RuntimeError(
        "HARNESS_ENGINE_TOKEN is not set; refusing to start "
        "(set HARNESS_DEV_MODE=1 only for local development)"
    )


TOKEN = _load_engine_token()
ROOT = pinned_root(os.environ.get("HARNESS_WORKSPACES_ROOT", "/data/workspaces"))
_configured_meta = os.environ.get("HARNESS_META_ROOT")
META_ROOT = pinned_root(
    _configured_meta
    if _configured_meta
    else (
        "/data/harness_meta"
        if str(ROOT).replace("\\", "/").rstrip("/") == "/data/workspaces"
        else ROOT.parent / f".{ROOT.name}.harness_meta"
    )
)

_WORKSPACE_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_HASH_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
_BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
_DIFF_LIMIT = 256 * 1024
_CACHE_LIMIT = 1024
_LOCK_LIMIT = 1024
_ROLLBACK_LEASE_TIMEOUT = 5.0
_RECLAIM_INTERVAL_SEC = float(os.environ.get("HARNESS_RECLAIM_INTERVAL_SEC", "60"))
_RECLAIM_TTL_SEC = int(os.environ.get("HARNESS_RECLAIM_TTL_SEC", "3600"))


def require_token(
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
) -> None:
    """校验 ``Authorization: Bearer <HARNESS_ENGINE_TOKEN>``（常数时间比较）。"""
    expected = f"Bearer {TOKEN}".encode("utf-8")
    presented = (authorization or "").encode("utf-8")
    if not hmac.compare_digest(presented, expected):
        raise HarnessError("auth_failed", "invalid or missing bearer token")


app = FastAPI(
    title="OmniHarness workspace-engine",
    version="0.1.0",
    dependencies=[Depends(require_token)],
)


_manager: SandboxManager | None = None
_manager_lock = threading.Lock()
_workspace_locks: OrderedDict[str, "WorkspaceRWLock"] = OrderedDict()
_batch_locks: OrderedDict[str, threading.Lock] = OrderedDict()
_state_lock = threading.RLock()
_state_ledger = JsonLedger(META_ROOT / "engine_state.json")


class WorkspaceRWLock:
    """Per-workspace readers/writer gate.

    Long-running sandbox execs and edge-sync file batches are both "readers":
    they may mutate different files concurrently and must not block each other
    (otherwise a 500ms sync budget can never hold during a tool call).
    Checkpoint, rollback, branch, merge and sandbox delete stay exclusive so
    they never observe a half-written tree or race an active exec.  The gate is
    non-blocking by default; callers that opt into a timeout loop for the same
    ``workspace_busy`` semantics as the old ``threading.Lock``.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._readers: set[object] = set()
        self._writer: object | None = None

    def acquire(self, *, shared: bool, timeout: float = 0.0) -> object:
        token = object()
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            with self._guard:
                if shared:
                    if self._writer is None:
                        self._readers.add(token)
                        return token
                elif self._writer is None and not self._readers:
                    self._writer = token
                    return token
            if timeout <= 0 or time.monotonic() >= deadline:
                raise HarnessError(
                    "workspace_busy",
                    "workspace already has an active operation",
                    retryable=True,
                )
            time.sleep(0.05)

    def release(self, token: object) -> None:
        with self._guard:
            if self._writer is token:
                self._writer = None
            else:
                self._readers.discard(token)

    def idle(self) -> bool:
        with self._guard:
            return self._writer is None and not self._readers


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


class RollbackCommitBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    commit_hash: str = Field(min_length=1)


class BranchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    commit_hash: str = Field(min_length=1, max_length=128)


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


class SwarmAgentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Same shape as ``SwarmWorkspaceCoordinator._AGENT_ID_RE`` so an invalid id
    # is a typed 422 validation error instead of a domain ``invalid_agent_id``.
    agent_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    base_branch: str | None = Field(default=None, max_length=128)


def _trace_id(request: Request) -> str:
    return getattr(request.state, "request_id", "") or request.headers.get("X-Request-Id", "")


def _status_for(code: str) -> int:
    if code == "auth_failed":
        return 401
    if code.endswith("_not_found"):
        return 404
    if code == "workspace_busy":
        return 409
    if code in {"branch_exists", "worktree_exists"}:
        return 409
    if code in {
        "internal_error",
        "docker_unavailable",
        "sandbox_create_failed",
        "sandbox_start_failed",
        "sandbox_stop_failed",
        "exec_failed",
        "checkpoint_failed",
        "merge_failed",
    }:
        return 500
    return 400


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex
    request.state.request_id = request_id
    token = bind_context(trace_id=request_id)
    started = asyncio.get_running_loop().time()
    try:
        response = await call_next(request)
    finally:
        reset_context(token)
    duration_ms = int((asyncio.get_running_loop().time() - started) * 1000)
    response.headers["X-Request-Id"] = request_id
    logger.info(
        "http request",
        extra={
            "event": "http_request",
            "trace_id": request_id,
            "duration_ms": duration_ms,
            "http_method": request.method,
            "http_path": request.url.path,
            "http_status": response.status_code,
        },
    )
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


def _http_code(status_code: int) -> str:
    if status_code == 404:
        return "not_found"
    if status_code == 405:
        return "method_not_allowed"
    return f"http_{status_code}"


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    detail = exc.detail
    if isinstance(detail, dict):
        code = str(detail.get("code") or _http_code(exc.status_code))
        value = detail.get("message") or detail.get("detail") or detail
        message = str(value)
        payload = {key: item for key, item in detail.items() if key not in {"code", "message", "detail"}}
    else:
        code = _http_code(exc.status_code)
        message = str(detail)
        payload = {}
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "code": code,
            "message": message,
            "detail": payload,
            "trace_id": _trace_id(request),
        },
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={
            "code": "internal_error",
            "message": "internal server error",
            "detail": None,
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


def _engine_mounted_volumes(client: Any) -> set[str]:
    """Discover which named volumes are mounted at the engine's workspace root."""
    hostname = os.environ.get("HOSTNAME") or socket.gethostname()
    try:
        attrs = client.containers.get(hostname).attrs
        mounts = attrs.get("Mounts") or []
        names = {
            mount.get("Name")
            for mount in mounts
            if str(mount.get("Destination", "")).replace("\\", "/").rstrip("/")
            == str(ROOT).replace("\\", "/").rstrip("/")
        }
        names.discard(None)
        if names:
            return names
    except Exception:
        pass
    return {os.environ.get("HARNESS_VOLUME_NAME", "workspace_data")}


def manager() -> SandboxManager:
    """延迟创建 ``SandboxManager``，避免仅导入模块就连接 Docker。"""
    global _manager
    if _manager is None:
        with _manager_lock:
            if _manager is None:
                client = _docker_client()
                _manager = SandboxManager(
                    client,
                    workspaces_root=ROOT,
                    mounted_volumes=_engine_mounted_volumes(client),
                    state_root=META_ROOT,
                )
    return _manager


def _assert_workspace_id(workspace_id: str) -> None:
    if not _WORKSPACE_RE.match(workspace_id):
        raise HarnessError("invalid_argument", f"invalid workspace_id: {workspace_id!r}")


def _validate_branch_name(name: str) -> str:
    """Reject refs that Git could interpret as options or unsafe pathspecs."""
    parts = name.split("/")
    if (
        not _BRANCH_NAME_RE.fullmatch(name)
        or name.startswith("-")
        or ".." in name
        or "//" in name
        or any(part in {"", ".", ".."} for part in parts)
    ):
        raise HarnessError(
            "branch_failed",
            f"invalid branch name: {name!r}",
            detail={"name": name},
        )
    return name


def _workspace_root(workspace_id: str, *, create: bool = True) -> Path:
    _assert_workspace_id(workspace_id)
    return ensure_workspace_dir(ROOT, workspace_id, create=create)


def _snapshotter(workspace_id: str, *, create: bool = True) -> WorkspaceSnapshotter:
    snapshotter = WorkspaceSnapshotter(
        _workspace_root(workspace_id, create=create), metadata_root=META_ROOT
    )
    snapshotter.init()
    return snapshotter


def _safe_path(workspace_id: str, rel_path: str, *, create: bool = True) -> Path:
    root = _workspace_root(workspace_id, create=create)
    return safe_relative_path(root, rel_path, extra_denied=(META_ROOT,))


def _swarm_coordinator(
    workspace_id: str,
    *,
    create: bool = True,
    sandbox: bool = False,
) -> SwarmWorkspaceCoordinator:
    """Build the coordinator shared by every swarm route.

    Merge needs the sandbox manager for verification; create/list do not, so
    they stay usable without touching Docker.  Path resolution, worktree root
    and lease semantics all come from this one construction path.
    """
    return SwarmWorkspaceCoordinator(
        _snapshotter(workspace_id, create=create),
        _workspace_root(workspace_id, create=create),
        workspaces_root=ROOT,
        sandbox_manager=manager() if sandbox else None,
    )


def _workspace_lock(workspace_id: str) -> "WorkspaceRWLock":
    _assert_workspace_id(workspace_id)
    with _state_lock:
        lock = _workspace_locks.get(workspace_id)
        if lock is None:
            lock = WorkspaceRWLock()
            _workspace_locks[workspace_id] = lock
        else:
            _workspace_locks.move_to_end(workspace_id)
        while len(_workspace_locks) > _LOCK_LIMIT:
            oldest_id, oldest_lock = next(iter(_workspace_locks.items()))
            if not oldest_lock.idle():
                break
            _workspace_locks.pop(oldest_id)
        return lock


@contextmanager
def _workspace_lease(
    workspace_id: str, timeout: float = 0.0, *, shared: bool = False
) -> Iterator[None]:
    lock = _workspace_lock(workspace_id)
    try:
        token = lock.acquire(shared=shared, timeout=timeout)
    except HarnessError as exc:
        if exc.code == "workspace_busy":
            raise HarnessError(
                "workspace_busy",
                f"workspace {workspace_id} already has an active operation",
                retryable=True,
            ) from exc
        raise
    try:
        yield
    finally:
        lock.release(token)


def _batch_lock(workspace_id: str) -> threading.Lock:
    """Serialize file batches per workspace.

    The batch lease is shared with exec so a long tool does not block sync, but
    the optimistic ``base_sha256`` check and the write must still be one atomic
    critical section for two sync writers.  This mutex covers only that short
    check+apply window; it is separate from the readers/writer workspace lease.
    """
    _assert_workspace_id(workspace_id)
    with _state_lock:
        lock = _batch_locks.get(workspace_id)
        if lock is None:
            lock = threading.Lock()
            _batch_locks[workspace_id] = lock
        else:
            _batch_locks.move_to_end(workspace_id)
        while len(_batch_locks) > _LOCK_LIMIT:
            oldest_id, oldest_lock = next(iter(_batch_locks.items()))
            if oldest_lock.locked():
                break
            _batch_locks.pop(oldest_id)
        return lock


@contextmanager
def _batch_lease(workspace_id: str) -> Iterator[None]:
    lock = _batch_lock(workspace_id)
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


def _revision_for(workspace_id: str) -> int:
    stored = _state_ledger.get(("revision", workspace_id))
    return int(stored) if isinstance(stored, int) else 0


def _bump_revision(workspace_id: str) -> int:
    with _state_lock:
        value = _state_ledger.update(
            ("revision", workspace_id), lambda previous: int(previous or 0) + 1
        )
        return int(value)


async def _kill_active_execs(workspace_id: str) -> None:
    sandbox_manager = manager()
    for info in await sandbox_manager.list_active():
        if info.workspace_id != workspace_id:
            continue
        try:
            await sandbox_manager.kill_process_group(info.sandbox_id, None)
        except HarnessError as exc:
            if exc.code == "exec_failed" and "no active pgid" in exc.message:
                logger.debug("sandbox %s has no active pgid to kill", info.sandbox_id)
                continue
            logger.warning(
                "rollback could not kill process group for sandbox %s: %s",
                info.sandbox_id,
                exc.message,
            )


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha256(path: Path) -> str | None:
    if not path.is_file() or path.is_symlink():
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


def _atomic_write(root: Path, target: Path, data: bytes) -> None:
    assert_safe_leaf(root, target)
    target.parent.mkdir(parents=True, exist_ok=True)
    original_mode = None
    try:
        original_mode = target.stat().st_mode & 0o777
    except OSError:
        original_mode = None
    mode = original_mode if original_mode is not None else 0o644
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".harness-")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        nofollow_check(target)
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
    try:
        docker.from_env(timeout=2).ping()
    except Exception:
        return {"status": "ok", "docker": "degraded"}
    return {"status": "ok", "docker": "ok"}


@app.post("/internal/v1/sandboxes")
async def create_sandbox(spec: SandboxSpec) -> dict[str, Any]:
    normalized = _normalize_sandbox_spec(spec)
    info = await manager().create(normalized)
    try:
        info = await manager().start(info.sandbox_id)
    except Exception:
        with contextlib.suppress(Exception):
            await manager().stop(info.sandbox_id)
        raise
    return info.model_dump(mode="json")


@app.post("/internal/v1/sandboxes/{sandbox_id}/exec")
async def exec_sandbox(sandbox_id: str, body: ExecBody) -> dict[str, Any]:
    info = await manager().get(sandbox_id)
    # Shared: edge-sync file batches may write other files while a long tool
    # exec is in flight.  Checkpoint/rollback/merge/delete remain exclusive.
    with _workspace_lease(info.workspace_id, shared=True):
        _validate_exec_env(body.env)
        with log_context(workspace_id=info.workspace_id, sandbox_id=sandbox_id):
            result = await manager().exec_command(
                sandbox_id, body.cmd, body.timeout_sec, cwd=body.cwd, env=body.env
            )
            return result.model_dump(mode="json")


@app.post("/internal/v1/sandboxes/{sandbox_id}/kill_pgid")
async def kill_pgid(sandbox_id: str, body: KillPgidBody) -> dict[str, Any]:
    if body.pgid is None:
        active = manager().active_pgids(sandbox_id)
        if not active:
            return {"killed": False, "pgid": None}
        await manager().kill_process_group(sandbox_id, None)
        return {"killed": True, "pgid": active[0]}
    await manager().kill_process_group(sandbox_id, body.pgid)
    return {"killed": True, "pgid": body.pgid}


@app.delete("/internal/v1/sandboxes/{sandbox_id}", response_model=None)
async def delete_sandbox(sandbox_id: str, remove_volume: bool = False) -> Any:
    try:
        info = await manager().get(sandbox_id)
    except HarnessError as exc:
        if exc.code == "sandbox_not_found":
            return Response(status_code=204)
        raise
    try:
        with _workspace_lease(info.workspace_id):
            others = [
                other
                for other in await manager().list_active()
                if other.workspace_id == info.workspace_id
                and other.sandbox_id != sandbox_id
            ]
            if others:
                raise HarnessError(
                    "workspace_busy",
                    f"workspace {info.workspace_id} still has active sandboxes",
                    retryable=True,
                    detail={"workspace_id": info.workspace_id},
                )
            await manager().stop(sandbox_id, remove_volume=remove_volume)
    except HarnessError as exc:
        if exc.code == "sandbox_not_found":
            return Response(status_code=204)
        raise
    return {"removed": True}


@app.post("/internal/v1/workspaces/{workspace_id}/checkpoints")
def checkpoint(workspace_id: str, body: CheckpointBody) -> dict[str, Any]:
    with _workspace_lease(workspace_id):
        with log_context(workspace_id=workspace_id, step_id=body.step_id):
            started = time.monotonic()
            result = _snapshotter(workspace_id).create_checkpoint(body.step_id, body.metadata)
            logger.info(
                "checkpoint created",
                extra={
                    "event": "checkpoint",
                    "workspace_id": workspace_id,
                    "step_id": body.step_id,
                    "noop": result.noop,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                },
            )
            return result.model_dump(mode="json")


@app.post("/internal/v1/workspaces/{workspace_id}/branches")
def create_branch(workspace_id: str, body: BranchBody) -> dict[str, str]:
    """Create a branch at ``commit_hash`` without checking it out."""
    _assert_workspace_id(workspace_id)
    name = _validate_branch_name(body.name)
    with _workspace_lease(workspace_id):
        with log_context(workspace_id=workspace_id):
            snapshotter = _snapshotter(workspace_id)
            resolved = snapshotter.resolve_commit(body.commit_hash)
            existing = snapshotter.git(
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/heads/{name}",
                check=False,
            )
            if existing.returncode == 0:
                current = snapshotter.git(
                    "rev-parse", "--verify", f"refs/heads/{name}"
                ).stdout.strip()
                if current == resolved:
                    # Recovery after a crash between branch creation and the
                    # REWIND event must be able to retry the same branch.
                    return {"branch": name, "commit_hash": resolved}
                raise HarnessError(
                    "branch_exists",
                    f"branch {name!r} already exists",
                    detail={"branch": name},
                )
            resolved = snapshotter.create_branch(name, resolved)
            logger.info(
                "workspace branch created",
                extra={
                    "event": "branch",
                    "workspace_id": workspace_id,
                    "branch": name,
                },
            )
            return {"branch": name, "commit_hash": resolved}


@app.get("/internal/v1/workspaces/{workspace_id}/head")
def workspace_head(workspace_id: str) -> dict[str, Any]:
    """Return the workspace's current HEAD without creating anything."""
    _assert_workspace_id(workspace_id)
    snapshotter = _snapshotter(workspace_id, create=False)
    return {"commit_hash": snapshotter.current_head()}


@app.get("/internal/v1/workspaces/{workspace_id}/checkpoints")
def list_checkpoints(workspace_id: str) -> dict[str, Any]:
    """List checkpoints recorded for the workspace."""
    _assert_workspace_id(workspace_id)
    snapshotter = _snapshotter(workspace_id, create=False)
    return {
        "checkpoints": [
            checkpoint.model_dump(mode="json")
            for checkpoint in snapshotter.list_checkpoints()
        ]
    }


@app.post("/internal/v1/workspaces/{workspace_id}/rollback")
def rollback(workspace_id: str, body: RollbackBody) -> dict[str, Any]:
    _assert_workspace_id(workspace_id)
    # Resolve the step *before* killing anything: a typo must not kill a tool
    # that the agent is still running.
    snapshotter = _snapshotter(workspace_id, create=False)
    target_commit = snapshotter.resolve_step_commit(body.step_id)
    asyncio.run(_kill_active_execs(workspace_id))
    with _workspace_lease(workspace_id, timeout=_ROLLBACK_LEASE_TIMEOUT):
        with log_context(workspace_id=workspace_id, step_id=body.step_id):
            snapshotter.rollback_to(target_commit)
            commit_hash = snapshotter.current_head()
            logger.info(
                "workspace rolled back",
                extra={
                    "event": "rollback",
                    "workspace_id": workspace_id,
                    "step_id": body.step_id,
                },
            )
            return {"rolled_back": True, "commit_hash": commit_hash}


@app.post("/internal/v1/workspaces/{workspace_id}/rollback_commit")
def rollback_commit(
    workspace_id: str, body: RollbackCommitBody
) -> dict[str, Any]:
    """Restore an exact commit (TrajectoryReplayer snapshotter protocol)."""
    _assert_workspace_id(workspace_id)
    if not _HASH_RE.match(body.commit_hash):
        raise HarnessError(
            "invalid_argument",
            "commit_hash must be 40 or 64 hex characters",
        )
    snapshotter = _snapshotter(workspace_id, create=False)
    asyncio.run(_kill_active_execs(workspace_id))
    with _workspace_lease(workspace_id, timeout=_ROLLBACK_LEASE_TIMEOUT):
        with log_context(workspace_id=workspace_id):
            snapshotter.rollback_to(body.commit_hash)
            commit_hash = snapshotter.current_head()
            logger.info(
                "workspace rolled back to commit",
                extra={
                    "event": "rollback_commit",
                    "workspace_id": workspace_id,
                },
            )
            return {"rolled_back": True, "commit_hash": commit_hash}


@app.get("/internal/v1/workspaces/{workspace_id}/diff")
def diff(workspace_id: str, from_hash: str = "", to_hash: str = "") -> dict[str, Any]:
    if not _HASH_RE.match(to_hash or "") or (from_hash and not _HASH_RE.match(from_hash)):
        raise HarnessError("invalid_argument", "to_hash must be 40 or 64 hex characters")
    snapshotter = _snapshotter(workspace_id, create=False)
    text = snapshotter.get_diff(from_hash, to_hash)
    return {"diff": text[:_DIFF_LIMIT], "truncated": len(text) > _DIFF_LIMIT}


def _list_workspace_files(workspace_id: str) -> list[dict[str, Any]]:
    """List the workspace's regular files without following links."""
    try:
        root = _workspace_root(workspace_id, create=False)
    except HarnessError as exc:
        if exc.code == "workspace_not_found":
            return []
        raise
    files: list[dict[str, Any]] = []
    reserved = {".git", ".harness_git"}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            name
            for name in dirnames
            if name not in reserved
            and not is_reparse_point(Path(dirpath) / name)
        ]
        for name in filenames:
            target = Path(dirpath) / name
            if target.is_symlink() or is_reparse_point(target):
                continue
            try:
                relative = target.relative_to(root)
            except ValueError:
                continue
            if any(part in reserved for part in relative.parts):
                continue
            try:
                data = target.read_bytes()
                info = target.stat()
            except OSError:
                continue
            files.append(
                {
                    "path": relative.as_posix(),
                    "sha256": _sha256(data),
                    "size": len(data),
                    "mode": int(info.st_mode & 0o777),
                }
            )
    files.sort(key=lambda item: item["path"])
    return files


@app.get("/internal/v1/workspaces/{workspace_id}/files")
def read_file(workspace_id: str, path: str | None = None) -> Any:
    """Return one file's bytes, or the workspace listing when path is absent.

    ``?path=...`` is the read route used for reverse pushes.  Without ``path``
    the route returns ``{"files": [{path, sha256, size, mode}]}`` so a fresh
    gateway can bootstrap its index from the authoritative cloud workspace.
    Both forms are read-only and never create the workspace.
    """
    if path is None:
        return {"files": _list_workspace_files(workspace_id)}
    if not isinstance(path, str) or "\x00" in path or "\\" in path:
        raise HarnessError(
            "path_escape", f"path must be a POSIX relative path: {path!r}"
        )
    target = _safe_path(workspace_id, path, create=False)
    if target.is_symlink() or not target.is_file():
        raise HarnessError(
            "file_not_found", f"file {path!r} not found", detail={"path": path}
        )
    nofollow_check(target)
    try:
        data = target.read_bytes()
    except FileNotFoundError as exc:
        raise HarnessError(
            "file_not_found", f"file {path!r} not found", detail={"path": path}
        ) from exc
    return Response(content=data, media_type="application/octet-stream")


@app.post("/internal/v1/workspaces/{workspace_id}/files/batch")
def files_batch(workspace_id: str, body: FileBatchBody) -> dict[str, Any]:
    with _batch_lease(workspace_id):
        return _files_batch_locked(workspace_id, body)


def _batch_ops_digest(ops: list[FileOpBody]) -> str:
    """Stable digest of the batch contents, independent of request order keys."""
    canonical = json.dumps(
        [op.model_dump(mode="json") for op in ops],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _files_batch_locked(workspace_id: str, body: FileBatchBody) -> dict[str, Any]:
    root = _workspace_root(workspace_id)
    key = ("batch", workspace_id, body.batch_id, _batch_ops_digest(body.ops))
    # Shared with exec: sync must not wait for a long-running tool.  Checkpoint
    # and rollback stay exclusive, so they never snapshot a half-applied batch.
    with _workspace_lease(workspace_id, shared=True):
        cached = _state_ledger.get(key)
        if isinstance(cached, dict):
            return cached

        targets: list[tuple[FileOpBody, Path]] = []
        conflicts: list[dict[str, Any]] = []
        for op in body.ops:
            target = _safe_path(workspace_id, op.path)
            targets.append((op, target))
            current = _file_sha256(target)
            if op.base_sha256 is not None:
                if current != op.base_sha256.lower():
                    conflicts.append(
                        {
                            "path": op.path,
                            "base_sha256": op.base_sha256,
                            "actual_sha256": current,
                        }
                    )
                continue
            # An absent base is create-only for UPSERT and absent-only for
            # DELETE.  It must never authorise an unconditional overwrite or a
            # delete of an existing cloud file.
            if op.op == "DELETE":
                if current is not None:
                    conflicts.append(
                        {
                            "path": op.path,
                            "base_sha256": None,
                            "actual_sha256": current,
                        }
                    )
            elif current is not None:
                declared = op.sha256 or (op.patch_or_content or {}).get("sha256")
                if not declared or str(declared).lower() != current:
                    conflicts.append(
                        {
                            "path": op.path,
                            "base_sha256": None,
                            "actual_sha256": current,
                        }
                    )

        if conflicts:
            result: dict[str, Any] = {
                "applied": 0,
                "revision": _revision_for(workspace_id),
                "failed": [],
                "conflicts": conflicts,
            }
            _state_ledger.put(key, result)
            return result

        applied = 0
        failed: list[dict[str, Any]] = []
        # Preflight every operation before touching the tree so a malformed
        # later op cannot leave the batch half-applied.
        prepared: list[tuple[FileOpBody, Path, bytes | None]] = []
        for op, target in targets:
            try:
                assert_safe_leaf(root, target)
                if op.op == "DELETE":
                    prepared.append((op, target, None))
                else:
                    data = _decode_content(op.patch_or_content)
                    expected = op.sha256 or (op.patch_or_content or {}).get("sha256")
                    if expected and _sha256(data) != expected.lower():
                        raise ValueError("sha256 mismatch")
                    prepared.append((op, target, data))
            except Exception as exc:
                failed.append({"path": op.path, "error": str(exc)})
        if not failed:
            for op, target, data in prepared:
                try:
                    if op.op == "DELETE":
                        unlink_nofollow(target)
                    else:
                        assert data is not None
                        _atomic_write(root, target, data)
                    applied += 1
                except Exception as exc:
                    failed.append({"path": op.path, "error": str(exc)})
                    break

        revision = _bump_revision(workspace_id) if applied else _revision_for(workspace_id)
        result = {
            "applied": applied,
            "revision": revision,
            "failed": failed,
            "conflicts": [],
        }
        _state_ledger.put(key, result)
        with log_context(workspace_id=workspace_id):
            logger.info(
                "file batch applied",
                extra={
                    "event": "files_batch",
                    "workspace_id": workspace_id,
                    "applied": applied,
                    "failed": len(failed),
                },
            )
        return result


@app.post("/internal/v1/workspaces/{workspace_id}/swarm/agents")
def create_swarm_agent(
    workspace_id: str, body: SwarmAgentBody
) -> dict[str, Any]:
    """Create one agent branch plus its isolated worktree at HEAD."""
    _assert_workspace_id(workspace_id)
    if body.base_branch is not None:
        _validate_branch_name(body.base_branch)
    with _workspace_lease(workspace_id):
        with log_context(workspace_id=workspace_id, agent_id=body.agent_id):
            started = time.monotonic()
            result = _swarm_coordinator(workspace_id).create_agent_workspace(
                body.agent_id, body.base_branch
            )
            logger.info(
                "swarm agent workspace created",
                extra={
                    "event": "swarm_agent_create",
                    "workspace_id": workspace_id,
                    "agent_id": result.agent_id,
                    "branch": result.branch,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                },
            )
            return result.model_dump(mode="json")


@app.get("/internal/v1/workspaces/{workspace_id}/swarm/agents")
def list_swarm_agents(workspace_id: str) -> dict[str, Any]:
    """List agent worktrees; a missing workspace has no agent branches."""
    _assert_workspace_id(workspace_id)
    try:
        coordinator = _swarm_coordinator(workspace_id, create=False)
    except HarnessError as exc:
        if exc.code == "workspace_not_found":
            return {"agents": []}
        raise
    return {
        "agents": [
            agent.model_dump(mode="json")
            for agent in coordinator.list_agent_workspaces()
        ]
    }


@app.post("/internal/v1/workspaces/{workspace_id}/swarm/merge")
def swarm_merge(workspace_id: str, body: MergeBody) -> dict[str, Any]:
    with _workspace_lease(workspace_id):
        with log_context(workspace_id=workspace_id):
            started = time.monotonic()
            coordinator = _swarm_coordinator(workspace_id, sandbox=True)
            result = coordinator.merge_agent_branch(body.agent_id, body.verify_cmd)
            logger.info(
                "swarm merge finished",
                extra={
                    "event": "swarm_merge",
                    "workspace_id": workspace_id,
                    "status": result.status,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                },
            )
            return result.model_dump(mode="json")


async def _reclaim_loop(sandbox_manager: SandboxManager, interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            report = await sandbox_manager.reclaim_expired(ttl_sec=_RECLAIM_TTL_SEC)
            if report.removed or report.errors:
                logger.info(
                    "periodic reclaim",
                    extra={
                        "event": "reclaim",
                        "removed": len(report.removed),
                        "errors": len(report.errors),
                    },
                )
        except Exception:
            logger.exception("periodic reclaim failed")


@asynccontextmanager
async def lifespan(application: FastAPI):
    task: asyncio.Task | None = None
    try:
        sandbox_manager = manager()
        try:
            await sandbox_manager.restore()
            await sandbox_manager.reclaim_expired(ttl_sec=_RECLAIM_TTL_SEC)
        except Exception:
            logger.exception("startup reclaim failed")
        task = asyncio.create_task(_reclaim_loop(sandbox_manager, _RECLAIM_INTERVAL_SEC))
        application.state.reclaim_task = task
        application.state.last_reclaim_task = task
        yield
    finally:
        application.state.reclaim_task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


app.router.lifespan_context = lifespan
