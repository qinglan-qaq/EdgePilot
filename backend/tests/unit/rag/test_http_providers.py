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


@pytest.mark.asyncio
async def test_http_providers_disable_env_proxy(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/embed":
            return httpx.Response(200, json={"dimension": 1024, "vectors": [[0.1] * 1024]})
        if request.url.path == "/v1/rerank":
            return httpx.Response(200, json={"scores": [0.7, 0.2]})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    captured: list[dict] = []
    real_client = httpx.AsyncClient

    def recording_client(*args, **kwargs):
        captured.append(kwargs)
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", recording_client)

    embedder = HttpEmbeddingProvider("http://rag.test:8010")
    reranker = HttpRerankerProvider("http://rag.test:8010")
    await embedder.embed(["测试"])
    await reranker.rerank("问题", ["a", "b"])

    assert len(captured) == 2
    assert all(kwargs.get("trust_env") is False for kwargs in captured)
