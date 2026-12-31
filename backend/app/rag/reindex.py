"""为已有知识分块补建/重建 embedding。

背景：``RagService.ingest_text`` 按 ``doc_id`` 幂等，历史文档在未配置
embedding provider 时入库为 ``embedding IS NULL``，后续即使接入真实 provider
也不会被重复上传回填。本模块提供可测试的补建逻辑：

- 默认只处理 ``embedding IS NULL`` 的分块（``only_missing=True``）；
- 传入 ``only_missing=False`` 时重嵌入该租户全部分块；
- ``dry_run=True`` 只统计、不调用 provider、不修改会话、不提交；
- provider 不可用时直接拒绝，不做任何数据库写入。
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.knowledge import KnowledgeChunk
from app.rag.embedding import (
    EMBEDDING_DIMENSION,
    EmbeddingProvider,
    ensure_dimension,
    get_embedding_provider,
)

DEFAULT_BATCH_SIZE = 32


async def reindex_knowledge_chunks(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    embedder: EmbeddingProvider | None = None,
    dry_run: bool = False,
    only_missing: bool = True,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    """补建知识分块 embedding，返回统计字典。

    返回字段：``total``（租户总分块数）、``missing``（执行前 embedding 为 NULL
    的数量）、``updated``（本次已/将更新的数量）、``skipped``（未处理数量）、
    ``embedding_model``、``dry_run``。
    """
    provider = embedder or get_embedding_provider()
    if not bool(getattr(provider, "available", False)):
        raise RuntimeError(
            "embedding provider 不可用，拒绝执行知识库 reindex（未写入任何数据）"
        )
    if batch_size < 1:
        raise ValueError("batch_size 必须 >= 1")
    if batch_size > 64:
        raise ValueError("batch_size 必须 <= 64（rag-service /v1/embed 上限）")

    total = (
        await session.scalar(
            select(func.count())
            .select_from(KnowledgeChunk)
            .where(KnowledgeChunk.tenant_id == tenant_id)
        )
    ) or 0
    missing = (
        await session.scalar(
            select(func.count())
            .select_from(KnowledgeChunk)
            .where(
                KnowledgeChunk.tenant_id == tenant_id,
                KnowledgeChunk.embedding.is_(None),
            )
        )
    ) or 0

    stmt = select(KnowledgeChunk).where(KnowledgeChunk.tenant_id == tenant_id)
    if only_missing:
        stmt = stmt.where(KnowledgeChunk.embedding.is_(None))
    stmt = stmt.order_by(KnowledgeChunk.id)
    chunks = list((await session.scalars(stmt)).all())

    model_name = getattr(provider, "model_name", None)

    if dry_run:
        return {
            "total": total,
            "missing": missing,
            "updated": len(chunks),
            "skipped": total - len(chunks),
            "embedding_model": model_name,
            "dry_run": True,
        }

    updated = 0
    try:
        for start in range(0, len(chunks), batch_size):
            batch = chunks[start : start + batch_size]
            embedded = await provider.embed([chunk.content for chunk in batch])
            if len(embedded) != len(batch):
                raise ValueError(
                    f"embedding provider 返回 {len(embedded)} 条向量，期望 {len(batch)} 条"
                )
            ensure_dimension(embedded, dimension=EMBEDDING_DIMENSION)
            for chunk, vector in zip(batch, embedded):
                meta = dict(chunk.meta or {})
                meta["embedding_available"] = True
                meta["embedding_model"] = model_name
                meta["embedding_dimension"] = len(vector)
                chunk.embedding = vector
                chunk.meta = meta
                updated += 1
        if updated:
            await session.flush()
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    return {
        "total": total,
        "missing": missing,
        "updated": updated,
        "skipped": total - updated,
        "embedding_model": model_name,
        "dry_run": False,
    }
