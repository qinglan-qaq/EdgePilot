# EdgePilot Phase 0 演示闭环 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 打通本地演示闭环：受控中文文档入库、CPU embedding、全文/trigram/向量三路检索与 rerank 原始分数展示、DeepSeek 生成带引用回答、模型配置页和 Agent 试跑页双路径展示；不改动安全与可靠性后续批次范围。

**Architecture:** 独立 `rag-service/` 用 FastAPI 暴露 `/health`、`/v1/embed`、`/v1/rerank`，CPU 加载本地缓存的 `BAAI/bge-large-zh-v1.5` 和 `BAAI/bge-reranker-large`；后端通过 HTTP provider 替换现有 Null embedding/reranker，保留 `Vector(1024)` 列和三腿 RRF；DeepSeek 通过租户模型配置优先、`.env` 平台默认回退的统一 runtime 解析；前端扩展 Knowledge 页面、新增模型配置页面并给 Agents 页面增加知识库问答试跑面板。

**Tech Stack:** Python 3.11（`edgepilot` conda 环境）、FastAPI、SQLAlchemy async、PostgreSQL 16 + pgvector、`httpx`、`sentence-transformers`、`FlagEmbedding`、Vitest、Vue 3 + Element Plus、DeepSeek OpenAI-compatible API。

**Spec:** [2026-12-29-edgepilot-improvement-spec.md](../specs/2026-12-29-edgepilot-improvement-spec.md)

## Global Constraints

- 后端命令在 `E:/EdgePilot/backend` 下使用 `F:/Anaconda_env/edgepilot/python.exe` 或该环境的 `python` 执行；前端命令在 `E:/EdgePilot/web` 下使用 `npm` 执行。
- RAG 服务使用 `F:/Anaconda_env/langchain_env/python.exe` 运行，模型缓存固定 `HF_HOME=E:/huggingface_cache`；embedding 模型默认 `BAAI/bge-large-zh-v1.5`（1024 维），rerank 模型默认 `BAAI/bge-reranker-large`，设备默认 `cpu`。
- RAG 服务默认端口 `8010`；后端配置项 `RAG_SERVICE_URL` 为空时必须保持现有 Null provider 降级行为。
- 测试环境必须在导入 `app` 前强制 `LLM_MODE=mock`、`DEEPSEEK_API_KEY=""`、`RAG_SERVICE_URL=""`；任何测试不得向真实 DeepSeek 或真实 RAG 服务发请求。
- 真实演示运行配置在 `backend/.env`：`LLM_MODE=real`、`DEEPSEEK_API_KEY` 非空；不要把这个 Key 写入测试或 Git。
- DeepSeek 默认模型 `deepseek-flash`，Base URL `https://api.deepseek.com`，默认关闭思考模式；租户模型配置优先，无租户配置回退平台 `.env`。
- 保留现有 API 响应信封 `ok(data)` 和现有 `Knowledge.vue` 的 `data-test` 选择器；新增字段必须向后兼容。
- 每个任务结束前先运行该任务的失败测试/验收命令，再实现、再重跑并提交；一次 commit 只包含一个任务的变更。
- **TDD 门禁**：任何 Task 的 Step 1 测试必须先失败（RED），实现后同一命令必须通过（GREEN），并记录命令输出摘要；该 Task 未 GREEN 前不得进入下一个 Task。
- 测试文件必须在计划中给出完整可运行内容，不能只写断言描述或占位注释；新增测试文件路径与实现文件一起评审。
- 现有 `web/src/views/observability/Models.vue` 是只读“模型分析”页，不改造它作为配置页；新建 `ModelConfigs.vue`。

## Task 1: P0-A 测试隔离与基线

**Files:**
- Modify: `backend/tests/conftest.py:13-20`
- Create: `backend/tests/unit/test_test_env_isolation.py`

**Interfaces:**
- Consumes: `app.core.config.get_settings()`
- Produces: 所有测试进程默认 `settings.llm_mode == "mock"`、`settings.deepseek_api_key == ""`、`settings.rag_service_url == ""`

- [ ] **Step 1: 写失败测试**

```python
# backend/tests/unit/test_test_env_isolation.py
from app.core.config import get_settings


def test_test_suite_forces_mock_and_clears_real_model_settings():
    settings = get_settings()
    assert settings.llm_mode == "mock"
    assert settings.deepseek_api_key == ""
    assert settings.rag_service_url == ""
```

- [ ] **Step 2: 运行测试确认当前失败**

```bash
cd E:/EdgePilot/backend
F:/Anaconda_env/edgepilot/python.exe -m pytest tests/unit/test_test_env_isolation.py -q
```

Expected: FAIL，因为 `.env` 中 `LLM_MODE=real` 且 Key 非空；若本机 `.env` 未设置则按实际显示失败点和错误值。

- [ ] **Step 3: 在 `conftest.py` 顶部强制测试环境隔离**

在 `backend/tests/conftest.py` 的 `os.environ["ENV"] = "test"` 和密钥 `setdefault` 之间加入：

```python
os.environ["LLM_MODE"] = "mock"
os.environ["DEEPSEEK_API_KEY"] = ""
os.environ["RAG_SERVICE_URL"] = ""
```

- [ ] **Step 4: 重跑隔离测试和现有相关测试**

```bash
F:/Anaconda_env/edgepilot/python.exe -m pytest tests/unit/test_test_env_isolation.py tests/unit/agents/test_llm_client.py tests/integration/services/test_model_service.py -q
```

Expected: PASS，测试不会调用真实 DeepSeek。

- [ ] **Step 5: 提交**

```bash
git add backend/tests/conftest.py backend/tests/unit/test_test_env_isolation.py
git commit -m "test: isolate llm and rag settings in test environment"
```

## Task 2: P0-B 本地 RAG HTTP 服务骨架（可注入运行时）

**Files:**
- Create: `rag-service/requirements.txt`
- Create: `rag-service/app/__init__.py`
- Create: `rag-service/app/runtime.py`
- Create: `rag-service/app/main.py`
- Create: `rag-service/tests/conftest.py`
- Create: `rag-service/tests/test_api.py`

**Interfaces:**
- Produces HTTP API：
  - `GET /health` → `{status, embedding_model, reranker_model, device, cuda_available}`
  - `POST /v1/embed` 请求 `{texts: string[]}` → `{model, dimension, vectors, latency_ms}`
  - `POST /v1/rerank` 请求 `{query: string, documents: string[]}` → `{model, scores, order, latency_ms}`
- `main.set_runtime(runtime)` 供测试注入假运行时；`get_runtime()` 在首次调用时加载真实运行时。

- [ ] **Step 1: 写失败 API 测试**

`rag-service/tests/conftest.py`：

```python
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
```

`rag-service/tests/test_api.py`：

```python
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
```

- [ ] **Step 2: 运行测试确认失败**

```bash
cd E:/EdgePilot/rag-service
F:/Anaconda_env/langchain_env/python.exe -m pytest tests/test_api.py -q
```

Expected: FAIL，模块和接口尚不存在。

- [ ] **Step 3: 实现服务骨架**

`rag-service/app/runtime.py`:

```python
from typing import Protocol


class RagRuntime(Protocol):
    @property
    def embedding_model(self) -> str: ...

    @property
    def reranker_model(self) -> str: ...

    @property
    def dimension(self) -> int: ...

    def health(self) -> dict: ...

    def embed(self, texts: list[str]) -> list[list[float]]: ...

    def rerank(self, query: str, documents: list[str]) -> list[float]: ...


_runtime = None


def get_runtime():
    global _runtime
    if _runtime is None:
        from .local_runtime import LocalModelRuntime

        _runtime = LocalModelRuntime()
    return _runtime


def set_runtime(runtime) -> None:
    global _runtime
    _runtime = runtime
```

`rag-service/app/main.py`:

```python
import time

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .runtime import get_runtime, set_runtime

app = FastAPI(title="EdgePilot RAG Service")


class EmbedRequest(BaseModel):
    texts: list[str] = Field(min_length=1, max_length=64)


class RerankRequest(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    documents: list[str] = Field(min_length=1, max_length=20)


@app.get("/health")
def health():
    rt = get_runtime()
    return {"status": "ok", **rt.health()}


@app.post("/v1/embed")
def embed(req: EmbedRequest):
    if any(not text.strip() for text in req.texts):
        raise HTTPException(status_code=422, detail={"error_code": "empty_text"})
    t0 = time.perf_counter()
    try:
        vectors = get_runtime().embed(req.texts)
    except Exception as exc:
        raise HTTPException(status_code=500, detail={"error_code": "embed_failed", "message": str(exc)[:200]}) from exc
    rt = get_runtime()
    return {
        "model": rt.embedding_model,
        "dimension": rt.dimension,
        "vectors": vectors,
        "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


@app.post("/v1/rerank")
def rerank(req: RerankRequest):
    t0 = time.perf_counter()
    try:
        scores = get_runtime().rerank(req.query, req.documents)
    except Exception as exc:
        raise HTTPException(status_code=500, detail={"error_code": "rerank_failed", "message": str(exc)[:200]}) from exc
    if len(scores) != len(req.documents):
        raise HTTPException(status_code=500, detail={"error_code": "score_length_mismatch"})
    order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
    return {
        "model": get_runtime().reranker_model,
        "scores": [float(s) for s in scores],
        "order": order,
        "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


def set_runtime_for_tests(runtime) -> None:
    set_runtime(runtime)
```

