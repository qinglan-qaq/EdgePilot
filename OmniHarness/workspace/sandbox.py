from __future__ import annotations

import asyncio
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
