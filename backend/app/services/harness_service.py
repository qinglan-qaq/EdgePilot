"""Harness 业务编排：开关门禁、控制面调用、租户内投影与审计。

* ``HARNESS_ENABLED=false`` 时所有公开方法统一 ``NotFound("harness_disabled")``；
* 读/写都先取当前租户的 ``harness_runs`` 行，跨租户与未知 run 都是 404；
* 控制面错误按 HTTP 状态映射成既有 ``AppError`` 子类，保留控制面 code/detail。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import (
    AppError,
    BadGateway,
    Conflict,
    NotFound,
    ServiceUnavailable,
    Unprocessable,
)
from app.core.tenancy import get_tenant_id
from app.harness.client import HarnessClientError
from app.models.harness import HarnessRun
from app.repositories.harness_repo import HarnessRepo
from app.schemas.harness import RunStatusResponse
from app.services.audit_service import AuditService

RUN_STATES = frozenset(
    {
        "INIT",
        "PLANNING",
        "EXECUTING_TOOL",
        "OBSERVING",
        "INTERRUPTED",
        "WAITING_APPROVAL",
        "COMPLETED",
        "FAILED",
    }
)


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _to_app_error(exc: HarnessClientError) -> AppError:
    status = exc.status if exc.status is not None else (
        exc.code if isinstance(exc.code, int) else None
    )
    detail = {
        "control_code": exc.code,
        "control_status": status,
        "control_detail": exc.detail,
    }
    message = exc.message or str(exc.code)
    if status == 404:
        return NotFound(message, detail=detail)
    if status == 409:
        return Conflict(message, detail=detail)
    if status == 422:
        return Unprocessable(message, detail=detail)
    if status == 503:
        return ServiceUnavailable(message, detail=detail)
    if status == 502:
        return BadGateway(message, detail=detail)
    if status is not None and 400 <= status < 500:
        # 控制面的 401/403 属于本服务配置错误，不把鉴权细节透给前端。
        return BadGateway(message, detail=detail)
    return BadGateway(message, detail=detail)


def _workflow_run_id(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    return None


class HarnessService:
    def __init__(
        self, session: AsyncSession, client: Any
    ) -> None:
        self.session = session
        self.client = client
        self.repo = HarnessRepo(session)

    # ------------------------------------------------------------------ gate
    def _enabled(self) -> None:
        if not get_settings().harness_enabled:
            raise NotFound("harness_disabled")

    async def _call(self, awaitable: Any) -> Any:
        try:
            return await awaitable
        except HarnessClientError as exc:
            raise _to_app_error(exc) from exc

    async def _row(self, run_id: str) -> HarnessRun:
        row = await self.repo.get_by_harness_run_id(run_id)
        if row is None:
            raise NotFound("运行不存在")
        return row

    # --------------------------------------------------------------- status
    @staticmethod
    def _status_response(
        row: HarnessRun, data: dict[str, Any] | None = None
    ) -> RunStatusResponse:
        payload = data or {}
        status = payload.get("status")
        if not isinstance(status, str) or status not in RUN_STATES:
            status = row.status
        return RunStatusResponse(
            run_id=str(payload.get("run_id") or row.harness_run_id),
            trace_id=str(payload.get("trace_id") or row.trace_id or ""),
            status=status,
            current_step_id=(
                payload.get("current_step_id")
                if payload.get("current_step_id") is not None
                else row.current_step_id
            ),
            budget=payload.get("budget") or row.budget_json or {},
            workspace_commit=payload.get("workspace_commit"),
            updated_at=(
                _parse_datetime(payload.get("updated_at"))
                or row.updated_at
                or datetime.now(timezone.utc)
            ),
        )

    async def _apply_status(
        self, row: HarnessRun, data: dict[str, Any]
    ) -> None:
        status = data.get("status")
        if isinstance(status, str) and status in RUN_STATES:
            row.status = status
        if data.get("trace_id"):
            row.trace_id = str(data["trace_id"])
        if data.get("current_step_id") is not None:
            row.current_step_id = str(data["current_step_id"])
        if data.get("budget") is not None:
            row.budget_json = data["budget"]
        await self.session.commit()
        await self.session.refresh(row)

    async def _audit(
        self,
        action: str,
        row: HarnessRun | None,
        *,
        detail: dict[str, Any],
        user: Any = None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        await AuditService.write(
            self.session,
            action=action,
            resource_type="harness_run",
            resource_id=row.id if row is not None else None,
            detail=detail,
            user=user,
            ip=ip,
            user_agent=user_agent,
        )

    # ----------------------------------------------------------------- create
    async def create(
        self,
        payload: Any,
        *,
        user: Any = None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> tuple[HarnessRun, dict[str, Any]]:
        self._enabled()
        data = await self._call(self.client.create_run(payload))
        if not isinstance(data, dict):
            data = {}
        run_id = str(data.get("run_id") or "")
        if not run_id:
            raise BadGateway(
                "harness-control 未返回 run_id",
                detail={"code": "invalid_response"},
            )
        row = HarnessRun(
            tenant_id=get_tenant_id(),
            workflow_run_id=_workflow_run_id(
                getattr(payload, "workflow_run_id", None)
            ),
            harness_run_id=run_id,
            workspace_id=str(getattr(payload, "workspace_id", "")),
            trace_id=str(data.get("trace_id") or ""),
            status=str(data.get("status") or "INIT"),
            current_step_id=data.get("current_step_id"),
            budget_json=data.get("budget"),
            created_by=getattr(user, "id", None),
        )
        self.session.add(row)
        await self.session.commit()
        await self.session.refresh(row)
        await self._audit(
            "harness.run.create",
            row,
            detail={
                "run_id": run_id,
                "workspace_id": row.workspace_id,
                "workflow_run_id": row.workflow_run_id,
                "status": row.status,
            },
            user=user,
            ip=ip,
            user_agent=user_agent,
        )
        return row, data

    # ------------------------------------------------------------------- read
    async def list(self) -> list[RunStatusResponse]:
        self._enabled()
        rows = await self.repo.list()
        statuses: list[RunStatusResponse] = []
        for row in rows:
            data = await self._call(self.client.get_run(row.harness_run_id))
            if not isinstance(data, dict):
                data = {}
            await self._apply_status(row, data)
            statuses.append(self._status_response(row, data))
        return statuses

    async def get(self, run_id: str) -> RunStatusResponse:
        self._enabled()
        row = await self._row(run_id)
        data = await self._call(self.client.get_run(run_id))
        if not isinstance(data, dict):
            data = {}
        await self._apply_status(row, data)
        return self._status_response(row, data)

    # --------------------------------------------------------------- actions
    async def _action(
        self,
        run_id: str,
        action: str,
        call: Callable[[], Awaitable[Any]],
        *,
        user: Any = None,
        ip: str | None = None,
        user_agent: str | None = None,
        payload_detail: dict[str, Any] | None = None,
    ) -> tuple[HarnessRun, dict[str, Any]]:
        row = await self._row(run_id)
        data = await self._call(call())
        if not isinstance(data, dict):
            data = {}
        from_status = row.status
        await self._apply_status(row, data)
        detail = {
            "run_id": run_id,
            "from_status": from_status,
            "status": row.status,
        }
        if payload_detail:
            detail.update(payload_detail)
        await self._audit(
            action,
            row,
            detail=detail,
            user=user,
            ip=ip,
            user_agent=user_agent,
        )
        return row, data

    async def pause(
        self,
        run_id: str,
        *,
        user: Any = None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> RunStatusResponse:
        self._enabled()
        row, data = await self._action(
            run_id,
            "harness.pause",
            lambda: self.client.pause(run_id),
            user=user,
            ip=ip,
            user_agent=user_agent,
        )
        return self._status_response(row, data)

    async def resume(
        self,
        run_id: str,
        human_input: str | None = None,
        *,
        user: Any = None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> RunStatusResponse:
        self._enabled()
        row, data = await self._action(
            run_id,
            "harness.resume",
            lambda: self.client.resume(run_id, human_input),
            user=user,
            ip=ip,
            user_agent=user_agent,
            payload_detail={"has_human_input": human_input is not None},
        )
        return self._status_response(row, data)

    async def cancel(
        self,
        run_id: str,
        *,
        user: Any = None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> RunStatusResponse:
        self._enabled()
        row, data = await self._action(
            run_id,
            "harness.cancel",
            lambda: self.client.cancel(run_id),
            user=user,
            ip=ip,
            user_agent=user_agent,
        )
        return self._status_response(row, data)

    async def interrupt(
        self,
        run_id: str,
        payload: Any,
        *,
        user: Any = None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> dict[str, Any]:
        self._enabled()
        row = await self._row(run_id)
        data = await self._call(self.client.interrupt(run_id, payload))
        if not isinstance(data, dict):
            data = {}
        from_status = row.status
        await self._apply_status(row, data)
        await self._audit(
            "harness.interrupt",
            row,
            detail={
                "run_id": run_id,
                "from_status": from_status,
                "status": row.status,
                "mode": getattr(payload, "mode", None),
            },
            user=user,
            ip=ip,
            user_agent=user_agent,
        )
        return data

    # --------------------------------------------------------- trace / replay
    async def trace(self, run_id: str) -> Any:
        self._enabled()
        await self._row(run_id)
        return await self._call(self.client.get_trace(run_id))

    async def diff(
        self, run_id: str, from_hash: str, to_hash: str
    ) -> Any:
        self._enabled()
        await self._row(run_id)
        return await self._call(
            self.client.get_diff(run_id, from_hash, to_hash)
        )

    async def replay(
        self,
        run_id: str,
        payload: Any,
        *,
        user: Any = None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> Any:
        self._enabled()
        row = await self._row(run_id)
        data = await self._call(self.client.replay(run_id, payload))
        await self._audit(
            "harness.replay",
            row,
            detail={
                "run_id": run_id,
                "mode": getattr(payload, "mode", None),
                "llm_mode": getattr(payload, "llm_mode", None),
            },
            user=user,
            ip=ip,
            user_agent=user_agent,
        )
        return data

    # ------------------------------------------------- workspace operations
    async def checkpoints(self, workspace_id: str) -> Any:
        self._enabled()
        return await self._call(self.client.get_checkpoints(workspace_id))

    async def rollback(
        self,
        workspace_id: str,
        step_id: str,
        *,
        user: Any = None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> Any:
        self._enabled()
        data = await self._call(self.client.rollback(workspace_id, step_id))
        await self._audit(
            "harness.rollback",
            None,
            detail={"workspace_id": workspace_id, "step_id": step_id},
            user=user,
            ip=ip,
            user_agent=user_agent,
        )
        return data
