import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .runtime import get_runtime, set_runtime  # noqa: F401 - re-exported for test injection


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 启动时预热运行时；/health 不再触发 30-40 秒模型加载。
    get_runtime()
    yield


app = FastAPI(title="EdgePilot RAG Service", lifespan=lifespan)


class EmbedRequest(BaseModel):
    texts: list[str] = Field(min_length=1, max_length=64)


class RerankRequest(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    documents: list[str] = Field(min_length=1, max_length=64)


@app.get("/health")
def health():
    rt = get_runtime()
    return {"status": "ok", **rt.health()}


@app.post("/v1/embed")
def embed(req: EmbedRequest):
    if any(not text.strip() for text in req.texts):
        raise HTTPException(status_code=422, detail={"error_code": "empty_text"})
    t0 = time.perf_counter()
    runtime = get_runtime()
    try:
        vectors = runtime.embed(req.texts)
    except Exception as exc:
        raise HTTPException(status_code=500, detail={"error_code": "embed_failed", "message": str(exc)[:200]}) from exc
    return {
        "model": runtime.embedding_model,
        "dimension": runtime.dimension,
        "vectors": vectors,
        "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


@app.post("/v1/rerank")
def rerank(req: RerankRequest):
    t0 = time.perf_counter()
    runtime = get_runtime()
    try:
        scores = runtime.rerank(req.query, req.documents)
    except Exception as exc:
        raise HTTPException(status_code=500, detail={"error_code": "rerank_failed", "message": str(exc)[:200]}) from exc
    if len(scores) != len(req.documents):
        raise HTTPException(status_code=500, detail={"error_code": "score_length_mismatch"})
    order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
    return {
        "model": runtime.reranker_model,
        "scores": [float(s) for s in scores],
        "order": order,
        "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
    }
