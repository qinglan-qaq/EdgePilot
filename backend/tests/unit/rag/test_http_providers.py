import httpx
import pytest

from app.rag.embedding import HttpEmbeddingProvider, get_embedding_provider, NullEmbeddingProvider
from app.rag.reranking import HttpRerankerProvider, get_reranker_provider, NullRerankerProvider


class SettingsStub:
    rag_service_url = "http://rag.test:8010"
    rag_request_timeout_s = 5.0


def test_factory_uses_http_provider_when_configured_and_null_when_empty():
    assert isinstance(get_embedding_provider(SettingsStub()), HttpEmbeddingProvider)
    assert isinstance(get_reranker_provider(SettingsStub()), HttpRerankerProvider)

    class Empty:
        rag_service_url = ""
        rag_request_timeout_s = 5.0

    assert isinstance(get_embedding_provider(Empty()), NullEmbeddingProvider)
    assert isinstance(get_reranker_provider(Empty()), NullRerankerProvider)


@pytest.mark.asyncio
async def test_http_embedding_and_reranking_parse_payload():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/embed":
            return httpx.Response(200, json={"model": "bge-large-zh-v1.5", "dimension": 1024, "vectors": [[0.1] * 1024]})
        if request.url.path == "/v1/rerank":
            return httpx.Response(200, json={"model": "bge-reranker-large", "scores": [0.7, 0.2], "order": [0, 1]})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    embedder = HttpEmbeddingProvider("http://rag.test:8010", transport=transport)
    reranker = HttpRerankerProvider("http://rag.test:8010", transport=transport)
    vectors = await embedder.embed(["测试"])
    assert len(vectors[0]) == 1024
    assert await reranker.rerank("问题", ["a", "b"]) == [0.7, 0.2]