同时让 `main.set_runtime = set_runtime_for_tests`，或直接在 `main.py` 导出 `set_runtime`（测试使用 `main.set_runtime(FakeRuntime())`）。在 `rag-service/requirements.txt` 记录：

```text
fastapi>=0.115
uvicorn>=0.30
httpx>=0.27
sentence-transformers>=5.4
FlagEmbedding>=1.4
```

当前 `langchain_env` 已有 `sentence-transformers`、`FlagEmbedding`、`httpx`，只缺少 `fastapi`、`uvicorn`：

```bash
F:/Anaconda_env/langchain_env/python.exe -m pip install "fastapi>=0.115" "uvicorn>=0.30"
```

创建 `rag-service/app/__init__.py` 为空文件。

- [ ] **Step 4: 重跑 API 测试**

```bash
cd E:/EdgePilot/rag-service
F:/Anaconda_env/langchain_env/python.exe -m pytest tests/test_api.py -q
```

Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add rag-service
git commit -m "feat: add local rag http service skeleton"
```

## Task 3: P0-B 真实 CPU 模型加载与 smoke 脚本

**Files:**
- Create: `rag-service/app/local_runtime.py`
- Create: `rag-service/scripts/smoke.py`
- Test: `rag-service/tests/test_local_runtime.py`

**Interfaces:**
- Consumes: `sentence_transformers.SentenceTransformer`、`FlagEmbedding.FlagReranker`、`HF_HOME`、`RAG_EMBEDDING_MODEL`、`RAG_RERANK_MODEL`
- Produces: `LocalModelRuntime.embed(texts) -> list[list[float]]`、`LocalModelRuntime.rerank(query, documents) -> list[float]`、`health()`

- [ ] **Step 1: 写模型维度与加载测试（不实际下载模型）**

```python
# rag-service/tests/test_local_runtime.py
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
        def __init__(self, name, use_fp16=False):
            self.name = name

        def compute_score(self, pairs, normalize=True):
            return [0.8 for _ in pairs]

    monkeypatch.setattr(mod, "SentenceTransformer", FakeST)
    monkeypatch.setattr(mod, "FlagReranker", FakeReranker)
    rt = LocalModelRuntime()
    assert rt.dimension == 1024
    assert rt.health()["device"] == "cpu"
    assert len(rt.embed(["a"])[0]) == 1024
    assert rt.rerank("q", ["a", "b"]) == [0.8, 0.8]
```

- [ ] **Step 2: 运行测试确认失败**

```bash
cd E:/EdgePilot/rag-service
F:/Anaconda_env/langchain_env/python.exe -m pytest tests/test_local_runtime.py -q
```

Expected: FAIL，`local_runtime.py` 不存在。

- [ ] **Step 3: 实现真实模型加载**

`rag-service/app/local_runtime.py`：

```python
import os

import torch
from FlagEmbedding import FlagReranker
from sentence_transformers import SentenceTransformer

os.environ.setdefault("HF_HOME", r"E:\huggingface_cache")


class LocalModelRuntime:
    def __init__(self) -> None:
        self.device = "cpu"
        self._embedder = SentenceTransformer(
            os.getenv("RAG_EMBEDDING_MODEL", "BAAI/bge-large-zh-v1.5"),
            device=self.device,
        )
        self._reranker = FlagReranker(
            os.getenv("RAG_RERANK_MODEL", "BAAI/bge-reranker-large"),
            use_fp16=False,
        )
        self._embedding_model = os.getenv("RAG_EMBEDDING_MODEL", "BAAI/bge-large-zh-v1.5")
        self._reranker_model = os.getenv("RAG_RERANK_MODEL", "BAAI/bge-reranker-large")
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
        return vectors.tolist()

    def rerank(self, query: str, documents: list[str]) -> list[float]:
        scores = self._reranker.compute_score(
            [[query, doc] for doc in documents],
            normalize=True,
        )
        if isinstance(scores, (int, float)):
            scores = [scores]
        return [float(s) for s in scores]
```

`rag-service/scripts/smoke.py`：

```python
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.local_runtime import LocalModelRuntime


def main():
    t0 = time.perf_counter()
    rt = LocalModelRuntime()
    print(json.dumps({"load_ms": round((time.perf_counter() - t0) * 1000, 2), **rt.health()}, ensure_ascii=False))
    t1 = time.perf_counter()
    vecs = rt.embed(["消防通道被占用怎么处理？"])
    print(json.dumps({"embed_ms": round((time.perf_counter() - t1) * 1000, 2), "dim": len(vecs[0])}))
    t2 = time.perf_counter()
    scores = rt.rerank("消防通道", ["通道净宽不足需要整改", "设备巡检记录要求"])
    print(json.dumps({"rerank_ms": round((time.perf_counter() - t2) * 1000, 2), "scores": scores}))


if __name__ == "__main__":
    main()
```

- [ ] **Step 4: 运行测试和真实 smoke**

```bash
cd E:/EdgePilot/rag-service
F:/Anaconda_env/langchain_env/python.exe -m pytest tests/test_local_runtime.py -q
F:/Anaconda_env/langchain_env/python.exe scripts/smoke.py
```

Expected: 测试 PASS；smoke 输出 `device=cpu`、`dim=1024`、非空真实 embedding/rerank 分数。记录模型加载耗时、embedding 耗时、rerank 耗时作为演示基线。

- [ ] **Step 5: 提交**

```bash
git add rag-service
git commit -m "feat: load cached bge models on cpu for rag service"
```

## Task 4: P0-C 后端 HTTP RAG Provider 与配置

**Files:**
- Modify: `backend/app/core/config.py:59-63`（新增 RAG 配置）
- Modify: `backend/.env.example:33-39`（新增 RAG 配置示例）
- Modify: `backend/app/rag/embedding.py`
- Modify: `backend/app/rag/reranking.py`
- Create: `backend/tests/unit/rag/test_http_providers.py`

**Interfaces:**
- Consumes: `Settings.rag_service_url`、`Settings.rag_request_timeout_s`、`EMBEDDING_DIMENSION`
- Produces: `get_embedding_provider(settings)` 在配置 URL 时返回 `HttpEmbeddingProvider`，否则返回 `NullEmbeddingProvider`；`get_reranker_provider(settings)` 同理返回 `HttpRerankerProvider` 或 Null

- [ ] **Step 1: 写 provider 选择与响应解析测试**

```python
# backend/tests/unit/rag/test_http_providers.py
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
```

- [ ] **Step 2: 运行测试确认失败**

```bash
cd E:/EdgePilot/backend
F:/Anaconda_env/edgepilot/python.exe -m pytest tests/unit/rag/test_http_providers.py -q
```

Expected: FAIL，HTTP provider 不存在。

- [ ] **Step 3: 增加配置字段和 HTTP provider**

在 `backend/app/core/config.py` 的 `Settings` 中、`deepseek_api_key` 附近新增：

```python
rag_service_url: str = ""
rag_request_timeout_s: float = 30.0
```

在 `backend/.env.example` 的 LLM 段后新增：

```dotenv
# 本地 RAG HTTP 服务（留空表示不启用真实向量/重排，保持原有降级行为）
RAG_SERVICE_URL=
RAG_REQUEST_TIMEOUT_S=30.0
```

在 `backend/app/rag/embedding.py` 新增类并修改工厂：

```python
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
        async with httpx.AsyncClient(timeout=self._timeout_s, transport=self._transport) as client:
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
    cfg = settings or get_settings()
    if getattr(cfg, "rag_service_url", ""):
        return HttpEmbeddingProvider(
            cfg.rag_service_url,
            timeout_s=float(cfg.rag_request_timeout_s),
        )
    return NullEmbeddingProvider()
```

在 `backend/app/rag/reranking.py` 新增：

```python
class HttpRerankerProvider:
    available = True

    def __init__(self, base_url: str, *, timeout_s: float = 30.0, transport=None):
        self._base_url = base_url.rstrip("/")
        self._timeout_s = timeout_s
        self._transport = transport
        self.model_name: str | None = "BAAI/bge-reranker-large"

    async def rerank(self, query: str, documents: list[str]) -> list[float]:
        async with httpx.AsyncClient(timeout=self._timeout_s, transport=self._transport) as client:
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
    cfg = settings or get_settings()
    if getattr(cfg, "rag_service_url", ""):
        return HttpRerankerProvider(
            cfg.rag_service_url,
            timeout_s=float(cfg.rag_request_timeout_s),
        )
    return NullRerankerProvider()
