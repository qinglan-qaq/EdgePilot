"""可选的 embedding provider。

生产默认使用 ``NullEmbeddingProvider``：``available=False``、模型名为 None，
入库时 embedding 列写 NULL，检索时跳过向量腿。**绝不生成随机/哈希假向量**。
需要真实向量时由部署方注入实现（例如调用本地 embedding 服务）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import httpx

from app.core.config import get_settings

EMBEDDING_DIMENSION = 1024


@runtime_checkable
class EmbeddingProvider(Protocol):
    available: bool
    model_name: str | None
    dimension: int

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """返回与输入等长的向量列表；不可用时抛 RuntimeError。"""
        ...


@dataclass
class NullEmbeddingProvider:
    """默认实现：永远不可用，供业务显式处理降级。"""

    available: bool = False
    model_name: str | None = None
    dimension: int = EMBEDDING_DIMENSION

    async def embed(self, texts: list[str]) -> list[list[float]]:
        raise RuntimeError("embedding provider 不可用")


class HttpEmbeddingProvider:
    available = True

    def __init__(self, base_url: str, *, timeout_s: float = 30.0, transport=None):
        self._base_url = base_url.rstrip("/")
        self._timeout_s = timeout_s
        self._transport = transport
        self.model_name: str | None = "BAAI/bge-large-zh-v1.5"
        self.dimension = EMBEDDING_DIMENSION

    async def embed(self, texts: list[str]) -> list[list[float]]:
        payload = {"texts": texts}
        async with httpx.AsyncClient(
            timeout=self._timeout_s, transport=self._transport, trust_env=False
        ) as client:
            response = await client.post(f"{self._base_url}/v1/embed", json=payload)
            response.raise_for_status()
            data = response.json()
        vectors = data.get("vectors")
        if not isinstance(vectors, list):
            raise ValueError("rag_embed_invalid_response")
        result = [[float(x) for x in vec] for vec in vectors]
        ensure_dimension(result, dimension=int(data.get("dimension") or self.dimension))
        self.model_name = data.get("model") or self.model_name
        self.dimension = int(data.get("dimension") or self.dimension)
        return result


def get_embedding_provider(settings=None) -> EmbeddingProvider:
    """从配置解析 provider：配置了 RAG_SERVICE_URL 时走 HTTP，否则降级为 Null。"""
    cfg = settings or get_settings()
    if getattr(cfg, "rag_service_url", ""):
        return HttpEmbeddingProvider(
            cfg.rag_service_url,
            timeout_s=float(cfg.rag_request_timeout_s),
        )
    return NullEmbeddingProvider()


def ensure_dimension(vectors: list[list[float]], *, dimension: int = EMBEDDING_DIMENSION) -> None:
    for index, vector in enumerate(vectors):
        if len(vector) != dimension:
            raise ValueError(
                f"embedding 维度不匹配（第 {index} 条为 {len(vector)}，期望 {dimension}）"
            )
