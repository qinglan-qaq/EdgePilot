import pytest

from app.rag.reranking import (
    FAST_FUSION_MODEL,
    FastFusionReranker,
    HttpRerankerProvider,
    NullRerankerProvider,
    fast_fusion_scores,
    get_reranker_provider,
)


def test_fast_fusion_uses_real_leg_scores_and_renormalizes_missing():
    candidates = [
        {"scores": {"vector": 0.7128, "trigram": 0.2353, "fts": None, "rrf": 0.0325, "rerank": None}},
        {"scores": {"vector": 0.7505, "trigram": 0.1176, "fts": None, "rrf": 0.032, "rerank": None}},
        {"scores": {"vector": None, "trigram": 0.5, "fts": None, "rrf": 0.01, "rerank": None}},
    ]
    scores = fast_fusion_scores(candidates)
    assert len(scores) == 3
    assert all(0.0 <= score <= 1.0 for score in scores)
    # 高向量分值候选应高于高 trigram 但向量略低的候选
    assert scores[1] > scores[0]
    # 缺向量腿时按可用权重归一化，0.5 trigram 仍能产生有效分值
    assert scores[2] == pytest.approx(0.5, abs=1e-6)


def test_fast_fusion_normalizes_fts_and_falls_back_to_rrf():
    with_fts = [
        {"scores": {"vector": None, "trigram": None, "fts": 2.0, "rrf": 0.02, "rerank": None}},
        {"scores": {"vector": None, "trigram": None, "fts": 1.0, "rrf": 0.01, "rerank": None}},
    ]
    scores = fast_fusion_scores(with_fts)
    assert scores[0] == pytest.approx(1.0, abs=1e-6)
    assert scores[1] == pytest.approx(0.5, abs=1e-6)

    only_rrf = [
        {"scores": {"vector": None, "trigram": None, "fts": None, "rrf": 0.04, "rerank": None}},
        {"scores": {"vector": None, "trigram": None, "fts": None, "rrf": 0.02, "rerank": None}},
    ]
    rrf_scores = fast_fusion_scores(only_rrf)
    assert rrf_scores == [1.0, 0.5]


def test_factory_respects_rag_service_url_and_rerank_mode():
    class Base:
        rag_service_url = "http://rag.test:8010"
        rag_request_timeout_s = 5.0
        rag_rerank_mode = "fast"

    assert isinstance(get_reranker_provider(Base()), FastFusionReranker)
    assert FastFusionReranker.model_name == FAST_FUSION_MODEL

    class Neural(Base):
        rag_rerank_mode = "neural"

    assert isinstance(get_reranker_provider(Neural()), HttpRerankerProvider)

    class Off(Base):
        rag_rerank_mode = "off"

    assert isinstance(get_reranker_provider(Off()), NullRerankerProvider)

    class Empty(Base):
        rag_service_url = ""
        rag_request_timeout_s = 5.0
        rag_rerank_mode = "fast"

    assert isinstance(get_reranker_provider(Empty()), NullRerankerProvider)


@pytest.mark.asyncio
async def test_fast_fusion_reranker_rejects_document_only_call():
    reranker = FastFusionReranker()
    with pytest.raises(RuntimeError):
        await reranker.rerank("问题", ["文档"])