```

注意在两个模块顶部按现有风格导入 `httpx`、`get_settings`；不要把 `rag_service_url` 写进 `RagService` 构造默认值，让现有工厂继续作为唯一接线点。

- [ ] **Step 4: 重跑 provider 测试和现有 RAG 测试**

```bash
F:/Anaconda_env/edgepilot/python.exe -m pytest tests/unit/rag/test_http_providers.py tests/unit/rag/test_rag_units.py tests/integration/test_rag.py -q
```

Expected: PASS；`RAG_SERVICE_URL` 为空时仍走 Null 并保持旧降级断言。

- [ ] **Step 5: 提交**

```bash
git add backend/app/core/config.py backend/.env.example backend/app/rag/embedding.py backend/app/rag/reranking.py backend/tests/unit/rag/test_http_providers.py
git commit -m "feat: add http embedding and rerank providers"
```

## Task 5: P0-C 检索原始结果与入库维度元数据

**Files:**
- Modify: `backend/app/rag/retriever.py:135-148`、`backend/app/rag/retriever.py:400-404`
- Modify: `backend/app/rag/service.py:144-160`
- Test: `backend/tests/integration/test_rag.py`（新增断言/用例）

**Interfaces:**
- Consumes: `HybridRetriever.retrieved_documents`、`RagService.ingest_text`
- Produces: `RetrievalOutcome.to_dict()` 增加 `retrieved_documents` 列表；入库 `meta` 增加 `embedding_dimension`；现有 `results[].scores` 五键保持兼容

- [ ] **Step 1: 写失败断言**

在 `backend/tests/integration/test_rag.py` 末尾增加一个测试（沿用文件内现有 `FakeEmbedder`/`FakeReranker` 夹具）：

```python
@pytest.mark.asyncio
async def test_search_exposes_raw_candidates_and_dimension_metadata(session):
    service = RagService(session, embedder=FakeEmbedder(), reranker=FakeReranker())
    await service.ingest_text(
        tenant_id=TENANT,
        filename="manual-demo.md",
        text="# 消防通道\n\n通道净宽不足时应当立即清理占用。\n\n# 设备巡检\n\n巡检发现异常需要记录并上报。",
        title="消防通道巡检与占用处置手册",
        commit=False,
    )
    outcome = await service.search(tenant_id=TENANT, query="消防通道占用如何处理", top_k=3)
    payload = outcome.to_dict()
    assert "retrieved_documents" in payload
    assert all("scores" in item for item in payload["retrieved_documents"])
    assert set(payload["results"][0]["scores"]).issuperset({"vector", "fts", "trigram", "rrf", "rerank"})
    assert payload["results"][0]["scores"]["vector"] is not None
    assert payload["embedding_model"] == "test-embedder"
```

- [ ] **Step 2: 运行测试确认失败**

```bash
cd E:/EdgePilot/backend
F:/Anaconda_env/edgepilot/python.exe -m pytest tests/integration/test_rag.py -q
```

Expected: 新断言失败，`retrieved_documents` 不在 `to_dict()`。

- [ ] **Step 3: 修改 `to_dict()` 和入库 meta**

在 `RetrievalOutcome.to_dict()` 返回字典中增加：

```python
"retrieved_documents": self.retrieved_documents,
```

在 `RagService.ingest_text` 写入 `KnowledgeChunk.meta` 的字典中，在 `embedding_model` 后增加维度字段：

```python
"embedding_dimension": len(embedding[0]) if embedding else None,
```

确保现有 `payload["results"]` 字段名不变，只追加 `retrieved_documents`，前端按新增可选字段解析。

- [ ] **Step 4: 重跑 RAG 测试并提交**

```bash
F:/Anaconda_env/edgepilot/python.exe -m pytest tests/unit/rag tests/integration/test_rag.py -q
git add backend/app/rag/retriever.py backend/app/rag/service.py backend/tests/integration/test_rag.py
git commit -m "feat: expose raw retrieval candidates and embedding dimension"
```

## Task 6: P0-D 后端模型配置、DeepSeek Runtime 与真实测试连接

**Files:**
- Modify: `backend/app/core/config.py:59-63`
- Modify: `backend/app/agents/llm.py:204-238`、`:395`、`:516-538`、`:542-554`、`:448-485`
- Modify: `backend/app/models/model_config.py:10-31`
- Modify: `backend/app/schemas/model.py:48-64`
- Modify: `backend/app/services/model_service.py:82-101`、`:150-165`
- Create: `backend/app/agents/model_runtime.py`
- Test: `backend/tests/unit/agents/test_llm_client.py`、`backend/tests/integration/services/test_model_service.py`

**Interfaces:**
- Consumes: `Settings`、`ModelConfig`、`encrypt_key/decrypt_key`、`LLMClient`
- Produces:
  - `LLMRuntime` frozen dataclass：`provider, model_name, base_url, api_key, model_config`
  - `async def resolve_llm_runtime(session, *, tenant_id, model_config_id=None) -> LLMRuntime`
  - `ModelOut.has_api_key: bool`
  - `ModelConfig.has_api_key` property
  - `LLMClient` 在存在 `model_config` 时绝不使用平台 `deepseek_api_key` 回退；DeepSeek 默认关闭思考模式

- [ ] **Step 1: 写失败测试**

在 `backend/tests/unit/agents/test_llm_client.py` 增加：

```python
import types

import pytest

from app.agents.llm import LLMClient, LLMResponse
from app.schemas.model import ModelOut
from app.services.model_service import ModelService
from tests.conftest import TENANT


def test_model_config_without_key_does_not_fallback_to_platform_key(monkeypatch):
    import app.agents.llm as llm_mod

    monkeypatch.setattr(
        llm_mod,
        "get_settings",
        lambda: types.SimpleNamespace(deepseek_api_key="platform-key"),
    )
    client = LLMClient(mode="real")
    assert client._resolve_api_key({"api_key_enc": None}) == ""
    assert "has_api_key" in ModelOut.model_fields


@pytest.mark.asyncio
async def test_model_out_has_api_key_flag_and_test_connection_uses_configured_source(monkeypatch, session):
    service = ModelService(session)
    row = await service.create(
        tenant_id=TENANT,
        name="deepseek-demo",
        model_type="llm",
        provider="deepseek",
        model_name="deepseek-flash",
        base_url="https://api.deepseek.com",
        api_key="sk-test-demo",
    )
    dumped = ModelOut.model_validate(row).model_dump()
    assert dumped["has_api_key"] is True
    assert "api_key" not in dumped
    assert "api_key_enc" not in dumped
    assert "sk-test-demo" not in str(dumped)
    assert row.api_key_enc

    class FakeLLMClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def chat(self, messages, **kwargs):
            return LLMResponse(content="OK", model_name="deepseek-flash", provider="deepseek")

    monkeypatch.setattr("app.services.model_service.LLMClient", FakeLLMClient)
    result = await service.test_connection(row.id)
    assert result["ok"] is True
    assert result["model"] == "deepseek-flash"
```

- [ ] **Step 2: 运行测试确认失败**

```bash
cd E:/EdgePilot/backend
F:/Anaconda_env/edgepilot/python.exe -m pytest tests/unit/agents/test_llm_client.py tests/integration/services/test_model_service.py -q
```

Expected: FAIL，缺 `has_api_key`、回退仍存在、`test_connection` 仍返回 `llm_client_not_ready`。

- [ ] **Step 3: 实现 settings、属性、安全解析器和真实连接测试**

`backend/app/core/config.py` 增补：

```python
llm_base_url: str = "https://api.deepseek.com"
llm_model: str = "deepseek-flash"
llm_thinking_disabled: bool = True
```

`backend/.env.example` 增补：

```dotenv
LLM_BASE_URL=https://api.deepseek.com
LLM_MODEL=deepseek-flash
LLM_THINKING_DISABLED=true
```

`backend/app/models/model_config.py` 的 `ModelConfig` 增加：

```python
@property
def has_api_key(self) -> bool:
    return bool(self.api_key_enc)
```

`backend/app/schemas/model.py` 的 `ModelOut` 增加：

```python
has_api_key: bool = False
```

`backend/app/agents/model_runtime.py`：

```python
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.crypto import decrypt_key
from app.models.model_config import ModelConfig


@dataclass(frozen=True)
class LLMRuntime:
    provider: str
    model_name: str
    base_url: str | None
    api_key: str
    model_config: Any | None


