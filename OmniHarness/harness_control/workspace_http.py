"""HTTP adapters for workspace-engine (spec §10.2, Task 3).

The control plane never touches Docker or the workspace filesystem directly; it
calls the engine's authenticated ``/internal/v1`` routes.  These adapters keep
the transport injectable so unit tests use ``httpx.MockTransport`` and never
open a socket.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from runtime.models import HarnessError
from workspace.models import ExecResult, SandboxSpec

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT_S = 30.0


def _engine_error(response: httpx.Response) -> HarnessError:
    code = f"http_{response.status_code}"
    message = f"workspace engine returned {response.status_code}"
    detail: dict[str, Any] = {}
    retryable = response.status_code >= 500
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        code = str(body.get("code") or code)
        message = str(body.get("message") or message)
        if isinstance(body.get("detail"), dict):
            detail = body["detail"]
        retryable = bool(body.get("retryable")) or retryable
    return HarnessError(
        code, message, retryable=retryable, detail=detail
    )


async def _request_json(
    base_url: str,
    token: str,
    transport: httpx.AsyncBaseTransport | None,
    method: str,
    path: str,
    **kwargs: Any,
) -> Any:
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            transport=transport,
            headers=headers,
            timeout=_DEFAULT_TIMEOUT_S,
        ) as client:
            response = await client.request(method, path, **kwargs)
    except httpx.HTTPError as exc:
        raise HarnessError(
            "engine_unreachable",
            f"workspace engine request failed: {exc}",
            retryable=True,
        ) from exc

    if response.status_code >= 400:
        raise _engine_error(response)
    if response.status_code == 204 or not response.content:
        return {}
    try:
        return response.json()
    except ValueError as exc:
        raise HarnessError(
            "engine_invalid_response",
            "workspace engine returned a non-JSON body",
            retryable=True,
        ) from exc


class EngineWorkspace:
    """Workspace port backed by workspace-engine HTTP routes."""

    def __init__(
        self,
        base_url: str,
        token: str,
        workspace_id: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url
        self.token = token
        self.workspace_id = workspace_id
        self.transport = transport

    def _path(self, suffix: str) -> str:
        return (
            f"/internal/v1/workspaces/{self.workspace_id}/{suffix}"
        )

    async def _json(self, method: str, suffix: str, **kwargs: Any) -> Any:
        return await _request_json(
            self.base_url,
            self.token,
            self.transport,
            method,
            self._path(suffix),
            **kwargs,
        )

    async def current_head(self) -> str:
        body = await self._json("GET", "head")
        commit = body.get("commit_hash") if isinstance(body, dict) else None
        if not isinstance(commit, str) or not commit:
            raise HarnessError(
                "engine_invalid_response",
                "workspace engine returned no commit_hash",
                retryable=True,
            )
        return commit

    def init(self) -> None:
        """TrajectoryReplayer snapshotter protocol: HTTP port needs no init."""
        return None

    async def create_checkpoint(
        self, step_id: str, metadata: dict | None = None
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            "checkpoints",
            json={"step_id": step_id, "metadata": metadata or {}},
        )

    async def create_branch(
        self, name: str, commit: str
    ) -> dict[str, Any]:
        """REWIND_AND_BRANCH workspace protocol: branch at a checkpoint."""
        return await self._json(
            "POST",
            "branches",
            json={"name": name, "commit_hash": commit},
        )

    async def rollback_to_step(self, step_id: str) -> dict[str, Any]:
        return await self._json(
            "POST", "rollback", json={"step_id": step_id}
        )

    async def rollback_to(self, commit_hash: str) -> dict[str, Any]:
        """TrajectoryReplayer snapshotter protocol: restore an exact commit."""
        return await self._json(
            "POST",
            "rollback_commit",
            json={"commit_hash": commit_hash},
        )

    async def get_diff(
        self, from_hash: str, to_hash: str
    ) -> dict[str, Any]:
        return await self._json(
            "GET",
            "diff",
            params={"from_hash": from_hash, "to_hash": to_hash},
        )

    async def list_checkpoints(self) -> list[dict[str, Any]]:
        body = await self._json("GET", "checkpoints")
        checkpoints = (
            body.get("checkpoints") if isinstance(body, dict) else None
        )
        if not isinstance(checkpoints, list):
            raise HarnessError(
                "engine_invalid_response",
                "workspace engine returned no checkpoints list",
                retryable=True,
            )
        return checkpoints


class EngineSandbox:
    """Sandbox port backed by workspace-engine; creates lazily on first exec."""

    def __init__(
        self,
        base_url: str,
        token: str,
        workspace_id: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url
        self.token = token
        self.workspace_id = workspace_id
        self.transport = transport
        self._sandbox_id: str | None = None
        self._ensure_lock = asyncio.Lock()

    async def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        return await _request_json(
            self.base_url,
            self.token,
            self.transport,
            method,
            path,
            **kwargs,
        )

    async def ensure(self, workspace_id: str | None = None) -> str:
        if self._sandbox_id is not None:
            return self._sandbox_id
        async with self._ensure_lock:
            if self._sandbox_id is not None:
                return self._sandbox_id
            spec = SandboxSpec(
                workspace_id=workspace_id or self.workspace_id
            )
            body = await self._json(
                "POST",
                "/internal/v1/sandboxes",
                json=spec.model_dump(mode="json"),
            )
            sandbox_id = (
                body.get("sandbox_id") if isinstance(body, dict) else None
            )
            if not isinstance(sandbox_id, str) or not sandbox_id:
                raise HarnessError(
                    "sandbox_create_failed",
                    "workspace engine returned no sandbox_id",
                    retryable=True,
                )
            self._sandbox_id = sandbox_id
            return sandbox_id

    async def exec_command(
        self,
        cmd: str | list[str],
        timeout_sec: float,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecResult:
        sandbox_id = await self.ensure()
        payload: dict[str, Any] = {
            "cmd": cmd,
            "timeout_sec": timeout_sec,
        }
        if cwd is not None:
            payload["cwd"] = cwd
        if env is not None:
            payload["env"] = env
        body = await self._json(
            "POST",
            f"/internal/v1/sandboxes/{sandbox_id}/exec",
            json=payload,
        )
        return ExecResult.model_validate(body)

    async def kill_process_group(
        self, sandbox_id: str | None = None, pgid: int | None = None
    ) -> dict[str, Any]:
        """Kill pgids on the lazily created sandbox; never create one."""
        if self._sandbox_id is None:
            return {"killed": False, "pgid": None}
        return await self._json(
            "POST",
            f"/internal/v1/sandboxes/{self._sandbox_id}/kill_pgid",
            json={"pgid": pgid},
        )

    async def stop(self, sandbox_id: str) -> dict[str, Any]:
        body = await self._json(
            "DELETE", f"/internal/v1/sandboxes/{sandbox_id}"
        )
        if sandbox_id == self._sandbox_id:
            self._sandbox_id = None
        return body

    async def close(self) -> None:
        """Best-effort kill-all + stop of the lazily created sandbox."""
        sandbox_id = self._sandbox_id
        if sandbox_id is None:
            return
        try:
            await self.kill_process_group(None, None)
        except Exception:  # noqa: BLE001 - cleanup is best effort
            logger.warning(
                "sandbox pgid kill failed for %s", sandbox_id, exc_info=True
            )
        try:
            await self.stop(sandbox_id)
        except Exception:  # noqa: BLE001 - cleanup is best effort
            logger.warning(
                "sandbox stop failed for %s", sandbox_id, exc_info=True
            )
        finally:
            self._sandbox_id = None


class EngineWorkspaceOps:
    """Generic workspace operations for the control-plane service."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url
        self.token = token
        self.transport = transport

    def _workspace(self, workspace_id: str) -> EngineWorkspace:
        return EngineWorkspace(
            self.base_url,
            self.token,
            workspace_id,
            transport=self.transport,
        )

    async def head(self, workspace_id: str) -> str:
        return await self._workspace(workspace_id).current_head()

    async def diff(
        self, workspace_id: str, from_hash: str, to_hash: str
    ) -> dict[str, Any]:
        return await self._workspace(workspace_id).get_diff(
            from_hash, to_hash
        )

    async def checkpoints(
        self, workspace_id: str
    ) -> list[dict[str, Any]]:
        return await self._workspace(workspace_id).list_checkpoints()

    async def create_checkpoint(
        self, workspace_id: str, step_id: str
    ) -> dict[str, Any]:
        return await self._workspace(workspace_id).create_checkpoint(step_id)

    async def rollback(
        self, workspace_id: str, step_id: str
    ) -> dict[str, Any]:
        return await self._workspace(workspace_id).rollback_to_step(step_id)


__all__ = [
    "EngineSandbox",
    "EngineWorkspace",
    "EngineWorkspaceOps",
]
