from types import SimpleNamespace

import pytest

import app.rag.service as service_module
from app.rag.reranking import FastFusionReranker
from app.rag.retriever import HybridRetriever
from app.rag.service import RagService
from tests.conftest import TENANT


class FakeEmbedder:
    available = True
    model_name = "test-embedder"
    dimension = 1024

    def __init__(self):
        self.batch_sizes: list[int] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.batch_sizes.append(len(texts))
        return [[1.0] + [0.0] * 1023 for _ in texts]


def _settings(**overrides):
    data = {
        "env": "test",
        "rag_rerank_candidates": 8,
        "rag_rerank_max_chars": 384,
        "rag_embed_batch_size": 64,
        "rag_search_cache_size": 0,
        "rag_search_cache_ttl_s": 0.0,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


@pytest.mark.asyncio
async def test_ingest_splits_embedding_requests_at_batch_boundary(session, monkeypatch):
    monkeypatch.setattr(service_module, "get_settings", lambda: _settings(rag_embed_batch_size=64))
    embedder = FakeEmbedder()
    service = RagService(session, embedder=embedder)
    sentence = "巡检发现异常后需要记录设备编号、安装位置、发现时间和处理结果。"
    text = "# 批量嵌入测试\n\n" + (sentence * 1000) + "\n"
    result = await service.ingest_text(
        tenant_id=TENANT,
        filename="batch-large.md",
        text=text,
        title="批量嵌入大文档",
        commit=False,
    )
    assert result.chunk_count > 64
    assert len(embedder.batch_sizes) >= 2
    assert max(embedder.batch_sizes) <= 64
    assert sum(embedder.batch_sizes) == result.chunk_count


class RecordingReranker:
    available = True
    model_name = "recording-reranker"

    def __init__(self):
        self.received: list[str] = []

    async def rerank(self, query: str, documents: list[str]) -> list[float]:
        self.received = list(documents)
        return [1.0 - index * 0.1 for index in range(len(documents))]


@pytest.mark.asyncio
async def test_neural_rerank_caps_candidates_and_truncates_text(session):
    embedder = FakeEmbedder()
    service = RagService(session, embedder=embedder, reranker=FastFusionReranker())
    for index in range(4):
        await service.ingest_text(
            tenant_id=TENANT,
            filename=f"cap-{index}.md",
            text=f"# 消防通道 {index}\n\n消防通道净宽不足时应当立即清理占用。",
            title=f"消防通道手册 {index}",
            commit=False,
        )
    reranker = RecordingReranker()
    retriever = HybridRetriever(
        embedder=embedder,
        reranker=reranker,
        rerank_candidates=2,
        rerank_max_chars=5,
    )
    outcome = await retriever.search(
        session=session,
        tenant_id=TENANT,
        query="消防通道净宽",
        top_k=3,
    )
    assert outcome.strategy == "hybrid_rrf_rerank"
    assert outcome.rerank_unavailable is False
    assert len(reranker.received) == 2
    assert all(len(doc) <= 5 for doc in reranker.received)
    assert len(outcome.results) == 3
