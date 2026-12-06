"""``harness-control`` HTTP 客户端。

只做协议转换与错误映射：非 2xx 统一转成 ``HarnessClientError``，保留控制面
的 ``code`` / ``status`` / ``detail``；本模块不记录 token 与完整请求体。
"""

from __future__ import annotations

from typing import Any

import httpx


class HarnessClientError(RuntimeError):
    """控制面调用失败；``status`` 为 HTTP 状态，``code`` 为控制面错误码。"""

    def __init__(
        self,
        code: Any,
        message: str | None = None,
        status: int | None = None,
        detail: Any = None,
    ) -> None:
        self.code = code
        self.message = message or str(code)
        self.status = status if status is not None else (
            code if isinstance(code, int) else None
        )
        self.detail = detail
        super().__init__(self.message)


class HarnessControlClient:
    def __init__(
        self,
        base_url: str,
        token: str = "",
        timeout: float = 10.0,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
            headers=headers,
            transport=transport,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def aclose(self) -> None:
        await self.close()

    # ------------------------------------------------------------------ core
    async def _request(
        self, method: str, path: str, **kwargs: Any
    ) -> Any:
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise HarnessClientError(
                "control_unreachable",
                f"harness-control 不可达: {type(exc).__name__}",
                status=502,
                detail={"error": type(exc).__name__},
            ) from exc

        if not 200 <= response.status_code < 300:
            body: dict[str, Any] = {}
            try:
                parsed = response.json()
                if isinstance(parsed, dict):
                    body = parsed
            except ValueError:
                body = {}
            code = body.get("code") or f"http_{response.status_code}"
            message = body.get("message") or "harness-control 返回错误"
            detail = body.get("detail")
            if detail is None and body.get("trace_id") is not None:
                detail = {"trace_id": body.get("trace_id")}
            raise HarnessClientError(
                code,
                str(message),
                status=response.status_code,
                detail=detail,
            )

        if response.status_code == 204:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise HarnessClientError(
                "invalid_response",
                "harness-control 返回非 JSON 响应",
                status=502,
            ) from exc

    # ------------------------------------------------------------------ runs
    async def create_run(self, payload: Any) -> dict[str, Any]:
        body = payload.model_dump() if hasattr(payload, "model_dump") else payload
        return await self._request("POST", "/api/v1/runs", json=body)

    async def list_runs(self) -> Any:
        return await self._request("GET", "/api/v1/runs")

    async def get_run(self, run_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/api/v1/runs/{run_id}")

    async def pause(self, run_id: str) -> dict[str, Any]:
        return await self._request("POST", f"/api/v1/runs/{run_id}/pause")

    async def resume(
        self, run_id: str, human_input: str | None = None
    ) -> dict[str, Any]:
        body = None if human_input is None else {"human_input": human_input}
        return await self._request(
            "POST", f"/api/v1/runs/{run_id}/resume", json=body
        )

    async def cancel(self, run_id: str) -> dict[str, Any]:
        return await self._request("POST", f"/api/v1/runs/{run_id}/cancel")

    async def interrupt(self, run_id: str, payload: Any) -> dict[str, Any]:
        body = payload.model_dump() if hasattr(payload, "model_dump") else payload
        return await self._request(
            "POST", f"/api/v1/runs/{run_id}/interrupt", json=body
        )

    # --------------------------------------------------------------- trace
    async def get_trace(self, run_id: str) -> Any:
        return await self._request("GET", f"/api/v1/runs/{run_id}/trace")

    async def get_diff(
        self, run_id: str, from_hash: str, to_hash: str
    ) -> Any:
        return await self._request(
            "GET",
            f"/api/v1/runs/{run_id}/workspace/diff",
            params={"from_hash": from_hash, "to_hash": to_hash},
        )

    async def get_checkpoints(self, workspace_id: str) -> Any:
        return await self._request(
            "GET", f"/api/v1/workspaces/{workspace_id}/checkpoints"
        )

    async def create_checkpoint(
        self, workspace_id: str, step_id: str
    ) -> Any:
        return await self._request(
            "POST",
            f"/api/v1/workspaces/{workspace_id}/checkpoints",
            json={"step_id": step_id},
        )

    async def rollback(self, workspace_id: str, step_id: str) -> Any:
        return await self._request(
            "POST",
            f"/api/v1/workspaces/{workspace_id}/rollback",
            json={"step_id": step_id},
        )

    async def replay(self, run_id: str, payload: Any) -> Any:
        body = payload.model_dump() if hasattr(payload, "model_dump") else payload
        return await self._request(
            "POST", f"/api/v1/runs/{run_id}/replay", json=body
        )