async def resolve_llm_runtime(
    session: AsyncSession,
    *,
    tenant_id,
    model_config_id: int | None = None,
) -> LLMRuntime:
    settings = get_settings()
    row = None
    if model_config_id is not None:
        row = await session.scalar(
            select(ModelConfig).where(
                ModelConfig.tenant_id == tenant_id,
                ModelConfig.id == model_config_id,
                ModelConfig.model_type == "llm",
            )
        )
        if row is None:
            raise ValueError("model_config_not_found")
    else:
        row = await session.scalar(
            select(ModelConfig)
            .where(
                ModelConfig.tenant_id == tenant_id,
                ModelConfig.model_type == "llm",
                ModelConfig.status == "active",
            )
            .order_by(ModelConfig.id)
            .limit(1)
        )
    if row is not None:
        key = decrypt_key(row.api_key_enc) if row.api_key_enc else ""
        return LLMRuntime(
            provider=row.provider,
            model_name=row.model_name,
            base_url=row.base_url,
            api_key=key,
            model_config=row,
        )
    return LLMRuntime(
        provider="deepseek",
        model_name=settings.llm_model,
        base_url=settings.llm_base_url,
        api_key=settings.deepseek_api_key,
        model_config=None,
    )
```

`backend/app/agents/llm.py` 关键修改：

```python
def _resolve_api_key(self, model_config: Any | None) -> str:
    if self._explicit_api_key:
        return self._explicit_api_key
    if model_config is not None:
        encrypted = _cfg_get(model_config, "api_key_enc")
        if not encrypted:
            return ""
        try:
            return decrypt_key(encrypted)
        except Exception as exc:
            logger.warning("model_config.api_key_enc 解密失败：%s", type(exc).__name__)
            return ""
    return get_settings().deepseek_api_key or ""
```

将 `_real` 中 `base_url` 解析改为：

```python
settings = get_settings()
base_url = (
    self.base_url
    or _cfg_get(model_config, "base_url")
    or settings.llm_base_url
)
```

`_identity` 的缺省模型改为：

```python
if not model_name:
    model_name = "mock" if self.effective_mode == "mock" else (get_settings().llm_model or "deepseek-flash")
```

在 `_call_model` 增加可选参数 `provider`、`model_config`（或构造 `extra_params` 传入），并在 `kwargs` 组装后追加：

```python
params = _cfg_get(model_config, "params")
if isinstance(params, dict):
    for key in ("thinking", "reasoning_effort", "max_tokens"):
        if key in params:
            kwargs[key] = params[key]
elif provider == "deepseek" and get_settings().llm_thinking_disabled:
    kwargs["thinking"] = {"type": "disabled"}
```

`ModelService.test_connection` 替换 TODO 分支：`provider == "mock"` 保持原成功结果；无 `api_key_enc` 返回 `api_key_missing`；否则解密 并构造 `LLMClient(mode="real", api_key=key, base_url=row.base_url, model_config=row)`，调用：

```python
resp = await llm.chat(
    [{"role": "user", "content": "请只回复 OK"}],
    temperature=0.0,
)
```

按 `resp.error_code` 返回 `{"ok": False, "latency_ms": ..., "error_code": resp.error_code}`，成功返回 `{"ok": True, "latency_ms": ..., "model": resp.model_name}`；测试中用 monkeypatch 替换 `LLMClient.chat` 为固定 `LLMResponse`，禁止联网。

- [ ] **Step 4: 重跑后端相关测试**

```bash
F:/Anaconda_env/edgepilot/python.exe -m pytest tests/unit/agents/test_llm_client.py tests/integration/services/test_model_service.py tests/unit/test_secret_policy.py -q
```

Expected: PASS；确认测试不会因 `.env` 的真实 Key 触发外部请求。

- [ ] **Step 5: 提交**

```bash
git add backend/app/core/config.py backend/.env.example backend/app/agents/llm.py backend/app/models/model_config.py backend/app/schemas/model.py backend/app/services/model_service.py backend/app/agents/model_runtime.py backend/tests/unit/agents/test_llm_client.py backend/tests/integration/services/test_model_service.py
git commit -m "feat: bind tenant model config and add real connection test"
```

## Task 7: P0-D 前端模型配置页面

**Files:**
- Create: `web/src/api/models.ts`
- Create: `web/src/views/observability/ModelConfigs.vue`
- Modify: `web/src/router/index.ts`（新增 `/observability/model-configs`）
- Modify: `web/src/views/observability/ObservabilityLayout.vue`（新增导航入口）
- Create: `web/tests/test_model_configs_page.spec.ts`

**Interfaces:**
- Consumes: `web/src/api/http.ts` 的 `api` 客户端和 `PageResult<T>`；后端 `/api/v1/models` 系列接口与 `has_api_key`
- Produces: 模型配置列表、创建/编辑表单（name/model_type/provider/model_name/base_url/api_key）、测试连接按钮和结果提示

- [ ] **Step 1: 写失败组件测试**

```ts
// web/tests/test_model_configs_page.spec.ts
import { mount, flushPromises } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import ModelConfigs from '@/views/observability/ModelConfigs.vue'

const listModels = vi.fn()
const createModel = vi.fn()
const testModel = vi.fn()
vi.mock('@/api/models', () => ({ listModels, createModel, testModel }))

describe('ModelConfigs', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    listModels.mockResolvedValue({ items: [{ id: 1, name: 'deepseek-demo', provider: 'deepseek', model_name: 'deepseek-flash', base_url: 'https://api.deepseek.com', has_api_key: true }], total: 1, page: 1, size: 20 })
    createModel.mockResolvedValue({ id: 2, name: 'new' })
    testModel.mockResolvedValue({ ok: true, latency_ms: 20 })
    vi.clearAllMocks()
  })

  it('shows has_api_key state and test result', async () => {
    const wrapper = mount(ModelConfigs, { global: { plugins: [ElementPlus] } })
    await flushPromises()
    expect(wrapper.text()).toContain('deepseek-demo')
    expect(wrapper.text()).toContain('已配置 Key')
    await wrapper.get('[data-test="model-test-1"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('连接成功')
  })
})
```

- [ ] **Step 2: 运行测试确认失败**

```bash
cd E:/EdgePilot/web
npm test -- --run tests/test_model_configs_page.spec.ts
```

Expected: FAIL，页面和 API 模块不存在。

- [ ] **Step 3: 实现 API 客户端、页面和路由**

`web/src/api/models.ts`：

```ts
import { api } from './http'

export interface ModelConfigItem {
  id: number
  name: string
  model_type: string
  provider: string
  model_name: string
  base_url?: string | null
  has_api_key: boolean
  status: string
  params?: Record<string, unknown>
  created_at?: string | null
  updated_at?: string | null
}

export interface ModelConfigPayload {
  name: string
  model_type: string
  provider: string
  model_name: string
  base_url?: string
  api_key?: string
  params?: Record<string, unknown>
}

export const listModels = () => api.get<{ items: ModelConfigItem[]; total: number; page: number; size: number }>('/models')
export const createModel = (payload: ModelConfigPayload) => api.post<ModelConfigItem>('/models', payload)
export const updateModel = (id: number, payload: Partial<ModelConfigPayload>) => api.patch<ModelConfigItem>(`/models/${id}`, payload)
export const testModel = (id: number) => api.post<{ ok: boolean; latency_ms: number; error_code?: string; model?: string }>(`/models/${id}/test`)
```

`web/src/views/observability/ModelConfigs.vue` 使用 `PageHeader`/`Panel`/`AsyncState`（与项目现有页面一致），包含：
- 加载 `listModels()`；
- 表格列：名称、provider、model_name、base_url、Key 状态（`has_api_key ? '已配置 Key' : '未配置 Key'`）、操作（测试连接）；
- 创建/编辑表单提交 `createModel`/`updateModel`，DeepSeek 默认值：`model_type='llm'`, `provider='deepseek'`, `model_name='deepseek-flash'`, `base_url='https://api.deepseek.com'`, `params={thinking:{type:'disabled'}}`；
- 测试按钮使用 `data-test="model-test-${row.id}"`，成功后显示“连接成功”，失败显示 `error_code`。

在 `router/index.ts` 的 `/observability` 子路由增加：

```ts
{
  path: 'model-configs',
  name: 'observability-model-configs',
  component: () => import('@/views/observability/ModelConfigs.vue'),
  meta: { title: '模型配置' },
}
```

在 `ObservabilityLayout.vue` 导航增加“模型配置”入口；保留原 `/observability/models` 模型分析页不变。

- [ ] **Step 4: 运行前端类型检查和测试**

```bash
cd E:/EdgePilot/web
npx vitest run tests/test_model_configs_page.spec.ts
npm run build
```

Expected: 组件测试 PASS，`vue-tsc` 和构建通过。

- [ ] **Step 5: 提交**

```bash
git add web/src/api/models.ts web/src/views/observability/ModelConfigs.vue web/src/router/index.ts web/src/views/observability/ObservabilityLayout.vue web/tests/test_model_configs_page.spec.ts
git commit -m "feat: add model configuration page for deepseek"
```

## Task 8: P0-E 后端知识库问答接口

**Files:**
- Modify: `backend/app/schemas/knowledge.py`
- Modify: `backend/app/services/knowledge_service.py`
- Modify: `backend/app/api/v1/knowledge.py`
- Create: `backend/tests/integration/test_knowledge_ask.py`

**Interfaces:**
- Consumes: `RagService.search`、`resolve_llm_runtime`、`LLMClient.chat`
- Produces: `POST /api/v1/knowledge/ask`，请求 `{query, top_k?, model_config_id?}`，返回 `{query, answer, citations, results, retrieved_documents, degraded, empty_reason, strategy, note, provider, model_name, error_code}`

- [ ] **Step 1: 写失败接口测试（注入 fake LLM，禁止联网）**

```python
# backend/tests/integration/test_knowledge_ask.py
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agents.llm import LLMResponse
from app.services.knowledge_service import KnowledgeService


