"""可选的 reranker provider。

默认 ``NullRerankerProvider`` 不可用：检索按 RRF 排序并标记
``reranker_unavailable`` / ``reranker_model=null``，不伪造任何重排分数。

部署方可注入实现；接口只要求返回与输入等长、有限的分值列表。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

import httpx

from app.core.config import get_settings

FAST_FUSION_MODEL = "fast-fusion-v1"
# 融合重排权重：vector 是语义主信号，trigram 处理中文词面命中，fts 仅在可用时补充。
_FAST_FUSION_WEIGHTS = (("vector", 0.80), ("trigram", 0.15), ("fts", 0.05))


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


class FastFusionReranker:
    """轻量融合重排：不调用模型，只用真实检索腿分数计算可复现分值。

    分值归一化到 ``[0, 1]``；缺失的检索腿不参与权重分配（按可用权重重新归一化），
    所有腿都缺失时才回退到归一化 RRF。绝不编造文档或模型调用结果。
    """

    available = True
    model_name = FAST_FUSION_MODEL

    async def rerank(self, query: str, documents: list[str]) -> list[float]:
        raise RuntimeError("fast fusion reranker 需要候选分数，不能按纯文本文档调用")


def _clamp01(value: float) -> float:
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, value))


def fast_fusion_scores(candidates: list[dict[str, Any]]) -> list[float]:
    """按真实 vector/trigram/fts 分数计算快速重排分；返回与候选等长的列表。"""
    fts_values = [
        float((item.get("scores") or {}).get("fts"))
        for item in candidates
        if (item.get("scores") or {}).get("fts") is not None
        and math.isfinite(float((item.get("scores") or {}).get("fts")))
        and float((item.get("scores") or {}).get("fts")) > 0
    ]
    max_fts = max(fts_values) if fts_values else None
    rrf_values = [
        float((item.get("scores") or {}).get("rrf"))
        for item in candidates
        if (item.get("scores") or {}).get("rrf") is not None
        and math.isfinite(float((item.get("scores") or {}).get("rrf")))
    ]
    max_rrf = max(rrf_values) if rrf_values else None

    result: list[float] = []
    for item in candidates:
        scores = item.get("scores") or {}
        weighted: list[tuple[float, float]] = []
        for leg, weight in _FAST_FUSION_WEIGHTS:
            raw = scores.get(leg)
            if raw is None:
                continue
            value = float(raw)
            if not math.isfinite(value):
                continue
            if leg == "fts":
                if max_fts is None or max_fts <= 0:
                    continue
                value = value / max_fts
            weighted.append((weight, _clamp01(value)))
        if weighted:
            total_weight = sum(weight for weight, _ in weighted)
            value = sum(weight * score for weight, score in weighted) / total_weight
        elif max_rrf and scores.get("rrf") is not None:
            value = _clamp01(float(scores["rrf"]) / max_rrf)
        else:
            value = 0.0
        result.append(round(value, 6))
    return result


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
    """未配置 RAG 服务时保持 Null 降级；否则按 rag_rerank_mode 选择 fast/neural。"""
    cfg = settings or get_settings()
    if not getattr(cfg, "rag_service_url", ""):
        return NullRerankerProvider()
    mode = str(getattr(cfg, "rag_rerank_mode", "neural") or "neural").lower()
    if mode == "off":
        return NullRerankerProvider()
    if mode == "fast":
        return FastFusionReranker()
    return HttpRerankerProvider(
        cfg.rag_service_url,
        timeout_s=float(cfg.rag_request_timeout_s),
    )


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
