from types import SimpleNamespace

import pytest

import app.rag.service as service_module
from app.rag.cache import get_search_cache
from app.rag.reranking import FAST_FUSION_MODEL, FastFusionReranker
from app.rag.service import RagService
from tests.conftest import TENANT


class FakeEmbedder:
    available = True
    model_name = "test-embedder"
    dimension = 1024

    def __init__(self):
        self.embed_calls = 0

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.embed_calls += 1
        return [[1.0] + [0.0] * 1023 for _ in texts]


@pytest.mark.asyncio
async def test_fast_fusion_rerank_returns_scores_for_all_candidates(session):
    service = RagService(
        session,
        embedder=FakeEmbedder(),
        reranker=FastFusionReranker(),
    )
    await service.ingest_text(
        tenant_id=TENANT,
        filename="fast-a.md",
        text="# 消防通道\n\n通道净宽不足时需要立即清理占用并记录。",
        title="消防通道巡检与占用处置手册",
        commit=False,
    )
    await service.ingest_text(
        tenant_id=TENANT,
        filename="fast-b.md",
        text="# 设备巡检\n\n设备巡检发现异常需要记录并上报工单。",
        title="设备巡检与异常上报手册",
        commit=False,
    )
    outcome = await service.search(
        tenant_id=TENANT,
        query="消防通道占用如何处理",
        top_k=2,
        bypass_cache=True,
    )
    assert outcome.strategy == "hybrid_rrf_rerank"
    assert outcome.reranker_model == FAST_FUSION_MODEL
    assert outcome.rerank_unavailable is False
    assert "reranker_unavailable" not in outcome.degraded
    assert outcome.results
    scores = [item["scores"]["rerank"] for item in outcome.results]
    assert all(score is not None for score in scores)
    assert scores == sorted(scores, reverse=True)


@pytest.mark.asyncio
async def test_search_cache_hit_skips_embedding_when_enabled(session, monkeypatch):
    get_search_cache().clear()
    embedder = FakeEmbedder()
    service = RagService(session, embedder=embedder, reranker=FastFusionReranker())
    settings = SimpleNamespace(
        env="dev",
        rag_rerank_candidates=8,
        rag_rerank_max_chars=384,
        rag_embed_batch_size=64,
        rag_search_cache_size=10,
        rag_search_cache_ttl_s=60.0,
    )
    monkeypatch.setattr(service_module, "get_settings", lambda: settings)
    try:
        await service.ingest_text(
            tenant_id=TENANT,
            filename="cache-a.md",
            text="# 缓存测试\n\n缓存命中时不应再次请求 embedding。",
            title="缓存测试文档",
            commit=False,
        )
        calls_after_ingest = embedder.embed_calls
        first = await service.search(tenant_id=TENANT, query="缓存测试", top_k=2)
        assert embedder.embed_calls == calls_after_ingest + 1
        second = await service.search(tenant_id=TENANT, query="缓存测试", top_k=2)
        assert embedder.embed_calls == calls_after_ingest + 1
        assert second.results == first.results
        bypass = await service.search(
            tenant_id=TENANT, query="缓存测试", top_k=2, bypass_cache=True
        )
        assert embedder.embed_calls == calls_after_ingest + 2
        assert bypass.results == first.results
    finally:
        get_search_cache().clear()
