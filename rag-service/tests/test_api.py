from fastapi.testclient import TestClient
from app import main


class FakeRuntime:
    def health(self):
        return {
            "embedding_model": "fake-embed",
            "reranker_model": "fake-rerank",
            "device": "cpu",
            "cuda_available": False,
        }

    def embed(self, texts):
        return [[0.1] * 1024 for _ in texts]

    def rerank(self, query, documents):
        return [0.9 - i * 0.1 for i in range(len(documents))]

    @property
    def embedding_model(self):
        return "fake-embed"

    @property
    def reranker_model(self):
        return "fake-rerank"

    @property
    def dimension(self):
        return 1024


def client():
    main.set_runtime(FakeRuntime())
    return TestClient(main.app)


def test_health_and_embed_and_rerank():
    c = client()
    health = c.get("/health")
    assert health.status_code == 200
    assert health.json()["embedding_model"] == "fake-embed"

    emb = c.post("/v1/embed", json={"texts": ["设备巡检", "告警处置"]})
    assert emb.status_code == 200
    body = emb.json()
    assert body["dimension"] == 1024
    assert len(body["vectors"]) == 2
    assert len(body["vectors"][0]) == 1024

    rerank = c.post("/v1/rerank", json={"query": "巡检", "documents": ["a", "b"]})
    assert rerank.status_code == 200
    data = rerank.json()
    assert data["scores"] == [0.9, 0.8]
    assert data["order"] == [0, 1]
