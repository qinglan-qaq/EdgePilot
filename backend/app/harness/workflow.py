"""``harness_task`` 工作流节点的执行器。

执行器把节点 DSL 转成控制面 ``CreateRunRequest``，通过 ``HarnessService``
创建带 ``workflow_run_id`` 关联的 Harness run，然后按固定间隔轮询控制面
直到终态。审计与租户隔离完全由 ``HarnessService`` 负责，这里不重复写审计。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.harness.client import HarnessControlClient
from app.schemas.harness import CreateRunRequest
from app.services.harness_service import HarnessService

logger = logging.getLogger(__name__)

_TERMINAL_STATUSES = frozenset({"COMPLETED", "FAILED"})
_WAITING_STATUS = "WAITING_APPROVAL"


async def execute_harness_task(
    *,
    task: dict[str, Any],
    workspace_id: str,
    tools: list[str],
    config: dict[str, Any] | None,
    workflow_run: Any,
    session: Any,
) -> dict[str, Any]:
    """创建并等待一次 Harness run，返回稳定的结果投影。

    Returns:
        ``{"run_id", "status", "output", "trace_id", "error"}``；超时或
        服务错误返回 ``status="FAILED"``，由引擎映射为节点失败。
    """
    settings = get_settings()
    client = HarnessControlClient(
        settings.harness_control_url,
        settings.harness_control_token,
        settings.harness_control_timeout_s,
    )
    try:
        service = HarnessService(session, client)
        payload = CreateRunRequest(
            task=task,
            workspace_id=workspace_id,
            tools=tools,
            config=config,
            workflow_run_id=(
                str(workflow_run.id) if workflow_run is not None else None
            ),
        )
        try:
            row, data = await service.create(payload)
        except AppError as exc:
            return {
                "run_id": "",
                "status": "FAILED",
                "output": None,
                "trace_id": "",
                "error": str(getattr(exc, "message", None) or exc),
            }

        run_id = str(
            getattr(row, "harness_run_id", None)
            or (data or {}).get("run_id")
            or ""
        )
        trace_id = str(
            getattr(row, "trace_id", None)
            or (data or {}).get("trace_id")
            or ""
        )
        status = str(
            getattr(row, "status", None)
            or (data or {}).get("status")
            or "INIT"
        )
        output = (data or {}).get("output")

        deadline = time.monotonic() + settings.harness_task_timeout_s
        while status not in _TERMINAL_STATUSES and status != _WAITING_STATUS:
            if time.monotonic() >= deadline:
                return {
                    "run_id": run_id,
                    "status": "FAILED",
                    "output": output,
                    "trace_id": trace_id,
                    "error": "harness_task_timeout",
                }
            await asyncio.sleep(settings.harness_task_poll_s)
            try:
                view = await service.get(run_id)
            except AppError as exc:
                return {
                    "run_id": run_id,
                    "status": "FAILED",
                    "output": output,
                    "trace_id": trace_id,
                    "error": str(getattr(exc, "message", None) or exc),
                }
            status = view.status
            trace_id = view.trace_id or trace_id

        return {
            "run_id": run_id,
            "status": status,
            "output": output,
            "trace_id": trace_id,
            "error": None,
        }
    finally:
        await client.close()


def get_harness_executor() -> Any:
    """返回工作流引擎默认使用的 Harness 任务执行器。"""
    return execute_harness_task


__all__ = ["execute_harness_task", "get_harness_executor"]
