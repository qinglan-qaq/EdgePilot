"""Trace / Span 查询端点。租户过滤来自请求级 TenantContext。"""

from datetime import datetime

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.exceptions import Forbidden
from app.core.pagination import PageParams
from app.db import get_db, get_session_factory
from app.observability.capture import can_view_full_capture
from app.observability.live import get_pubsub
from app.observability.services import trace_service
from app.observability.sse import stream_trace_events
from app.schemas.common import ok
from app.services.audit_service import AuditService

router = APIRouter(prefix="/observability", tags=["observability"])


async def _authorize_trace_content(
    session: AsyncSession,
    user,
    trace_id: str,
    endpoint: str,
    request: Request,
) -> dict:
    """读取 trace 并执行 FULL 采集门禁；授权查看 FULL 时写审计（不含正文）。"""
    detail = await trace_service.get_trace(session, trace_id)
    if detail.get("capture_mode") != "FULL":
        return detail
    if not can_view_full_capture(user):
        raise Forbidden("FULL 采集 trace 仅限授权管理员或操作员查看")
    ip = request.client.host if request.client else None
    await AuditService.write(
        session,
        action="observability.trace.full_view",
        resource_type="trace",
        detail={
            "trace_id": trace_id,
            "capture_mode": "FULL",
            "endpoint": endpoint,
        },
        user=user,
        ip=ip,
        user_agent=request.headers.get("user-agent"),
    )
    return detail


async def _authorize_span_content(
    session: AsyncSession,
    user,
    span_id: str,
    endpoint: str,
    request: Request,
) -> None:
    trace_id = await trace_service.get_span_trace_id(session, span_id)
    await _authorize_trace_content(session, user, trace_id, endpoint, request)


@router.get("/traces")
async def list_traces(
    params: PageParams = Depends(),
    status: str | None = None,
    trace_id: str | None = Query(default=None, description="trace_id 前缀"),
    start_from: datetime | None = None,
    start_to: datetime | None = None,
    min_duration_ms: float | None = None,
    source: str | None = Query(default=None, description="来源精确匹配"),
    user_id: str | None = Query(default=None, description="用户 ID 精确匹配"),
    agent_id: int | None = Query(
        default=None, description="存在该 agent span（span_type='agent'）的 trace"
    ),
    model: str | None = Query(
        default=None, description="llm_calls.model_name 或 provider 精确匹配"
    ),
    tool: str | None = Query(
        default=None, description="tool_calls.tool_id 或 tool_name 精确匹配"
    ),
    failed: bool | None = Query(
        default=None,
        description="仅终态失败 trace（failed / timeout / cancelled）；false 不过滤",
    ),
    slow: bool | None = Query(
        default=None, description="仅慢 trace（duration_ms >= 3000）；false 不过滤"
    ),
    _user=Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    """分页查询 Trace 列表。

    全部过滤条件按 AND 组合并强制限定当前租户。``failed=true`` 表示终态失败
    （``failed`` / ``timeout`` / ``cancelled``）；``slow=true`` 表示
    ``duration_ms >= 3000ms``。``agent_id`` / ``model`` / ``tool`` 通过关联
    记录匹配 trace，不产生重复行。
    """
    page = await trace_service.list_traces(
        session,
        params,
        status=status,
        trace_id_prefix=trace_id,
        start_from=start_from,
        start_to=start_to,
        min_duration_ms=min_duration_ms,
        source=source,
        user_id=user_id,
        agent_id=agent_id,
        model=model,
        tool=tool,
        failed=failed,
        slow=slow,
    )
    return ok(page.model_dump())


@router.get("/traces/{trace_id}")
async def get_trace(
    trace_id: str,
    request: Request,
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    detail = await _authorize_trace_content(
        session, user, trace_id, "trace_detail", request
    )
    return ok(detail)


@router.get("/traces/{trace_id}/tree")
async def get_trace_tree(
    trace_id: str,
    request: Request,
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    await _authorize_trace_content(session, user, trace_id, "trace_tree", request)
    return ok(await trace_service.get_tree(session, trace_id))


@router.get("/traces/{trace_id}/spans")
async def list_trace_spans(
    trace_id: str,
    request: Request,
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    """扁平 Span 列表（时间线用），按 start_time、id 升序。"""
    await _authorize_trace_content(session, user, trace_id, "trace_spans", request)
    return ok(await trace_service.list_trace_spans(session, trace_id))


@router.get("/traces/{trace_id}/events")
async def list_trace_events(
    trace_id: str,
    request: Request,
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    """trace 事件列表，按 sequence_number 升序；不分页。"""
    await _authorize_trace_content(session, user, trace_id, "trace_events", request)
    return ok(await trace_service.list_trace_events(session, trace_id))


@router.get("/traces/{trace_id}/stream")
async def stream_trace(
    trace_id: str,
    request: Request,
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
    pubsub=Depends(get_pubsub),
    session_factory=Depends(get_session_factory),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    """SSE：先订阅 Redis，再补发 PG 历史事件（按序号去重），最后转发实时消息。"""
    await _authorize_trace_content(session, user, trace_id, "trace_stream", request)
    return StreamingResponse(
        stream_trace_events(session_factory, pubsub, trace_id, last_event_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/spans/{span_id}")
async def get_span(
    span_id: str,
    request: Request,
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    await _authorize_span_content(session, user, span_id, "span_detail", request)
    return ok(await trace_service.get_span(session, span_id))


@router.get("/spans/{span_id}/children")
async def get_span_children(
    span_id: str,
    request: Request,
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    await _authorize_span_content(session, user, span_id, "span_children", request)
    return ok(await trace_service.get_span_children(session, span_id))