class FakeLLM:
    async def chat(self, messages, **kwargs):
        return LLMResponse(content="应依据消防通道手册处理 [1]。", model_name="deepseek-flash", provider="deepseek")


class ExplodingLLM:
    async def chat(self, messages, **kwargs):
        raise AssertionError("empty retrieval must not call llm")


def _hit_payload():
    return {
        "chunk_id": 1,
        "doc_id": "doc-1",
        "title": "消防通道巡检与占用处置手册",
        "source": "manual-fire-access.md",
        "chunk_no": 1,
        "snippet": "通道净宽低于设计值时记占用，先清理再记录。",
        "score": 0.91,
        "scores": {"vector": 0.88, "fts": 0.4, "trigram": 0.5, "rrf": 0.03, "rerank": 0.91},
    }


@pytest.mark.asyncio
async def test_knowledge_ask_returns_answer_citations_and_scores():
    hit = _hit_payload()
    search_result = SimpleNamespace(to_dict=lambda: {
        "query": "消防通道净宽不足怎么处理",
        "results": [hit],
        "retrieved_documents": [hit],
        "degraded": [],
        "strategy": "hybrid_rrf_rerank",
        "embedding_model": "BAAI/bge-large-zh-v1.5",
        "reranker_model": "BAAI/bge-reranker-large",
    })
    service = KnowledgeService(None)
    service.search = AsyncMock(return_value=search_result)
    result = await service.ask(
        tenant_id=uuid.uuid4(),
        query="消防通道净宽不足怎么处理",
        llm=FakeLLM(),
    )
    assert result["answer"] == "应依据消防通道手册处理 [1]。"
    assert result["citations"] == [hit]
    assert set(result["results"][0]["scores"]) == {"vector", "fts", "trigram", "rrf", "rerank"}
    assert "tool_calls" not in result


@pytest.mark.asyncio
async def test_knowledge_ask_no_hits_does_not_call_llm():
    empty_result = SimpleNamespace(to_dict=lambda: {
        "query": "不存在的问题",
        "results": [],
        "retrieved_documents": [],
        "degraded": [],
        "empty_reason": "no_match",
        "strategy": "hybrid_rrf",
    })
    service = KnowledgeService(None)
    service.search = AsyncMock(return_value=empty_result)
    result = await service.ask(
        tenant_id=uuid.uuid4(),
        query="不存在的问题",
        llm=ExplodingLLM(),
    )
    assert result["answer"] == ""
    assert result["citations"] == []
    assert result["empty_reason"] == "no_match"
