import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agents.llm import LLMResponse
from app.services.knowledge_service import KnowledgeService
from tests.conftest import auth_headers


class FakeLLM:
    async def chat(self, messages, **kwargs):
        return LLMResponse(content="应依据消防通道手册处理 [1]。", model_name="deepseek-flash", provider="deepseek")


class ExplodingLLM:
    async def chat(self, messages, **kwargs):
        raise AssertionError("empty retrieval must not call llm")


def _hit_payload():
    return {
        "chunk_id": 1,
        "doc_id": "doc-1",
        "title": "消防通道巡检与占用处置手册",
        "source": "manual-fire-access.md",
        "chunk_no": 1,
        "snippet": "通道净宽低于设计值时记占用，先清理再记录。",
        "score": 0.91,
        "scores": {"vector": 0.88, "fts": 0.4, "trigram": 0.5, "rrf": 0.03, "rerank": 0.91},
    }


@pytest.mark.asyncio
async def test_knowledge_ask_returns_answer_citations_and_scores():
    hit = _hit_payload()
    search_result = SimpleNamespace(to_dict=lambda: {
        "query": "消防通道净宽不足怎么处理",
        "results": [hit],
        "retrieved_documents": [hit],
        "degraded": [],
        "strategy": "hybrid_rrf_rerank",
        "embedding_model": "BAAI/bge-large-zh-v1.5",
        "reranker_model": "BAAI/bge-reranker-large",
    })
    service = KnowledgeService(None)
    service.search = AsyncMock(return_value=search_result)
    result = await service.ask(
        tenant_id=uuid.uuid4(),
        query="消防通道净宽不足怎么处理",
        llm=FakeLLM(),
    )
    assert result["answer"] == "应依据消防通道手册处理 [1]。"
    assert result["citations"] == [hit]
    assert set(result["results"][0]["scores"]) == {"vector", "fts", "trigram", "rrf", "rerank"}
    assert "tool_calls" not in result


@pytest.mark.asyncio
async def test_knowledge_ask_no_hits_does_not_call_llm():
    empty_result = SimpleNamespace(to_dict=lambda: {
        "query": "不存在的问题",
        "results": [],
        "retrieved_documents": [],
        "degraded": [],
        "empty_reason": "no_match",
        "strategy": "hybrid_rrf",
    })
    service = KnowledgeService(None)
    service.search = AsyncMock(return_value=empty_result)
    result = await service.ask(
        tenant_id=uuid.uuid4(),
        query="不存在的问题",
        llm=ExplodingLLM(),
    )
    assert result["answer"] == ""
    assert result["citations"] == []
    assert result["empty_reason"] == "no_match"
    assert result["error_code"] is None


@pytest.mark.asyncio
async def test_knowledge_ask_empty_retrieval_returns_200(
    client, viewer_token
):
    response = await client.post(
        "/api/v1/knowledge/ask",
        json={"query": "不存在的问题"},
        headers=auth_headers(viewer_token),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["answer"] == ""
    assert data["citations"] == []
    assert data["empty_reason"] == "knowledge_base_empty"
    assert data["error_code"] is None
