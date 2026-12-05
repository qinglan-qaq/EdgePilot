"""Async HTTP client for the workspace-engine ``/internal/v1`` contract.

The sync gateway never writes workspaces itself; every read, batch write, and
checkpoint goes through this client.  Engine error envelopes are translated
into :class:`HarnessError` so the gateway can keep one error model.
"""

from __future__ import annotations

from typing import Any

import httpx

from .models import FileBatchResult, HarnessError

DEFAULT_TIMEOUT = httpx.Timeout(connect=5.0, read=60.0, write=60.0, pool=5.0)


class EngineClient:
    """HTTP client for one workspace-engine deployment."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: httpx.Timeout | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not base_url or not base_url.strip():
            raise ValueError("engine base_url is required")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._own_client = client is None
        self._headers = {"Authorization": f"Bearer {token}"}
        self._client = client or httpx.AsyncClient(
            base_url=self.base_url,
            headers=self._headers,
            timeout=timeout or DEFAULT_TIMEOUT,
        )

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    async def __aenter__(self) -> "EngineClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    # -- public contract ---------------------------------------------------

    async def apply_file_batch(
        self, workspace_id: str, batch_id: str, ops: list[dict]
    ) -> FileBatchResult:
        payload = {"batch_id": batch_id, "ops": ops}
        body = await self._request(
            "POST",
            f"/internal/v1/workspaces/{workspace_id}/files/batch",
            json=payload,
        )
        try:
            return FileBatchResult.model_validate(body)
        except Exception as exc:
            raise HarnessError(
                "engine_sync_failed",
                "workspace engine returned an invalid batch result",
                retryable=True,
                detail={"cause": str(exc)},
            ) from exc

    async def list_files(self, workspace_id: str) -> list[dict[str, Any]]:
        body = await self._request(
            "GET", f"/internal/v1/workspaces/{workspace_id}/files"
        )
        files = body.get("files")
        if not isinstance(files, list):
            raise HarnessError(
                "engine_sync_failed",
                "workspace engine returned an invalid file listing",
                retryable=True,
            )
        for item in files:
            if not isinstance(item, dict):
                raise HarnessError(
                    "engine_sync_failed",
                    "workspace engine returned an invalid file listing",
                    retryable=True,
                )
        return files

    async def read_file(self, workspace_id: str, rel_path: str) -> bytes:
        try:
            response = await self._client.get(
                f"/internal/v1/workspaces/{workspace_id}/files",
                params={"path": rel_path},
                headers=self._headers,
            )
        except httpx.HTTPError as exc:
            raise HarnessError(
                "engine_unavailable",
                "workspace engine is unreachable",
                retryable=True,
                detail={"cause": str(exc)},
            ) from exc
        if response.status_code == 404:
            body = _json_or_empty(response)
            if body.get("code") in {"file_not_found", "not_found"}:
                raise HarnessError(
                    "file_not_found",
                    str(body.get("message") or f"file {rel_path!r} not found"),
                    detail=body.get("detail")
                    if isinstance(body.get("detail"), dict)
                    else {"path": rel_path},
                )
        if response.status_code >= 400:
            _raise_envelope(response)
        return response.content

    async def create_checkpoint(
        self, workspace_id: str, step_id: str, metadata: dict | None = None
    ) -> str:
        body = await self._request(
            "POST",
            f"/internal/v1/workspaces/{workspace_id}/checkpoints",
            json={"step_id": step_id, "metadata": metadata or {}},
        )
        commit = body.get("commit_hash")
        return str(commit) if commit is not None else ""

    # -- internals ---------------------------------------------------------

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict:
        kwargs.setdefault("headers", self._headers)
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise HarnessError(
                "engine_unavailable",
                "workspace engine is unreachable",
                retryable=True,
                detail={"cause": str(exc)},
            ) from exc
        if response.status_code >= 400:
            _raise_envelope(response)
        if not response.content:
            return {}
        try:
            body = response.json()
        except ValueError as exc:
            raise HarnessError(
                "engine_sync_failed",
                "workspace engine returned a non-JSON response",
                retryable=True,
                detail={"status": response.status_code},
            ) from exc
        if not isinstance(body, dict):
            raise HarnessError(
                "engine_sync_failed",
                "workspace engine returned an invalid response",
                retryable=True,
                detail={"status": response.status_code},
            )
        return body


def _json_or_empty(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _raise_envelope(response: httpx.Response) -> None:
    body = _json_or_empty(response)
    code = body.get("code")
    if not isinstance(code, str) or not code:
        code = "engine_unavailable" if response.status_code >= 500 else "engine_sync_failed"
    message = str(body.get("message") or f"workspace engine returned HTTP {response.status_code}")
    retryable = bool(body.get("retryable")) or response.status_code >= 500
    detail = body.get("detail")
    raise HarnessError(
        code,
        message,
        retryable=retryable,
        detail=detail if isinstance(detail, dict) else {"body": body},
    )
