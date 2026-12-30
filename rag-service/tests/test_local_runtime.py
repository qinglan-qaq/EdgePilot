from app.local_runtime import LocalModelRuntime


def test_local_runtime_uses_cached_models_and_cpu(monkeypatch):
    import app.local_runtime as mod

    class FakeST:
        def __init__(self, name, device):
            self.name = name
            self.device = device

        def get_sentence_embedding_dimension(self):
            return 1024

        def encode(self, texts, **kwargs):
            return [[0.2] * 1024 for _ in texts]

    class FakeReranker:
        def __init__(self, name, device=None, activation_fn=None):
            self.name = name
            self.device = device
            self.activation_fn = activation_fn

        def predict(self, pairs):
            return [0.8 for _ in pairs]

    monkeypatch.setattr(mod, "SentenceTransformer", FakeST)
    monkeypatch.setattr(mod, "CrossEncoder", FakeReranker)
    rt = LocalModelRuntime()
    assert rt.dimension == 1024
    assert rt.health()["device"] == "cpu"
    assert len(rt.embed(["a"])[0]) == 1024
    assert rt.rerank("q", ["a", "b"]) == [0.8, 0.8]
