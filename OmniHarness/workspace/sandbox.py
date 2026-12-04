from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .models import ExecResult, HarnessError, ReclaimReport, SandboxInfo, SandboxSpec

try:  # docker SDK is absent in some unit-test environments; fakes raise KeyError instead
    from docker.errors import APIError, NotFound
except ModuleNotFoundError:  # pragma: no cover - only hit when docker SDK is not installed
    NotFound = KeyError  # type: ignore[assignment,misc]
    APIError = RuntimeError  # type: ignore[assignment,misc]


logger = logging.getLogger(__name__)


class SandboxManager:
    def __init__(
        self,
        client: Any,
        *,
        workspaces_root: Path = Path("/data/workspaces"),
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._client = client
        self._root = workspaces_root
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._map: dict[str, str] = {}
        self._infos: dict[str, SandboxInfo] = {}
        self._specs: dict[str, SandboxSpec] = {}
        self.active_execs: dict[str, list[tuple[str, int | None]]] = {}

    def _container(self, sandbox_id: str):
        container_id = self._map.get(sandbox_id)
        if not container_id:
            raise HarnessError("sandbox_not_found", f"sandbox {sandbox_id} not found")
        try:
            return self._client.containers.get(container_id)
        except KeyError as exc:
            raise HarnessError("sandbox_not_found", f"sandbox {sandbox_id} not found") from exc

    def _info(self, sandbox_id: str) -> SandboxInfo:
        if sandbox_id not in self._infos:
            raise HarnessError("sandbox_not_found", f"sandbox {sandbox_id} not found")
        return self._infos[sandbox_id]

    def _validate_workdir(self, spec: SandboxSpec) -> Path:
        """Return the workspace root, rejecting paths outside the manager root."""
        root = self._root / spec.workspace_id
        allowed = (
            root.as_posix(),
            (self._root / ".harness_worktrees" / spec.workspace_id).as_posix(),
        )
        workdir = spec.workdir.replace("\\", "/").rstrip("/")
        if not any(workdir == path or workdir.startswith(path + "/") for path in allowed):
            raise HarnessError(
                "path_escape",
                f"workdir {spec.workdir} is outside manager root {self._root}",
            )
        return root

    async def create(self, spec: SandboxSpec) -> SandboxInfo:
        root = self._validate_workdir(spec)
        volume = spec.volume_name
        try:
            await asyncio.to_thread(self._client.volumes.get, volume)
        except (NotFound, KeyError):
            try:
                await asyncio.to_thread(self._client.volumes.create, volume)
            except (APIError, KeyError) as exc:
                raise HarnessError(
                    "sandbox_create_failed",
                    "volume create failed",
                    retryable=True,
                    detail={"cause": str(exc)},
                ) from exc
        except APIError as exc:
            raise HarnessError(
                "sandbox_create_failed",
                "volume lookup failed",
                retryable=True,
                detail={"cause": str(exc)},
            ) from exc

        root.mkdir(parents=True, exist_ok=True)
        now = self._now()
        sandbox_id = f"ws-{spec.workspace_id}-{uuid.uuid4().hex[:8]}"
        labels = {
            **spec.labels,
            "omniharness.managed": "true",
            "omniharness.workspace_id": spec.workspace_id,
            "omniharness.sandbox_id": sandbox_id,
            "omniharness.created_at": now.isoformat(),
            "omniharness.last_used_at": now.isoformat(),
            "omniharness.ttl_sec": str(spec.ttl_sec),
        }
        try:
            container = await asyncio.to_thread(
                self._client.containers.create,
                image=spec.image,
                command=["sleep", "infinity"],
                working_dir=spec.workdir,
                environment=spec.env,
                labels=labels,
                volumes={volume: {"bind": "/data/workspaces", "mode": "rw"}},
                network_disabled=spec.network_disabled,
                mem_limit=spec.limits.mem_limit,
                memswap_limit=spec.limits.memswap_limit,
                pids_limit=spec.limits.pids_limit,
                nano_cpus=spec.limits.nano_cpus,
            )
        except Exception as exc:
            raise HarnessError("sandbox_create_failed", "container create failed", retryable=True) from exc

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
        self._map[sandbox_id] = container.id
        self._infos[sandbox_id] = info
        self._specs[sandbox_id] = spec
        return info

    async def start(self, sandbox_id: str) -> SandboxInfo:
        container = self._container(sandbox_id)
        try:
            await asyncio.to_thread(container.start)
        except Exception as exc:
            raise HarnessError("sandbox_start_failed", "container start failed", retryable=True) from exc
        info = self._info(sandbox_id).model_copy(update={"status": "running"})
        self._infos[sandbox_id] = info
        return info

    async def get(self, sandbox_id: str) -> SandboxInfo:
        self._container(sandbox_id)
        return self._info(sandbox_id)

    async def list_active(self) -> list[SandboxInfo]:
        return [i for i in self._infos.values() if i.status in {"created", "running"}]

    async def stop(self, sandbox_id: str, *, remove_volume: bool = False) -> None:
        container = self._container(sandbox_id)
        try:
            await asyncio.to_thread(container.stop)
            await asyncio.to_thread(container.remove, force=True)
        except Exception as exc:
            raise HarnessError(
                "sandbox_stop_failed",
                "container stop failed",
                retryable=True,
                detail={"cause": str(exc)},
            ) from exc
        info = self._info(sandbox_id)
        self._map.pop(sandbox_id, None)
        self._infos.pop(sandbox_id, None)
        self._specs.pop(sandbox_id, None)
        if remove_volume:
            # The engine sees the named volume mounted at /data/workspaces, so the
            # host-side root maps to the same data. Delete only this workspace's
            # <workspace_id> subtree; never remove the shared named volume itself.
            root = self._root / info.workspace_id
            try:
                if root.exists():
                    for child in sorted(root.rglob("*"), reverse=True):
                        child.unlink() if child.is_file() else child.rmdir()
                    root.rmdir()
            except Exception as exc:
                raise HarnessError(
                    "sandbox_stop_failed",
                    "workspace cleanup failed",
                    retryable=True,
                    detail={"cause": str(exc), "workspace_id": info.workspace_id},
                ) from exc

    def _usage_bytes(self, workspace_id: str) -> int:
        roots = [self._root / workspace_id, self._root / ".harness_worktrees" / workspace_id]
        total = 0
        for root in roots:
            if not root.exists():
                continue
            for path in root.rglob("*"):
                if path.is_file():
                    total += path.stat().st_size
        return total

    def _validate_exec_cwd(self, info: SandboxInfo, cwd: str) -> str:
        allowed = (
            (self._root / info.workspace_id).as_posix(),
            (self._root / ".harness_worktrees" / info.workspace_id).as_posix(),
        )
        normalized = cwd.replace("\\", "/").rstrip("/") or "/"
        if not any(normalized == root or normalized.startswith(root + "/") for root in allowed):
            raise HarnessError("path_escape", f"cwd {cwd} is outside workspace roots")
        return normalized

    def _register_exec(self, sandbox_id: str, exec_id: str) -> None:
        self.active_execs.setdefault(sandbox_id, []).append((exec_id, None))

    def _set_exec_pgid(self, sandbox_id: str, exec_id: str, pgid: int) -> None:
        entries = self.active_execs.get(sandbox_id)
        if not entries:
            return
        for index, (tracked_id, _) in enumerate(entries):
            if tracked_id == exec_id:
                entries[index] = (exec_id, pgid)
                return

    def _deregister_exec(self, sandbox_id: str, exec_id: str) -> None:
        entries = self.active_execs.get(sandbox_id)
        if not entries:
            return
        remaining = [entry for entry in entries if entry[0] != exec_id]
        if remaining:
            self.active_execs[sandbox_id] = remaining
        else:
            self.active_execs.pop(sandbox_id, None)

    def _prune_exec_pgids(self, sandbox_id: str, pgids: set[int]) -> None:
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
        limits = self._specs[sandbox_id].limits
        if limits.disk_quota_mb is not None:
            if self._usage_bytes(info.workspace_id) > limits.disk_quota_mb * 1024 * 1024:
                raise HarnessError("quota_exceeded", "workspace disk quota exceeded")
        workdir = self._validate_exec_cwd(info, cwd or info.workdir)
        container = self._container(sandbox_id)
        exec_id = uuid.uuid4().hex
        argv = list(cmd) if isinstance(cmd, list) else ["sh", "-lc", cmd]
        wrapped = ["/usr/local/bin/harness-exec", *argv]
        environment = {"HARNESS_EXEC_ID": exec_id, **(env or {})}
        started = time.monotonic()
        try:
            exec_obj = await asyncio.to_thread(
                container.client.api.exec_create,
                container.id,
                wrapped,
                environment=environment,
                workdir=workdir,
            )
        except Exception as exc:
            raise HarnessError(
                "exec_failed",
                "exec create failed",
                retryable=True,
                detail={"cause": str(exc)},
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
                    container.client.api.exec_start,
                    exec_obj["Id"],
                    stream=True,
                    demux=True,
                )
            except Exception as exc:
                raise HarnessError(
                    "exec_failed",
                    "exec start failed",
                    retryable=True,
                    detail={"cause": str(exc)},
                ) from exc
            pgid_task = asyncio.create_task(
                self._track_pgid(sandbox_id, container, exec_id)
            )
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
        self._infos[sandbox_id] = info.model_copy(update={"last_used_at": self._now()})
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
        deadline = time.monotonic() + timeout_sec
        while True:
            try:
                result = await asyncio.to_thread(
                    container.exec_run,
                    ["sh", "-c", f"cat /tmp/harness/{exec_id}.pgid 2>/dev/null || true"],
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
        deadline = time.monotonic() + timeout_sec
        while True:
            script = (
                f"ps -eo pgid=,stat= | awk '$1 == {pgid} && $2 !~ /^Z/ {{print}}'"
            )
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
                ["kill", "-KILL", "--", f"-{pgid}"],
            )
            await asyncio.to_thread(container.client.api.exec_start, exec_obj["Id"])
        except Exception:
            # Killing a group that already exited is not an exec failure.
            pass

    async def kill_process_group(self, sandbox_id: str, pgid: int | None = None) -> None:
        container = self._container(sandbox_id)
        if pgid is None:
            targets = sorted(
                {
                    tracked_pgid
                    for _, tracked_pgid in self.active_execs.get(sandbox_id, [])
                    if tracked_pgid is not None
                }
            )
            if not targets:
                raise HarnessError(
                    "exec_failed",
                    "no active pgid is known; pass pgid explicitly",
                )
        else:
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

    async def reclaim_expired(self, ttl_sec: int, *, remove_volumes: bool = False) -> ReclaimReport:
        now = self._now()
        snapshot = list(self._infos.items())
        removed: list[str] = []
        errors: list[dict] = []
        for sandbox_id, info in snapshot:
            age_sec = (now - info.last_used_at).total_seconds()
            if age_sec <= ttl_sec:
                continue
            try:
                await self.stop(sandbox_id, remove_volume=remove_volumes)
                removed.append(sandbox_id)
            except Exception as exc:
                errors.append({"sandbox_id": sandbox_id, "error": str(exc)})
        return ReclaimReport(scanned=len(snapshot), removed=removed, errors=errors)
