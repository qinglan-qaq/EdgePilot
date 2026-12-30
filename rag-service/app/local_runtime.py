import os

os.environ.setdefault("HF_HOME", r"E:\huggingface_cache")

import torch
from sentence_transformers import CrossEncoder, SentenceTransformer


class LocalModelRuntime:
    def __init__(self) -> None:
        self.device = "cpu"
        self._embedding_model = os.getenv("RAG_EMBEDDING_MODEL", "BAAI/bge-large-zh-v1.5")
        self._reranker_model = os.getenv("RAG_RERANK_MODEL", "BAAI/bge-reranker-large")
        self._embedder = SentenceTransformer(
            self._embedding_model,
            device=self.device,
        )
        self._reranker = CrossEncoder(
            self._reranker_model,
            device=self.device,
            activation_fn=torch.nn.Sigmoid(),
        )
        self._dimension = int(self._embedder.get_sentence_embedding_dimension())

    @property
    def embedding_model(self) -> str:
        return self._embedding_model

    @property
    def reranker_model(self) -> str:
        return self._reranker_model

    @property
    def dimension(self) -> int:
        return self._dimension

    def health(self) -> dict:
        return {
            "embedding_model": self._embedding_model,
            "reranker_model": self._reranker_model,
            "device": self.device,
            "cuda_available": bool(torch.cuda.is_available()),
            "dimension": self._dimension,
        }

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors = self._embedder.encode(
            texts,
            normalize_embeddings=True,
            batch_size=int(os.getenv("RAG_BATCH_SIZE", "8")),
            show_progress_bar=False,
        )
        if hasattr(vectors, "tolist"):
            return vectors.tolist()
        return [list(vector) for vector in vectors]

    def rerank(self, query: str, documents: list[str]) -> list[float]:
        scores = self._reranker.predict(
            [[query, doc] for doc in documents],
        )
        if hasattr(scores, "tolist"):
            scores = scores.tolist()
        if isinstance(scores, (int, float)):
            scores = [scores]
        return [float(s) for s in scores]