```

- [ ] **Step 2: 运行测试确认失败**

```bash
cd E:/EdgePilot/backend
F:/Anaconda_env/edgepilot/python.exe -m pytest tests/integration/test_knowledge_ask.py -q
```

Expected: FAIL，路由/服务不存在。

- [ ] **Step 3: 增加 schema、服务方法和路由**

`backend/app/schemas/knowledge.py` 增加：

```python
class KnowledgeAskRequest(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    top_k: int = Field(default=5, ge=1, le=20)
    model_config_id: int | None = Field(default=None, ge=1)
```

`backend/app/services/knowledge_service.py` 增加：

```python
async def ask(self, *, tenant_id, query: str, top_k: int = 5, model_config_id: int | None = None, llm=None) -> dict:
    outcome = await self.search(tenant_id=tenant_id, query=query, top_k=top_k)
    payload = outcome.to_dict()
    results = payload.get("results", [])
    if not results:
        return {**payload, "query": query, "answer": "", "citations": [], "provider": None, "model_name": None, "error_code": payload.get("empty_reason")}

    context = "\n\n".join(
        f"[{i + 1}] {hit['title']}（{hit['source']} 第 {hit['chunk_no']} 块）\n{hit['snippet']}"
        for i, hit in enumerate(results)
    )
    if llm is None:
        from app.agents.llm import LLMClient
        from app.agents.model_runtime import resolve_llm_runtime
        from app.core.config import get_settings

        runtime = await resolve_llm_runtime(
            self.session,
            tenant_id=tenant_id,
            model_config_id=model_config_id,
        )
        llm = LLMClient(
            mode=get_settings().llm_mode,
            api_key=runtime.api_key,
            base_url=runtime.base_url,
            model_config=runtime.model_config,
        )
    response = await llm.chat(
        [
            {"role": "system", "content": "只依据检索片段回答；引用片段时标注 [编号]；找不到就说未找到，不要编造。"},
            {"role": "user", "content": f"问题：{query}\n\n检索片段：\n{context}"},
        ],
        temperature=0.0,
    )
    return {
        **payload,
        "query": query,
        "answer": response.content,
        "citations": results,
        "provider": response.provider,
        "model_name": response.model_name,
        "error_code": response.error_code,
    }
```

`backend/app/api/v1/knowledge.py` 增加：

```python
@router.post("/ask")
async def ask_knowledge(
    payload: KnowledgeAskRequest,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict:
    service = KnowledgeService(session)
    result = await service.ask(
        tenant_id=get_tenant_id(),
        query=payload.query,
        top_k=payload.top_k,
        model_config_id=payload.model_config_id,
    )
    if result.get("error_code"):
        raise HTTPException(status_code=502, detail={"code": result["error_code"], "message": "knowledge_ask_failed"})
    return ok(result)
```

并按现有 `knowledge.py` 的导入风格补 `HTTPException`、`get_current_user`、`get_tenant_id`。

- [ ] **Step 4: 重跑问答测试和现有知识库测试**

```bash
F:/Anaconda_env/edgepilot/python.exe -m pytest tests/integration/test_knowledge_ask.py tests/integration/test_rag.py -q
```

Expected: PASS；空命中不产生虚假答案。

- [ ] **Step 5: 提交**

```bash
git add backend/app/schemas/knowledge.py backend/app/services/knowledge_service.py backend/app/api/v1/knowledge.py backend/tests/integration/test_knowledge_ask.py
git commit -m "feat: add knowledge ask api with citations"
```

## Task 9: P0-E 前端知识库上传、检索分数与问答展示

**Files:**
- Modify: `web/src/api/platform.ts:248-297`
- Create: `web/src/components/knowledge/KnowledgeEvidenceTable.vue`
- Modify: `web/src/views/Knowledge.vue`
- Create: `web/tests/test_knowledge_page.spec.ts`

**Interfaces:**
- Consumes: 后端 `/knowledge/documents`、`/knowledge/search`、`/knowledge/ask` 和现有 `Knowledge.vue` 的 `load`/`runSearch` 模式
- Produces: 文档上传、删除、完整分数表、问答回答和引用展示；保留 `knowledge-query`、`knowledge-search`、`knowledge-table` 等 `data-test`

- [ ] **Step 1: 写失败组件测试**

```ts
// web/tests/test_knowledge_page.spec.ts
import { mount, flushPromises } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import Knowledge from '@/views/Knowledge.vue'

const knowledgeDocuments = vi.fn()
const knowledgeSearch = vi.fn()
const knowledgeAsk = vi.fn()
const knowledgeUpload = vi.fn()
const knowledgeDelete = vi.fn()
vi.mock('@/api/platform', () => ({
  platformApiExtra: {
    knowledgeDocuments,
    knowledgeSearch,
    knowledgeAsk,
    knowledgeUpload,
    knowledgeDelete,
  },
}))

describe('Knowledge page', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    knowledgeDocuments.mockResolvedValue({ items: [], total: 0, page: 1, size: 100 })
    knowledgeSearch.mockResolvedValue({
      query: '巡检',
      results: [{ chunk_id: 1, doc_id: 'd1', title: '设备巡检手册', source: 'manual.md', chunk_no: 1, snippet: '巡检要点', score: 0.8, scores: { vector: 0.7, fts: 0.3, trigram: 0.2, rrf: 0.04, rerank: 0.8 } }],
      degraded: [],
    })
    knowledgeAsk.mockResolvedValue({
      query: '巡检',
      answer: '应按照手册执行 [1]',
      citations: [{ chunk_id: 1, doc_id: 'd1', title: '设备巡检手册', source: 'manual.md', chunk_no: 1, snippet: '巡检要点', score: 0.8, scores: { vector: 0.7, fts: 0.3, trigram: 0.2, rrf: 0.04, rerank: 0.8 } }],
      results: [],
      degraded: [],
    })
  })

  it('renders all score columns, ask answer and citations', async () => {
    const wrapper = mount(Knowledge, { global: { plugins: [ElementPlus] } })
    await flushPromises()
    await wrapper.get('[data-test="knowledge-query"]').setValue('巡检')
    await wrapper.get('[data-test="knowledge-search"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('0.7')
    expect(wrapper.text()).toContain('0.3')
    expect(wrapper.text()).toContain('0.8')
    await wrapper.get('[data-test="knowledge-ask"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('应按照手册执行 [1]')
  })
})
```

- [ ] **Step 2: 运行测试确认失败**

```bash
cd E:/EdgePilot/web
npm test -- --run tests/test_knowledge_page.spec.ts
```

Expected: FAIL，页面未展示完整分数和问答。

- [ ] **Step 3: 扩展 `platform.ts` 类型与 API，新增证据表组件并修改 `Knowledge.vue`**

`web/src/api/platform.ts` 增加/补全：

```ts
export interface KnowledgeScores { vector: number | null; fts: number | null; trigram: number | null; rrf: number | null; rerank: number | null }
export interface KnowledgeHit { chunk_id: number; doc_id: string; title: string; source: string; chunk_no: number; snippet: string; score: number; scores: KnowledgeScores }
export interface KnowledgeSearchResponse {
  query: string
  results: KnowledgeHit[]
  retrieved_documents?: KnowledgeHit[]
  total_candidates?: number
  empty_reason?: string | null
  degraded: string[]
  note?: string | null
  strategy?: string
  embedding_model?: string | null
  reranker_model?: string | null
}
export interface KnowledgeAskResponse extends KnowledgeSearchResponse {
  answer: string
  citations: KnowledgeHit[]
  provider?: string | null
  model_name?: string | null
  error_code?: string | null
}
```

在 `platformApiExtra` 增加：

```ts
knowledgeUpload: (file: File, title?: string) => {
  const form = new FormData()
  form.append('file', file)
  if (title) form.append('title', title)
  return api.post<KnowledgeUploadOut>('/knowledge/documents', form)
},
knowledgeDelete: (docId: string) => api.delete<{ deleted: number }>(`/knowledge/documents/${docId}`),
knowledgeAsk: (query: string, topK = 5) =>
  api.post<KnowledgeAskResponse>('/knowledge/ask', { query, top_k: topK }),
```

同时把 `knowledgeSearch` 返回类型改为 `KnowledgeSearchResponse`（保留现有参数签名 `(query, topK)`）。

创建 `web/src/components/knowledge/KnowledgeEvidenceTable.vue`：接收 `hits: KnowledgeHit[]`，用表格列展示标题、片段、`vector`、`fts`、`trigram`、`rrf`、`rerank`、`score`；`null` 显示 `—`，缺省用 `-`；用 `.ep-num` 样式；给每行 `data-test="evidence-row"`。

修改 `Knowledge.vue`：
- 使用现有 `auth` store 判断 `admin || operator` 显示上传 file input 和上传按钮；上传调用 `knowledgeUpload(file, title)` 后 `load()`；显示上传结果 `embedding_available`/`embedding_model`；
- 文档表增加删除按钮调用 `knowledgeDelete`；
- 顶部 readout 改为来自响应字段（`strategy`、`embedding_model`、`reranker_model`、`degraded`），不再硬编码“未启用/字面相似度”；
- `runSearch` 保存 `searchResult`，渲染 `KnowledgeEvidenceTable` 展示 `results`，同时展示 `degraded`/`note`/`empty_reason`；
- 新增问答输入、`data-test="knowledge-ask"` 按钮，调用 `knowledgeAsk(query)`，用 `MarkdownBlock` 展示 `answer`，下方展示 `citations`（可复用 EvidenceTable 或高亮引用）。

- [ ] **Step 4: 运行前端测试并构建**

```bash
cd E:/EdgePilot/web
npx vitest run tests/test_knowledge_page.spec.ts
npm test
npm run build
```

Expected: 测试和构建通过。

- [ ] **Step 5: 提交**

```bash
git add web/src/api/platform.ts web/src/components/knowledge/KnowledgeEvidenceTable.vue web/src/views/Knowledge.vue web/tests/test_knowledge_page.spec.ts
git commit -m "feat: show retrieval scores and knowledge ask on knowledge page"
```

## Task 10: P0-F 后端知识库问答 Agent 与种子

**Files:**
- Modify: `backend/app/schemas/agent.py:13`
- Modify: `backend/app/agents/schemas.py:132-160`
- Modify: `backend/app/api/v1/agents.py:117-166`
- Modify: `backend/app/services/knowledge_service.py`（复用 `ask`，按需更新）
- Create: `backend/scripts/seed_knowledge_qa_demo.py`
- Test: `backend/tests/integration/test_knowledge_agent.py`

**Interfaces:**
- Consumes: `KnowledgeService.ask`、`AgentService.get`、现有 `POST /agents/{id}/test` 响应字段
- Produces: `agent_type="knowledge"` 被接受；`POST /agents/{id}/test` 对知识库 Agent 返回 `output.answer/citations`、`tool_calls`、`retrieval`；种子 `knowledge-qa` Agent 和 `search_knowledge_base` 工具绑定

- [ ] **Step 1: 写失败测试**

`backend/tests/integration/test_knowledge_agent.py`（完整测试文件）：

```python
from unittest.mock import AsyncMock, patch

import pytest

from tests.conftest import auth_headers


def _fake_ask_result():
    hit = {
        "chunk_id": 1,
        "doc_id": "d1",
        "title": "设备巡检与异常上报手册",
        "source": "manual-device-inspection.md",
        "chunk_no": 1,
        "snippet": "巡检发现异常时需要记录并上报。",
        "score": 0.8,
        "scores": {
            "vector": 0.7,
            "fts": 0.3,
            "trigram": 0.2,
            "rrf": 0.04,
            "rerank": 0.8,
        },
    }
    return {
        "query": "巡检",
        "answer": "应按手册处理 [1]",
        "citations": [hit],
        "results": [hit],
        "retrieved_documents": [hit],
        "degraded": [],
        "strategy": "hybrid_rrf_rerank",
        "embedding_model": "BAAI/bge-large-zh-v1.5",
        "reranker_model": "BAAI/bge-reranker-large",
    }


@pytest.mark.asyncio
async def test_knowledge_agent_test_run_returns_tool_calls_and_retrieval(client, admin_token):
    created = await client.post(
        "/api/v1/agents",
        json={"name": "knowledge-qa-test", "agent_type": "knowledge", "config": {}},
        headers=auth_headers(admin_token),
    )
    assert created.status_code == 200
    agent_id = created.json()["data"]["id"]

    with patch(
        "app.services.knowledge_service.KnowledgeService.ask",
        new=AsyncMock(return_value=_fake_ask_result()),
    ):
        resp = await client.post(
            f"/api/v1/agents/{agent_id}/test",
            json={"task": {"query": "巡检", "top_k": 3}},
            headers=auth_headers(admin_token),
        )

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["status"] == "succeeded"
    assert body["output"]["answer"] == "应按手册处理 [1]"
    assert body["tool_calls"][0]["tool"] == "search_knowledge_base"
    assert body["tool_calls"][0]["arguments"] == {"query": "巡检", "top_k": 3}
    assert body["retrieval"]["results"][0]["scores"]["vector"] == 0.7
    assert body["retrieval"]["strategy"] == "hybrid_rrf_rerank"


@pytest.mark.asyncio
async def test_knowledge_agent_test_run_requires_query(client, admin_token):
    created = await client.post(
        "/api/v1/agents",
        json={"name": "knowledge-qa-empty-task", "agent_type": "knowledge", "config": {}},
        headers=auth_headers(admin_token),
    )
    assert created.status_code == 200
    agent_id = created.json()["data"]["id"]
    with patch(
        "app.services.knowledge_service.KnowledgeService.ask",
        new=AsyncMock(),
    ) as mocked:
        resp = await client.post(
            f"/api/v1/agents/{agent_id}/test",
            json={"task": {}},
            headers=auth_headers(admin_token),
        )
    body = resp.json()["data"]
    assert resp.status_code == 200
    assert body["status"] == "failed"
    assert body["error"] == "query_required"
    assert body["tool_calls"] == []
    mocked.assert_not_called()
```

- [ ] **Step 2: 运行测试确认失败**

```bash
cd E:/EdgePilot/backend
F:/Anaconda_env/edgepilot/python.exe -m pytest tests/integration/test_knowledge_agent.py -q
```

Expected: FAIL，`knowledge` 不是合法 `AgentType`，试跑没有知识回答分支。

- [ ] **Step 3: 实现 knowledge 类型、试跑分支与种子**

`backend/app/schemas/agent.py` 的 `AgentType` 改为：

```python
AgentType = Literal["supervisor", "device", "vision", "diagnosis", "operations", "report", "knowledge"]
```

`backend/app/agents/schemas.py` 增加：

```python
class KnowledgeOutput(EvidenceBackedOutput):
    answer: str | None = None
    citations: list[dict] = Field(default_factory=list)
    CONCLUSION_FIELDS: ClassVar[tuple[str, ...]] = ("answer",)
```

并加入 `OUTPUT_MODELS["knowledge"] = KnowledgeOutput`。

`backend/app/api/v1/agents.py` 在 `test_agent_run` 的 supervisor 分支前增加：

```python
if agent.agent_type == "knowledge":
    return await _test_knowledge_agent(agent, payload.task, session)
```

新增函数：

```python
async def _test_knowledge_agent(agent, task: dict, session: AsyncSession) -> dict:
    from app.services.knowledge_service import KnowledgeService

    query = str(task.get("query") or task.get("task") or "").strip()
    if not query:
        return ok(
            {
                "id": None,
                "agent_id": agent.id,
                "agent_version": agent.current_version,
                "status": "failed",
                "output": {},
                "error": "query_required",
                "trace_id": None,
                "span_id": None,
                "total_tokens": None,
                "total_cost": None,
                "retry_count": 0,
                "tool_calls": [],
                "retrieval": {},
            }
        )
    top_k = min(int(task.get("top_k") or 5), 20)
    result = await KnowledgeService(session).ask(
        tenant_id=get_tenant_id(),
        query=query,
        top_k=top_k,
        model_config_id=agent.model_config_id,
    )
    output = {"answer": result.get("answer", ""), "citations": result.get("citations", [])}
    status = "failed" if result.get("error_code") else "succeeded"
    return ok(
        {
            "id": None,
            "agent_id": agent.id,
            "agent_version": agent.current_version,
            "status": status,
            "output": output,
            "error": result.get("error_code"),
            "trace_id": None,
            "span_id": None,
            "total_tokens": None,
            "total_cost": None,
            "retry_count": 0,
            "tool_calls": [
                {
                    "tool": "search_knowledge_base",
                    "arguments": {"query": query, "top_k": top_k},
                    "status": "success" if result.get("results") else "empty",
                }
            ],
            "retrieval": {
                "query": query,
                "results": result.get("results", []),
                "retrieved_documents": result.get("retrieved_documents", []),
                "degraded": result.get("degraded", []),
                "strategy": result.get("strategy"),
                "embedding_model": result.get("embedding_model"),
                "reranker_model": result.get("reranker_model"),
            },
        }
    )
```

创建 `backend/scripts/seed_knowledge_qa_demo.py`（使用 `get_session_factory()` 直接幂等写入）：

```python
import asyncio
import uuid

from sqlalchemy import select

from app.core.config import get_settings
from app.core.tenancy import set_tenant_id
from app.db import get_session_factory
from app.models.agent import Agent, AgentToolBinding
from app.models.tool import Tool
from app.tools.builtin.knowledge import SEARCH_INPUT_SCHEMA, SEARCH_OUTPUT_SCHEMA


async def main():
    tenant = uuid.UUID(get_settings().tenant_default_id)
    set_tenant_id(tenant)
    async with get_session_factory()() as session:
        tool = await session.scalar(select(Tool).where(Tool.tenant_id == tenant, Tool.tool_id == "search_knowledge_base"))
        if tool is None:
            tool = Tool(
                tenant_id=tenant,
                tool_id="search_knowledge_base",
                name="知识库检索",
                description="检索本租户知识库并返回片段和相关分数",
                source="local",
                input_schema=SEARCH_INPUT_SCHEMA,
                output_schema=SEARCH_OUTPUT_SCHEMA,
                permission_scope="read",
                timeout_ms=10000,
                max_retries=1,
                side_effect=False,
                enabled=True,
            )
            session.add(tool)
            await session.flush()
        agent = await session.scalar(select(Agent).where(Agent.tenant_id == tenant, Agent.name == "knowledge-qa"))
        if agent is None:
            agent = Agent(
                tenant_id=tenant,
                name="knowledge-qa",
                agent_type="knowledge",
                config={"system_prompt": "你是知识库问答助手，只依据检索证据回答并标注引用。"},
                status="active",
            )
            session.add(agent)
            await session.flush()
            session.add(AgentToolBinding(tenant_id=tenant, agent_id=agent.id, tool_id=tool.id))
        await session.commit()


if __name__ == "__main__":
    asyncio.run(main())
```

- [ ] **Step 4: 运行后端测试**

```bash
F:/Anaconda_env/edgepilot/python.exe -m pytest tests/integration/test_knowledge_agent.py tests/integration/test_agent_test_run.py tests/unit/agents -q
```

Expected: PASS；现有 Agent 试跑行为不变。

- [ ] **Step 5: 提交**

```bash
git add backend/app/schemas/agent.py backend/app/agents/schemas.py backend/app/api/v1/agents.py backend/scripts/seed_knowledge_qa_demo.py backend/tests/integration/test_knowledge_agent.py
git commit -m "feat: add knowledge qa agent test path and seed"
```

## Task 11: P0-F 前端 Agents 试跑面板

**Files:**
- Modify: `web/src/api/platform.ts`（增加 `AgentTestResponse` 和 `testAgent`）
- Modify: `web/src/views/Agents.vue`
- Create: `web/tests/test_agents_knowledge_panel.spec.ts`

**Interfaces:**
- Consumes: `POST /agents/{id}/test` 新响应字段 `tool_calls`、`retrieval`；`KnowledgeEvidenceTable` 组件
- Produces: 在 Agents 页面选中 `knowledge` 类型 Agent，输入问题和 `top_k`，点击试跑后展示答案、引用和检索证据表

- [ ] **Step 1: 写失败组件测试**

```ts
// web/tests/test_agents_knowledge_panel.spec.ts
import { mount, flushPromises } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import Agents from '@/views/Agents.vue'

const agents = vi.fn()
const testAgent = vi.fn()
vi.mock('@/api/platform', () => ({
  platformApi: { agents },
  platformApiExtra: { testAgent },
}))

describe('Agents knowledge panel', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    agents.mockResolvedValue({ items: [{ id: 7, name: 'knowledge-qa', agent_type: 'knowledge', status: 'active', current_version: 0, config: {} }], total: 1, page: 1, size: 100 })
    testAgent.mockResolvedValue({
      agent_id: 7,
      status: 'succeeded',
      output: { answer: '应按手册处理 [1]', citations: [] },
      tool_calls: [{ tool: 'search_knowledge_base', status: 'success', arguments: { query: '巡检', top_k: 5 } }],
      retrieval: { results: [{ chunk_id: 1, doc_id: 'd1', title: '设备巡检手册', source: 'manual.md', chunk_no: 1, snippet: '巡检要点', score: 0.8, scores: { vector: 0.7, fts: 0.3, trigram: 0.2, rrf: 0.04, rerank: 0.8 } }], degraded: [] },
    })
  })

  it('runs a knowledge agent and shows tool call and evidence', async () => {
    const wrapper = mount(Agents, { global: { plugins: [ElementPlus] } })
    await flushPromises()
    await wrapper.get('[data-test="agent-query-7"]').setValue('巡检怎么做')
    await wrapper.get('[data-test="agent-test-7"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('应按手册处理 [1]')
    expect(wrapper.text()).toContain('search_knowledge_base')
    expect(wrapper.text()).toContain('0.7')
  })
})
```

- [ ] **Step 2: 运行测试确认失败**

```bash
cd E:/EdgePilot/web
npm test -- --run tests/test_agents_knowledge_panel.spec.ts
```

Expected: FAIL，Agents 页面没有试跑 API 或面板。

- [ ] **Step 3: 实现 API 和页面面板**

`web/src/api/platform.ts` 增加：

```ts
export interface AgentToolCall { tool: string; status: string; arguments?: Record<string, unknown> }
export interface AgentTestResponse {
  agent_id: number
  status: string
  output: { answer?: string; citations?: KnowledgeHit[] } & Record<string, unknown>
  error?: string | null
  tool_calls?: AgentToolCall[]
  retrieval?: Partial<KnowledgeSearchResponse>
}

