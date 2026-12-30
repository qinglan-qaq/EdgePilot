"""可选的 reranker provider。

默认 ``NullRerankerProvider`` 不可用：检索按 RRF 排序并标记
``reranker_unavailable`` / ``reranker_model=null``，不伪造任何重排分数。

部署方可注入实现；接口只要求返回与输入等长、有限的分值列表。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import httpx

from app.core.config import get_settings


@runtime_checkable
class RerankerProvider(Protocol):
    available: bool
    model_name: str | None

    async def rerank(self, query: str, documents: list[str]) -> list[float]:
        """返回与 documents 等长的相关性分值；不可用时抛 RuntimeError。"""
        ...


@dataclass
class NullRerankerProvider:
    available: bool = False
    model_name: str | None = None

    async def rerank(self, query: str, documents: list[str]) -> list[float]:
        raise RuntimeError("reranker provider 不可用")


class HttpRerankerProvider:
    available = True

    def __init__(self, base_url: str, *, timeout_s: float = 30.0, transport=None):
        self._base_url = base_url.rstrip("/")
        self._timeout_s = timeout_s
        self._transport = transport
        self.model_name: str | None = "BAAI/bge-reranker-large"

    async def rerank(self, query: str, documents: list[str]) -> list[float]:
        async with httpx.AsyncClient(
            timeout=self._timeout_s, transport=self._transport, trust_env=False
        ) as client:
            response = await client.post(
                f"{self._base_url}/v1/rerank",
                json={"query": query, "documents": documents},
            )
            response.raise_for_status()
            data = response.json()
        scores = [float(x) for x in data.get("scores", [])]
        validate_rerank_scores(scores, len(documents))
        self.model_name = data.get("model") or self.model_name
        return scores


def get_reranker_provider(settings=None) -> RerankerProvider:
    """配置了 RAG_SERVICE_URL 时走 HTTP，否则保持不可用降级。"""
    cfg = settings or get_settings()
    if getattr(cfg, "rag_service_url", ""):
        return HttpRerankerProvider(
            cfg.rag_service_url,
            timeout_s=float(cfg.rag_request_timeout_s),
        )
    return NullRerankerProvider()


def validate_rerank_scores(scores: list[float], expected: int) -> list[float]:
    if len(scores) != expected:
        raise ValueError(f"reranker 返回 {len(scores)} 条分数，期望 {expected} 条")
    result: list[float] = []
    for score in scores:
        value = float(score)
        if not math.isfinite(value):
            raise ValueError("reranker 返回了非有限分数")
        result.append(value)
    return result
