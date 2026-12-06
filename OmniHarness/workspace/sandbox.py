from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .ledger import JsonLedger
from .models import ExecResult, HarnessError, ReclaimReport, SandboxInfo, SandboxSpec
from .paths import (
    assert_real_directory,
    ensure_workspace_dir,
    remove_workspace_tree,
)
from .retry import call_with_retry, exception_status_code

try:  # docker SDK is absent in some unit-test environments; fakes raise KeyError instead
    from docker.errors import APIError, NotFound
except ModuleNotFoundError:  # pragma: no cover - only hit when docker SDK is not installed
    NotFound = KeyError  # type: ignore[assignment,misc]
    APIError = RuntimeError  # type: ignore[assignment,misc]

try:  # Ulimit is part of the docker SDK; tests use an injectable fake
    from docker.types import Ulimit
except ModuleNotFoundError:  # pragma: no cover
    Ulimit = None  # type: ignore[assignment]


logger = logging.getLogger(__name__)

_EXEC_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_RESERVED_EXEC_ENV = frozenset({"HARNESS_EXEC_ID"})
_LABEL_MANAGED = "omniharness.managed"
_LABEL_WORKSPACE = "omniharness.workspace_id"
_LABEL_SANDBOX = "omniharness.sandbox_id"
_LABEL_CREATED = "omniharness.created_at"
_LABEL_LAST_USED = "omniharness.last_used_at"
_LABEL_TTL = "omniharness.ttl_sec"
_LABEL_OWNER_PID = "omniharness.owner_pid"
_LABEL_WORKDIR = "omniharness.workdir"
_LABEL_VOLUME = "omniharness.volume_name"
_LABEL_IMAGE = "omniharness.image"
_LABEL_POLICY = "omniharness.network_policy"
_TOUCH_INTERVAL_SEC = 30.0
_DEFAULT_VOLUME = "workspace_data"
_TMPFS_OPTS = "rw,noexec,nosuid,size=64m"


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse_iso(value: str | None, fallback: datetime) -> datetime:
    if not value:
        return fallback
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return fallback
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class SandboxManager:
    def __init__(
        self,
        client: Any,
        *,
        workspaces_root: Path = Path("/data/workspaces"),
        now: Callable[[], datetime] | None = None,
        mounted_volumes: set[str] | None = None,
        retry_sleep: Callable[[float], None] = time.sleep,
        state_root: Path | None = None,
    ) -> None:
        self._client = client
        self._root = Path(workspaces_root)
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._retry_sleep = retry_sleep
        self._state = JsonLedger(Path(state_root) / "sandboxes.json") if state_root else None
        self._lock = threading.RLock()
        self._map: dict[str, str] = {}
        self._infos: dict[str, SandboxInfo] = {}
        self._specs: dict[str, SandboxSpec] = {}
        self._last_label_write: dict[str, datetime] = {}
        self._mounted_volumes: set[str] = (
            set(mounted_volumes) if mounted_volumes is not None else {_DEFAULT_VOLUME}
        )
        self.active_execs: dict[str, list[tuple[str, int | None]]] = {}

    # --------------------------------------------------------------- plumbing
    def _docker_retry(self, func: Callable[[], Any]) -> Any:
        return call_with_retry(func, sleep=self._retry_sleep)

    def _map_docker_error(
        self,
        exc: BaseException,
        *,
        code: str,
        message: str,
        retryable: bool = True,
    ) -> HarnessError:
        detail = {"cause": str(exc)}
        status = exception_status_code(exc)
        if status is not None:
            detail["status_code"] = status
        return HarnessError(code, message, retryable=retryable, detail=detail)

    def _container(self, sandbox_id: str):
        with self._lock:
            container_id = self._map.get(sandbox_id)
        if not container_id:
            raise HarnessError("sandbox_not_found", f"sandbox {sandbox_id} not found")
        try:
            return self._docker_retry(lambda: self._client.containers.get(container_id))
        except (NotFound, KeyError) as exc:
            raise HarnessError("sandbox_not_found", f"sandbox {sandbox_id} not found") from exc
        except Exception as exc:
            raise self._map_docker_error(
                exc, code="docker_unavailable", message="container lookup failed"
            ) from exc

    def _info(self, sandbox_id: str) -> SandboxInfo:
        with self._lock:
            if sandbox_id not in self._infos:
                raise HarnessError("sandbox_not_found", f"sandbox {sandbox_id} not found")
            return self._infos[sandbox_id]

    def _spec(self, sandbox_id: str) -> SandboxSpec:
        with self._lock:
            if sandbox_id not in self._specs:
                raise HarnessError("sandbox_not_found", f"sandbox {sandbox_id} not found")
            return self._specs[sandbox_id]

    def _forget(self, sandbox_id: str) -> None:
        with self._lock:
            self._map.pop(sandbox_id, None)
            self._infos.pop(sandbox_id, None)
            self._specs.pop(sandbox_id, None)
            self._last_label_write.pop(sandbox_id, None)
            self.active_execs.pop(sandbox_id, None)

    def _validate_workdir(self, spec: SandboxSpec) -> Path:
        """Return the workspace root, rejecting paths outside the manager root."""
        root = self._root
        allowed = (
            (root / spec.workspace_id).as_posix(),
            (root / ".harness_worktrees" / spec.workspace_id).as_posix(),
        )
        workdir = spec.workdir.replace("\\", "/").rstrip("/")
        if not any(workdir == path or workdir.startswith(path + "/") for path in allowed):
            raise HarnessError(
                "path_escape",
                f"workdir {spec.workdir} is outside manager root {self._root}",
            )
        workspace_root = root / spec.workspace_id
        if os.path.lexists(workspace_root):
            assert_real_directory(Path(os.path.realpath(root)), Path(os.path.realpath(workspace_root)))
        workdir_path = Path(os.path.abspath(workdir))
        if os.path.lexists(workdir_path):
            from .paths import assert_no_symlink_components

            assert_no_symlink_components(Path(os.path.abspath(root)), workdir_path)
        return workspace_root

    def _append_proxy_env(self, spec: SandboxSpec) -> dict[str, str]:
        environment = dict(spec.env)
        if spec.network.mode == "allowlist_proxy":
            proxy = spec.network.proxy_url
            if not proxy:  # model validation normally guarantees this
                raise HarnessError("invalid_argument", "allowlist_proxy requires proxy_url")
            environment.update(
                {
                    "HTTP_PROXY": proxy,
                    "HTTPS_PROXY": proxy,
                    "http_proxy": proxy,
                    "https_proxy": proxy,
                    "NO_PROXY": "127.0.0.1,localhost",
                }
            )
        return environment

    def _hardened_create_kwargs(self, spec: SandboxSpec, labels: dict[str, str]) -> dict[str, Any]:
        limits = spec.limits
        kwargs: dict[str, Any] = {
            "image": spec.image,
            "command": ["sleep", "infinity"],
            "working_dir": spec.workdir,
            "environment": self._append_proxy_env(spec),
            "labels": labels,
            "volumes": {spec.volume_name: {"bind": "/data/workspaces", "mode": "rw"}},
            "network_disabled": spec.network_disabled,
            "mem_limit": limits.mem_limit,
            "memswap_limit": limits.memswap_limit,
            "pids_limit": limits.pids_limit,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "read_only": True,
            "tmpfs": {"/tmp": _TMPFS_OPTS},
        }
        if limits.cpu_quota is not None:
            kwargs["cpu_quota"] = limits.cpu_quota
            kwargs["cpu_period"] = limits.cpu_period
        elif limits.nano_cpus is not None:
            kwargs["nano_cpus"] = limits.nano_cpus
        if Ulimit is not None:
            kwargs["ulimits"] = [Ulimit(name="nofile", soft=limits.nofile, hard=limits.nofile)]
        return kwargs

    # ------------------------------------------------------------------ lifecycle
    async def create(self, spec: SandboxSpec) -> SandboxInfo:
        if spec.network.mode == "allowlist_proxy":
            raise HarnessError(
                "not_implemented",
                "allowlist_proxy is not implemented; use network=none",
            )
        root = self._validate_workdir(spec)
        for key in spec.env:
            if key in _RESERVED_EXEC_ENV:
                raise HarnessError("invalid_argument", f"environment key is reserved: {key!r}")
        volume = spec.volume_name
        if volume not in self._mounted_volumes:
            raise HarnessError(
                "sandbox_create_failed",
                "volume is not mounted by workspace-engine",
                detail={"reason": "volume_not_mounted", "volume_name": volume},
            )
        try:
            await asyncio.to_thread(
                self._docker_retry, lambda: self._client.volumes.get(volume)
            )
        except (NotFound, KeyError):
            try:
                await asyncio.to_thread(
                    self._docker_retry, lambda: self._client.volumes.create(volume)
                )
            except Exception as exc:
                raise self._map_docker_error(
                    exc, code="sandbox_create_failed", message="volume create failed"
                ) from exc
        except Exception as exc:
            raise self._map_docker_error(
                exc, code="sandbox_create_failed", message="volume lookup failed"
            ) from exc

        ensure_workspace_dir(root, spec.workspace_id, create=True)
        now = self._now()
        sandbox_id = f"ws-{spec.workspace_id}-{uuid.uuid4().hex[:8]}"
        labels = {
            **spec.labels,
            _LABEL_MANAGED: "true",
            _LABEL_WORKSPACE: spec.workspace_id,
            _LABEL_SANDBOX: sandbox_id,
            _LABEL_CREATED: _iso(now),
            _LABEL_LAST_USED: _iso(now),
            _LABEL_TTL: str(spec.ttl_sec),
            _LABEL_OWNER_PID: str(os.getpid()),
            _LABEL_WORKDIR: spec.workdir,
            _LABEL_VOLUME: volume,
            _LABEL_IMAGE: spec.image,
            _LABEL_POLICY: spec.network.mode,
        }
        kwargs = self._hardened_create_kwargs(spec, labels)
        try:
            container = await asyncio.to_thread(
                self._docker_retry, lambda: self._client.containers.create(**kwargs)
            )
        except Exception as exc:
            raise self._map_docker_error(
                exc, code="sandbox_create_failed", message="container create failed"
            ) from exc

        info = SandboxInfo(
            sandbox_id=sandbox_id,
            container_id=container.id,
            workspace_id=spec.workspace_id,
            volume_name=volume,
            workdir=spec.workdir,
            status="created",
            created_at=now,
            last_used_at=now,
        )
        with self._lock:
            self._map[sandbox_id] = container.id
            self._infos[sandbox_id] = info
            self._specs[sandbox_id] = spec
        logger.info(
            "sandbox created",
            extra={
                "event": "sandbox_create",
                "sandbox_id": sandbox_id,
                "workspace_id": spec.workspace_id,
            },
        )
        return info

    async def start(self, sandbox_id: str) -> SandboxInfo:
        container = self._container(sandbox_id)
        try:
            await asyncio.to_thread(self._docker_retry, container.start)
        except Exception as exc:
            raise self._map_docker_error(
                exc, code="sandbox_start_failed", message="container start failed"
            ) from exc
        try:
            # Docker Desktop + socket-proxy can take several seconds to make a
            # freshly started container visible as running.  Checking status is
            # cheap; probing with ``exec_run`` can itself take >5s over the
            # socket proxy and time out even though the container is healthy.
            deadline = time.monotonic() + 15.0
            last_error: Exception | None = None
            while time.monotonic() < deadline:
                try:
                    await asyncio.to_thread(container.reload)
                    if container.status == "running":
                        break
                except Exception as exc:  # daemon still starting
                    last_error = exc
                await asyncio.sleep(0.2)
            else:
                raise HarnessError(
                    "sandbox_start_failed",
                    "container readiness probe failed",
                    retryable=True,
                    detail={"cause": str(last_error or "")},
                )
        except HarnessError:
            raise
        except Exception as exc:
            raise self._map_docker_error(
                exc,
                code="sandbox_start_failed",
                message="container readiness probe failed",
            ) from exc
        with self._lock:
            info = self._info(sandbox_id).model_copy(update={"status": "running"})
            self._infos[sandbox_id] = info
        return info

    async def get(self, sandbox_id: str) -> SandboxInfo:
        try:
            self._container(sandbox_id)
        except HarnessError as exc:
            if exc.code == "sandbox_not_found":
                self._forget(sandbox_id)
            raise
        info = self._info(sandbox_id)
        self._touch(sandbox_id)
        return info

    def _touch(self, sandbox_id: str) -> None:
        now = self._now()
        with self._lock:
            info = self._infos.get(sandbox_id)
            if info is None:
                return
            self._infos[sandbox_id] = info.model_copy(update={"last_used_at": now})
            last = self._last_label_write.get(sandbox_id)
            if last is not None and (now - last).total_seconds() < _TOUCH_INTERVAL_SEC:
                return
            self._last_label_write[sandbox_id] = now
        if self._state is not None:
            self._state.put(("last_used", sandbox_id), _iso(now))
        container = None
        try:
            container = self._client.containers.get(info.container_id)
        except Exception:
            container = None
        if container is not None:
            try:
                container.labels[_LABEL_LAST_USED] = _iso(now)
            except Exception:
                pass

    async def list_active(self) -> list[SandboxInfo]:
        with self._lock:
            return [
                info
                for info in self._infos.values()
                if info.status in {"created", "running"}
            ]

    async def stop(self, sandbox_id: str, *, remove_volume: bool = False) -> None:
        info = self._info(sandbox_id)
        if remove_volume:
            with self._lock:
                others = [
                    other
                    for other in self._infos.values()
                    if other.workspace_id == info.workspace_id
                    and other.sandbox_id != sandbox_id
                    and other.status in {"created", "running"}
                ]
            if others:
                raise HarnessError(
                    "workspace_busy",
                    f"workspace {info.workspace_id} still has active sandboxes",
                    retryable=True,
                    detail={"workspace_id": info.workspace_id},
                )
        try:
            container = self._container(sandbox_id)
        except HarnessError as exc:
            if exc.code == "sandbox_not_found":
                self._forget(sandbox_id)
            raise
        try:
            await asyncio.to_thread(self._docker_retry, container.stop)
            await asyncio.to_thread(
                self._docker_retry, lambda: container.remove(force=True)
            )
        except (NotFound, KeyError) as exc:
            raise HarnessError("sandbox_not_found", f"sandbox {sandbox_id} not found") from exc
        except Exception as exc:
            raise self._map_docker_error(
                exc, code="sandbox_stop_failed", message="container stop failed"
            ) from exc
        with self._lock:
            self._map.pop(sandbox_id, None)
            self._infos.pop(sandbox_id, None)
            self._specs.pop(sandbox_id, None)
            self._last_label_write.pop(sandbox_id, None)
            self.active_execs.pop(sandbox_id, None)
        if remove_volume:
            try:
                remove_workspace_tree(self._root, info.workspace_id)
            except HarnessError:
                raise
            except Exception as exc:
                raise HarnessError(
                    "sandbox_stop_failed",
                    "workspace cleanup failed",
                    retryable=True,
                    detail={"cause": str(exc), "workspace_id": info.workspace_id},
                ) from exc

    def _usage_bytes(self, workspace_id: str) -> int:
        from .paths import is_reparse_point

        roots = [self._root / workspace_id, self._root / ".harness_worktrees" / workspace_id]
        total = 0
        for root in roots:
            if not root.exists() or root.is_symlink() or is_reparse_point(root):
                continue
            for path in root.rglob("*"):
                try:
                    if path.is_symlink() or is_reparse_point(path):
                        continue
                    if path.is_file():
                        total += path.stat().st_size
                except OSError:
                    continue
        return total

    def _validate_exec_cwd(self, info: SandboxInfo, cwd: str) -> str:
        raw_cwd = str(cwd)
        # Reject parent traversal before any normalization; resolving it would
        # otherwise hide the escape behind a path that starts with the root.
        if ".." in re.split(r"[\\/]", raw_cwd):
            raise HarnessError(
                "path_escape", f"cwd {cwd} contains a parent segment"
            )
        root = self._root.resolve(strict=False)
        allowed = (
            (root / info.workspace_id).resolve(strict=False),
            (root / ".harness_worktrees" / info.workspace_id).resolve(
                strict=False
            ),
        )
        candidate = Path(raw_cwd).resolve(strict=False)
        if not any(candidate.is_relative_to(path) for path in allowed):
            raise HarnessError(
                "path_escape", f"cwd {cwd} is outside workspace roots"
            )
        absolute = Path(os.path.abspath(raw_cwd))
        if os.path.lexists(absolute):
            from .paths import assert_no_symlink_components

            assert_no_symlink_components(Path(os.path.abspath(root)), absolute)
        return raw_cwd.replace("\\", "/").rstrip("/") or "/"

    # ---------------------------------------------------------------- processes
    def active_pgids(self, sandbox_id: str) -> list[int]:
        with self._lock:
            return sorted(
                {
                    pgid
                    for _, pgid in self.active_execs.get(sandbox_id, [])
                    if pgid is not None
                }
            )

    def _register_exec(self, sandbox_id: str, exec_id: str) -> None:
        with self._lock:
            self.active_execs.setdefault(sandbox_id, []).append((exec_id, None))

    def _set_exec_pgid(self, sandbox_id: str, exec_id: str, pgid: int) -> None:
        with self._lock:
            entries = self.active_execs.get(sandbox_id)
            if not entries:
                return
            for index, (tracked_id, _) in enumerate(entries):
                if tracked_id == exec_id:
                    entries[index] = (exec_id, pgid)
                    return

    def _deregister_exec(self, sandbox_id: str, exec_id: str) -> None:
        with self._lock:
            entries = self.active_execs.get(sandbox_id)
            if not entries:
                return
            remaining = [entry for entry in entries if entry[0] != exec_id]
            if remaining:
                self.active_execs[sandbox_id] = remaining
            else:
                self.active_execs.pop(sandbox_id, None)

    def _prune_exec_pgids(self, sandbox_id: str, pgids: set[int]) -> None:
        with self._lock:
            entries = self.active_execs.get(sandbox_id)
            if not entries:
                return
            remaining = [entry for entry in entries if entry[1] not in pgids]
            if remaining:
                self.active_execs[sandbox_id] = remaining
            else:
                self.active_execs.pop(sandbox_id, None)

    async def exec_command(
        self,
        sandbox_id: str,
        cmd: str | list[str],
        timeout_sec: float,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        on_output: Callable[[str, str], None] | None = None,
    ) -> ExecResult:
        info = self._info(sandbox_id)
        limits = self._spec(sandbox_id).limits
        if limits.disk_quota_mb is not None:
            if self._usage_bytes(info.workspace_id) > limits.disk_quota_mb * 1024 * 1024:
                raise HarnessError("quota_exceeded", "workspace disk quota exceeded")
        workdir = self._validate_exec_cwd(info, cwd or info.workdir)
        for key in (env or {}):
            if key in _RESERVED_EXEC_ENV or not key:
                raise HarnessError("invalid_argument", f"environment key is reserved: {key!r}")
        container = self._container(sandbox_id)
        exec_id = uuid.uuid4().hex
        if not _EXEC_ID_RE.match(exec_id):  # pragma: no cover - uuid4 hex always matches
            raise HarnessError("internal_error", "generated exec id is invalid")
        argv = list(cmd) if isinstance(cmd, list) else ["sh", "-lc", cmd]
        wrapped = ["/usr/local/bin/harness-exec", *argv]
        environment = {**(env or {}), "HARNESS_EXEC_ID": exec_id}
        started = time.monotonic()
        try:
            exec_obj = await asyncio.to_thread(
                self._docker_retry,
                lambda: container.client.api.exec_create(
                    container.id,
                    wrapped,
                    environment=environment,
                    workdir=workdir,
                ),
            )
        except Exception as exc:
            raise self._map_docker_error(
                exc, code="exec_failed", message="exec create failed"
            ) from exc

        self._register_exec(sandbox_id, exec_id)
        stdout: list[bytes] = []
        stderr: list[bytes] = []
        detail: dict = {}
        timed_out = False
        truncated = False
        total_bytes = 0
        read_error: str | None = None
        stream = None
        pgid_task: asyncio.Task[int | None] | None = None
        reader: asyncio.Task | None = None

        def append(bucket: list[bytes], chunk: bytes, stream_name: str) -> None:
            nonlocal truncated, total_bytes
            remaining = 1024 * 1024 - total_bytes
            if remaining <= 0:
                truncated = True
                return
            if len(chunk) > remaining:
                chunk = chunk[:remaining]
                truncated = True
            bucket.append(chunk)
            total_bytes += len(chunk)
            if on_output is not None:
                on_output(stream_name, chunk.decode("utf-8", "replace"))

        def read() -> None:
            nonlocal read_error, truncated, total_bytes
            try:
                for out, err in stream:
                    if out:
                        append(stdout, out, "stdout")
                    if err:
                        append(stderr, err, "stderr")
            except Exception as exc:
                read_error = f"stream read failed: {exc}"
                message = read_error.encode("utf-8", "replace")
                remaining = 1024 * 1024 - total_bytes
                if remaining > 0:
                    stderr.append(message[:remaining])
                    total_bytes += min(len(message), remaining)
                if len(message) > remaining:
                    truncated = True

        try:
            try:
                stream = await asyncio.to_thread(
                    self._docker_retry,
                    lambda: container.client.api.exec_start(
                        exec_obj["Id"], stream=True, demux=True
                    ),
                )
            except Exception as exc:
                raise self._map_docker_error(
                    exc, code="exec_failed", message="exec start failed"
                ) from exc
            pgid_task = asyncio.create_task(self._track_pgid(sandbox_id, container, exec_id))
            reader = asyncio.create_task(asyncio.to_thread(read))
            done, _ = await asyncio.wait({reader}, timeout=timeout_sec)
            if not done:
                timed_out = True
                pgid = await pgid_task
                if pgid is not None:
                    await self._kill_pgid(container, pgid)
                try:
                    stream.close()
                except Exception:
                    pass
                await asyncio.wait({reader}, timeout=1)
                if pgid is not None and await self._pgid_survives(container, pgid):
                    detail["pgid_leaked"] = True
                    logger.warning(
                        "exec %s in sandbox %s leaked pgid %s after timeout",
                        exec_id,
                        sandbox_id,
                        pgid,
                    )
        finally:
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
            if pgid_task is not None:
                if not pgid_task.done():
                    pgid_task.cancel()
                try:
                    await pgid_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            if reader is not None:
                if not reader.done():
                    reader.cancel()
                try:
                    await reader
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            self._deregister_exec(sandbox_id, exec_id)
            await self._remove_pgid_file(container, exec_id)

        duration_ms = int((time.monotonic() - started) * 1000)
        if timed_out:
            code = 124
        elif read_error is not None:
            code = 1
        else:
            try:
                inspected = await asyncio.to_thread(
                    container.client.api.exec_inspect, exec_obj["Id"]
                )
                code = inspected.get("ExitCode", 1)
                if code is None:
                    code = 1
            except Exception:
                code = 1
        with self._lock:
            self._infos[sandbox_id] = info.model_copy(update={"last_used_at": self._now()})
        self._touch(sandbox_id)
        logger.info(
            "exec finished",
            extra={
                "event": "sandbox_exec",
                "sandbox_id": sandbox_id,
                "workspace_id": info.workspace_id,
                "duration_ms": duration_ms,
                "exit_code": code,
                "timed_out": timed_out,
            },
        )
        return ExecResult(
            exit_code=code,
            stdout=b"".join(stdout).decode("utf-8", "replace"),
            stderr=b"".join(stderr).decode("utf-8", "replace"),
            duration_ms=duration_ms,
            timed_out=timed_out,
            truncated=truncated,
            detail=detail,
        )

    async def _track_pgid(self, sandbox_id: str, container, exec_id: str) -> int | None:
        pgid = await self._read_pgid(container, exec_id)
        if pgid is not None:
            self._set_exec_pgid(sandbox_id, exec_id, pgid)
        return pgid

    async def _read_pgid(self, container, exec_id: str, timeout_sec: float = 2.0) -> int | None:
        if not _EXEC_ID_RE.match(exec_id):  # pragma: no cover - defensive
            return None
        deadline = time.monotonic() + timeout_sec
        while True:
            try:
                result = await asyncio.to_thread(
                    container.exec_run,
                    ["cat", f"/tmp/harness/{exec_id}.pgid"],
                )
                text = result.output.decode("utf-8", "replace").strip()
                if text.isdigit():
                    return int(text)
            except Exception:
                pass
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.1)

    async def _remove_pgid_file(self, container, exec_id: str) -> None:
        try:
            await asyncio.to_thread(
                container.exec_run,
                ["rm", "-f", f"/tmp/harness/{exec_id}.pgid"],
            )
        except Exception:
            pass

    async def _pgid_survives(self, container, pgid: int, timeout_sec: float = 2.0) -> bool:
        if not isinstance(pgid, int) or isinstance(pgid, bool):
            return False
        deadline = time.monotonic() + timeout_sec
        while True:
            script = f"ps -eo pgid=,stat= | awk '$1 == {int(pgid)} && $2 !~ /^Z/ {{print}}'"
            try:
                result = await asyncio.to_thread(
                    container.exec_run,
                    ["sh", "-c", script],
                )
            except Exception as exc:
                logger.warning(
                    "pgid %s residual check failed in container %s: %s",
                    pgid,
                    getattr(container, "id", "unknown"),
                    exc,
                )
                return False
            if result.exit_code != 0:
                logger.warning(
                    "pgid %s residual check exited %s in container %s",
                    pgid,
                    result.exit_code,
                    getattr(container, "id", "unknown"),
                )
                return False
            alive = bool(result.output.decode("utf-8", "replace").strip())
            if not alive:
                return False
            if time.monotonic() >= deadline:
                return True
            await asyncio.sleep(0.1)

    async def _kill_pgid(self, container, pgid: int) -> None:
        try:
            exec_obj = await asyncio.to_thread(
                container.client.api.exec_create,
                container.id,
                ["kill", "-KILL", "--", f"-{int(pgid)}"],
            )
            await asyncio.to_thread(container.client.api.exec_start, exec_obj["Id"])
        except Exception:
            # Killing a group that already exited is not an exec failure.
            pass

    async def kill_process_group(self, sandbox_id: str, pgid: int | None = None) -> None:
        try:
            container = self._container(sandbox_id)
        except HarnessError as exc:
            if exc.code == "sandbox_not_found":
                self._forget(sandbox_id)
            raise
        if pgid is None:
            targets = self.active_pgids(sandbox_id)
            if not targets:
                raise HarnessError(
                    "exec_failed",
                    "no active pgid is known; pass pgid explicitly",
                )
        else:
            if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid < 1:
                raise HarnessError("invalid_argument", "pgid must be a positive integer")
            targets = [pgid]
        failure: Exception | None = None
        killed: set[int] = set()
        for target in targets:
            try:
                exec_obj = await asyncio.to_thread(
                    container.client.api.exec_create,
                    container.id,
                    ["kill", "-KILL", "--", f"-{target}"],
                )
                await asyncio.to_thread(container.client.api.exec_start, exec_obj["Id"])
                inspected = await asyncio.to_thread(
                    container.client.api.exec_inspect, exec_obj["Id"]
                )
                if inspected.get("ExitCode", 1) == 0:
                    killed.add(target)
            except Exception as exc:
                failure = exc
        if killed:
            self._prune_exec_pgids(sandbox_id, killed)
        if failure is not None:
            raise HarnessError(
                "exec_failed",
                "process group kill failed",
                retryable=True,
                detail={"cause": str(failure)},
            ) from failure

    # ------------------------------------------------------------------ reclaim
    async def restore(self) -> list[SandboxInfo]:
        """Rebuild in-memory registries from container labels (restart-safe)."""
        try:
            containers = await asyncio.to_thread(
                self._docker_retry, lambda: self._client.containers.list(all=True)
            )
        except Exception as exc:
            raise self._map_docker_error(
                exc, code="docker_unavailable", message="cannot list containers"
            ) from exc
        now = self._now()
        restored: list[SandboxInfo] = []
        for container in containers:
            if getattr(container, "status", "") == "removed":
                continue
            labels = dict(getattr(container, "labels", {}) or {})
            if labels.get(_LABEL_MANAGED) != "true":
                continue
            sandbox_id = labels.get(_LABEL_SANDBOX)
            workspace_id = labels.get(_LABEL_WORKSPACE)
            if not sandbox_id or not workspace_id:
                continue
            with self._lock:
                if sandbox_id in self._infos:
                    continue
            status_map = {"running": "running", "created": "created"}
            created_at = _parse_iso(labels.get(_LABEL_CREATED), now)
            last_used = _parse_iso(labels.get(_LABEL_LAST_USED), now)
            if self._state is not None:
                stored_last_used = self._state.get(("last_used", sandbox_id))
                if isinstance(stored_last_used, str):
                    persisted = _parse_iso(stored_last_used, last_used)
                    if persisted > last_used:
                        last_used = persisted
            workdir = labels.get(_LABEL_WORKDIR) or str(
                Path(os.path.realpath(self._root)) / workspace_id
            )
            try:
                spec = SandboxSpec(
                    workspace_id=workspace_id,
                    image=labels.get(_LABEL_IMAGE) or "omniharness/workspace:local",
                    workdir=workdir,
                    workspaces_root=str(self._root),
                    volume_name=labels.get(_LABEL_VOLUME) or _DEFAULT_VOLUME,
                    ttl_sec=int(labels.get(_LABEL_TTL) or 3600),
                )
            except Exception:
                logger.warning(
                    "cannot restore sandbox %s: invalid labels", sandbox_id
                )
                continue
            info = SandboxInfo(
                sandbox_id=sandbox_id,
                container_id=container.id,
                workspace_id=workspace_id,
                volume_name=spec.volume_name,
                workdir=spec.workdir,
                status=status_map.get(getattr(container, "status", ""), "stopped"),
                created_at=created_at,
                last_used_at=last_used,
            )
            with self._lock:
                self._map[sandbox_id] = container.id
                self._infos[sandbox_id] = info
                self._specs[sandbox_id] = spec
            restored.append(info)
        return restored

    async def reclaim_expired(self, ttl_sec: int, *, remove_volumes: bool = False) -> ReclaimReport:
        await self.restore()
        now = self._now()
        with self._lock:
            snapshot = list(self._infos.items())
        removed: list[str] = []
        errors: list[dict] = []
        for sandbox_id, info in snapshot:
            spec = self._specs.get(sandbox_id)
            effective_ttl = min(ttl_sec, spec.ttl_sec) if spec is not None else ttl_sec
            age_sec = (now - info.last_used_at).total_seconds()
            if age_sec <= effective_ttl:
                continue
            with self._lock:
                other_active = any(
                    other.workspace_id == info.workspace_id
                    and other.sandbox_id != sandbox_id
                    and other.status in {"created", "running"}
                    for other in self._infos.values()
                )
            try:
                await self.stop(
                    sandbox_id, remove_volume=remove_volumes and not other_active
                )
                removed.append(sandbox_id)
            except Exception as exc:
                errors.append({"sandbox_id": sandbox_id, "error": str(exc)})
        return ReclaimReport(scanned=len(snapshot), removed=removed, errors=errors)