// 在现有 platformApiExtra 对象内追加：
testAgent: (agentId: number, task: Record<string, unknown>) =>
  api.post<AgentTestResponse>(`/agents/${agentId}/test`, { task }),
```

修改 `Agents.vue`：在列表操作区为 `agent_type === 'knowledge'` 的增加试跑区域或展开行。至少包含：
- `input`，`data-test="agent-query-${agent.id}"`，绑定查询文本；
- `button`，`data-test="agent-test-${agent.id}"`，调用 `platformApiExtra.testAgent(agent.id, { query, top_k: 5 })`；
- 展示 `response.output.answer`（用 `MarkdownBlock` 或纯文本）、`response.tool_calls` 列表和 `KnowledgeEvidenceTable :hits="response.retrieval?.results ?? []"`；
- 失败时展示 `error`，不伪造答案。

- [ ] **Step 4: 运行前端测试和构建**

```bash
npx vitest run tests/test_agents_knowledge_panel.spec.ts
npm test
npm run build
```

Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add web/src/api/platform.ts web/src/views/Agents.vue web/tests/test_agents_knowledge_panel.spec.ts
git commit -m "feat: add knowledge agent test panel"
```

## Task 12: P0-G 受控语料、固定问题集与演示验收

**Files:**
- Create: `backend/demo/fixtures/knowledge_qa/queries.json`
- Create: `backend/tests/integration/test_knowledge_demo_queries.py`
- Create: `backend/scripts/seed_knowledge_demo.py`
- Create: `backend/scripts/knowledge_demo_check.py`
- Modify: `backend/scripts/demo_manuals.py`（只选取 8 篇作为演示子集，不删除其他文档）
- Create: `docs/knowledge-demo.md`

