"""知识库 HTTP 服务：解析上传、列表/删除与混合检索。

分层：api/v1/knowledge.py → services/knowledge_service.py →
repositories/knowledge_repo.py + rag/* → models/knowledge.py。
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFound
from app.rag.cache import invalidate_search_cache
from app.rag.parsing import parse_document, safe_filename
from app.rag.service import RagService
from app.repositories.knowledge_repo import KnowledgeRepository
from app.services.audit_service import AuditService


class KnowledgeService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        embedder=None,
        reranker=None,
        tracer=None,
    ) -> None:
        self.session = session
        self.repo = KnowledgeRepository(session)
        self.rag = RagService(
            session, embedder=embedder, reranker=reranker, tracer=tracer
        )

    async def upload(
        self,
        *,
        tenant_id: uuid.UUID,
        filename: str | None,
        data: bytes,
        title: str | None = None,
        user=None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> dict[str, Any]:
        safe_name = safe_filename(filename)
        parsed = parse_document(safe_name, data)
        result = await self.rag.ingest_text(
            tenant_id=tenant_id,
            filename=safe_name,
            text=parsed.text,
            title=title or parsed.title_hint,
            commit=True,
        )
        invalidate_search_cache(tenant_id)
        if result.created:
            # 审计旁路：不写文档正文，只留可定位的元信息。
            await AuditService.write(
                self.session,
                action="knowledge.upload",
                resource_type="knowledge_document",
                detail={
                    "doc_id": result.doc_id,
                    "filename": safe_name,
                    "chunk_count": result.chunk_count,
                    "embedding_available": result.embedding_available,
                },
                user=user,
                ip=ip,
                user_agent=user_agent,
            )
        return result.to_dict()

    async def list_documents(
        self, tenant_id: uuid.UUID, *, page: int = 1, size: int = 20
    ) -> tuple[list[dict[str, Any]], int]:
        summaries, total = await self.repo.list_documents(
            tenant_id, page=page, size=size
        )
        items = [
            {
                "doc_id": summary.doc_id,
                "title": summary.title,
                "source": summary.source,
                "chunk_count": summary.chunk_count,
                "created_at": summary.created_at,
            }
            for summary in summaries
        ]
        return items, total

    async def delete(
        self,
        *,
        tenant_id: uuid.UUID,
        doc_id: str,
        user=None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> dict[str, Any]:
        deleted = await self.repo.delete_document(tenant_id, doc_id)
        if deleted == 0:
            # 不存在与跨租户统一 404，避免泄露其它租户的 doc_id。
            raise NotFound("文档不存在")
        await self.session.commit()
        invalidate_search_cache(tenant_id)
        await AuditService.write(
            self.session,
            action="knowledge.delete",
            resource_type="knowledge_document",
            detail={"doc_id": doc_id, "deleted_chunks": deleted},
            user=user,
            ip=ip,
            user_agent=user_agent,
        )
        return {"doc_id": doc_id, "deleted_chunks": deleted}

    async def search(
        self,
        *,
        tenant_id: uuid.UUID,
        query: str,
        top_k: int = 8,
        bypass_cache: bool = False,
    ):
        return await self.rag.search(
            tenant_id=tenant_id,
            query=query,
            top_k=top_k,
            bypass_cache=bypass_cache,
        )

    async def ask(
        self,
        *,
        tenant_id: uuid.UUID,
        query: str,
        top_k: int = 5,
        model_config_id: int | None = None,
        llm=None,
    ) -> dict[str, Any]:
        outcome = await self.search(tenant_id=tenant_id, query=query, top_k=top_k)
        payload = outcome.to_dict()
        results = payload.get("results", [])
        if not results:
            return {
                **payload,
                "query": query,
                "answer": "",
                "citations": [],
                "provider": None,
                "model_name": None,
                "error_code": None,
            }

        context = "\n\n".join(
            f"[{i + 1}] {hit['title']}（{hit['source']} 第 {hit['chunk_no']} 块）\n{hit['snippet']}"
            for i, hit in enumerate(results)
        )
        if llm is None:
            from app.agents.llm import LLMClient
            from app.agents.model_runtime import resolve_llm_runtime
            from app.core.config import get_settings

            runtime = await resolve_llm_runtime(
                self.session,
                tenant_id=tenant_id,
                model_config_id=model_config_id,
            )
            llm = LLMClient(
                mode=get_settings().llm_mode,
                api_key=runtime.api_key,
                base_url=runtime.base_url,
                model_config=runtime.model_config,
            )
        response = await llm.chat(
            [
                {
                    "role": "system",
                    "content": "只依据检索片段回答；引用片段时标注 [编号]；找不到就说未找到，不要编造。",
                },
                {"role": "user", "content": f"问题：{query}\n\n检索片段：\n{context}"},
            ],
            temperature=0.0,
        )
        return {
            **payload,
            "query": query,
            "answer": response.content,
            "citations": results,
            "provider": response.provider,
            "model_name": response.model_name,
            "error_code": response.error_code,
        }