**Interfaces:**
- Consumes: `backend/scripts/demo_manuals.py` 的 `MANUALS`、后端 `/api/v1/knowledge/search` 和 `/api/v1/knowledge/ask`
- Produces: 8 篇受控中文演示文档入库、5 个固定问题及预期标题、一个可重复执行的 CLI 检查脚本和演示说明

- [ ] **Step 1: 写固定问题集与失败检查脚本（包含 fixture 测试）**

创建 `backend/tests/integration/test_knowledge_demo_queries.py`：

```python
import json
from pathlib import Path

from scripts.demo_manuals import MANUALS


def test_controlled_corpus_queries_match_manuals():
    backend_root = Path(__file__).resolve().parents[2]
    fixture = backend_root / "demo" / "fixtures" / "knowledge_qa" / "queries.json"
    data = json.loads(fixture.read_text(encoding="utf-8"))
    titles = {title for _, title, _ in MANUALS}
    assert 3 <= len(data) <= 5
    for item in data:
        assert item["query"].strip()
        assert item["expected_titles"]
        assert set(item["expected_titles"]) <= titles
        assert 1 <= item["top_k"] <= 20
```

先运行确认当前失败：

```bash
cd E:/EdgePilot/backend
F:/Anaconda_env/edgepilot/python.exe -m pytest tests/integration/test_knowledge_demo_queries.py -q
```

Expected: FAIL，`queries.json` 不存在。

`backend/demo/fixtures/knowledge_qa/queries.json`：

```json
[
  {"query": "消防通道净宽低于设计值怎么判定和处置？", "expected_titles": ["消防通道巡检与占用处置手册"], "top_k": 5},
  {"query": "设备巡检发现异常后如何上报和记录？", "expected_titles": ["设备巡检与异常上报手册"], "top_k": 5},
  {"query": "视觉告警复核后如何判断误报？", "expected_titles": ["视觉告警复核与误报处置手册"], "top_k": 5},
  {"query": "人群聚集风险分为几级，分别怎么处置？", "expected_titles": ["人群聚集风险分级与现场处置手册"], "top_k": 5},
  {"query": "边缘节点接入和心跳异常怎么处理？", "expected_titles": ["边缘节点接入与心跳运维手册"], "top_k": 5}
]
```

`backend/scripts/knowledge_demo_check.py`：

```python
import asyncio
import json
import os
from pathlib import Path

import httpx


async def main():
    base = os.environ.get("EDGEPILOT_API_BASE", "http://127.0.0.1:8000/api/v1")
    email = os.environ.get("EDGEPILOT_ADMIN_EMAIL", "admin@edgepilot.local")
    password = os.environ.get("SEED_PASSWORD", "edgepilot-demo")
    fixture_path = Path(__file__).resolve().parents[1] / "demo/fixtures/knowledge_qa/queries.json"
    queries = json.loads(fixture_path.read_text(encoding="utf-8"))
    async with httpx.AsyncClient(timeout=120) as client:
        login = await client.post(f"{base}/auth/login", json={"email": email, "password": password})
        login.raise_for_status()
        token = login.json()["data"]["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        for q in queries:
            resp = await client.post(f"{base}/knowledge/search", headers=headers, json={"query": q["query"], "top_k": q["top_k"]})
            resp.raise_for_status()
            data = resp.json()["data"]
            titles = [hit["title"] for hit in data.get("results", [])]
            ok = any(title in titles for title in q["expected_titles"])
            print(json.dumps({"query": q["query"], "ok": ok, "top_titles": titles[:3], "degraded": data.get("degraded"), "strategy": data.get("strategy")}, ensure_ascii=False))
            if not ok:
                raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
```

- [ ] **Step 2: 实现受控语料种子脚本**

`backend/scripts/seed_knowledge_demo.py` 复用 `demo_manuals.MANUALS` 中以下八个标题（按文件名或标题过滤）：

- `manual-device-inspection.md` 设备巡检与异常上报手册
- `manual-vision-alarm.md` 视觉告警复核与误报处置手册
- `manual-event-triage.md` 事件分级与研判工单手册
- `manual-fire-access.md` 消防通道巡检与占用处置手册
- `manual-crowd-control.md` 人群聚集风险分级与现场处置手册
- `manual-node-onboarding.md` 边缘节点接入与心跳运维手册
- `manual-power-backup.md` 供电与后备电源运维手册
- `manual-incident-response.md` 安全事件应急响应手册

脚本使用 `get_session_factory()` 和 `RagService(session).ingest_text(...)`（不经过外部 HTTP），按 `tenant_default_id` 租户幂等写入；重复执行返回 duplicate/created=false 视为成功；输出已入库标题和 chunk 数。

- [ ] **Step 3: 运行本地演示准备与验收**

确保 PostgreSQL/Redis/RabbitMQ/Mosquitto 基础容器运行、RAG 服务已启动（`uvicorn app.main:app --host 127.0.0.1 --port 8010` 在 `rag-service` 目录执行）、后端 API 已启动：

```bash
cd E:/EdgePilot/backend
F:/Anaconda_env/edgepilot/python.exe -m pytest tests/integration/test_knowledge_demo_queries.py -q
F:/Anaconda_env/edgepilot/python.exe scripts/seed_knowledge_demo.py
F:/Anaconda_env/edgepilot/python.exe scripts/knowledge_demo_check.py
```

Expected: 5 个固定问题均输出 `"ok": true`；`degraded` 不包含 `vector_unavailable` 或 `reranker_unavailable`；记录每个问题的耗时。

- [ ] **Step 4: 在页面完成演示并写说明**

按 `docs/knowledge-demo.md` 记录启动顺序、环境变量、8 篇演示文档、固定问题、预期命中、页面操作步骤（上传/搜索/查看五路分数/点击问答/查看引用/在 Agents 页试跑 `knowledge-qa`）和 CPU 耗时基线。页面操作时保存截图或录屏，不把真实 API Key 写入文档。

- [ ] **Step 5: 提交**

```bash
git add backend/demo/fixtures/knowledge_qa/queries.json backend/tests/integration/test_knowledge_demo_queries.py backend/scripts/seed_knowledge_demo.py backend/scripts/knowledge_demo_check.py docs/knowledge-demo.md
git commit -m "feat: add controlled knowledge corpus and demo acceptance"
```

## Self-Review Notes

- **Spec coverage:** P0-A 对应 Task 1；P0-B 对应 Task 2-3；P0-C 对应 Task 4-5；P0-D 对应 Task 6-7；P0-E 对应 Task 8-9；P0-F 对应 Task 10-11；P0-G 对应 Task 12。Spec 中“原始检索结果和分数、双展示路径、模型配置闭环、受控语料、CPU 基线、测试隔离”均有对应任务。
- **Type consistency:** 后端 `KnowledgeHit` 字段与 `RetrievalOutcome.to_dict()` 保持一致；前端 `KnowledgeSearchResponse`/`KnowledgeHit`/`KnowledgeAskResponse` 使用同一字段名；`AgentType` 的 `knowledge` 同步加入 schema 与试跑分支；`ModelOut.has_api_key` 与前端 `has_api_key` 一致。
- **Test rule:** 所有测试通过 `conftest` 强制 mock/空 Key/空 RAG URL；真实 DeepSeek 和真实 CPU RAG 验证只在显式演示脚本和实机页面步骤中进行。

## Execution Handoff

Plan complete and saved to `docs/plans/2026-12-30-edgepilot-phase0-implementation-plan.md`.

Two execution options:

1. **Subagent-Driven (recommended)** — controller 读取 spec 和本计划，建立隔离 git worktree；每个 Task 派发一个新 implementer subagent，完成后做 spec/quality 审核和修复循环，最后做整分支 review。
2. **Inline Execution** — 当前会话直接按 Task 顺序执行，在每个 Task 后停下来核对结果。

推荐 Subagent-Driven，因为本计划包含 12 个边界清晰、文件范围不同的 Task，适合并行准备、逐 Task 审查和隔离失败；但同一时间只并行非冲突的探索/准备，不并行写同一工作树的文件。
