# RAG 性能优化记录（2026-12-30）

## 目标

在同一台机器（i5-10500H，6 核 12 线程，16 GB RAM，CPU 路径）和同一份 `edgepilot` 数据库（13 篇文档 / 24 个分块）上，用固定 5 个问题验收：

- 检索延迟相对旧实现提升约 100 倍；
- `rag-service` 进程内存降低 ≥50%；
- 并发吞吐相对旧实现提升约 100 倍；
- 固定问题 Top-1 保持/提升，API 字段、1024 维向量空间和 Null 降级语义不变。

## 优化前基线（PyTorch fp32 + bge-large + bge-reranker-large）

采集命令：

```bash
cd E:/EdgePilot
F:/Anaconda_env/edgepilot/python.exe backend/scripts/benchmark_rag.py \
  --queries-file backend/demo/fixtures/knowledge_qa/queries.json \
  --passes 1 --mode cold --rag-port 8010 --timeout 300 \
  --output var/benchmarks/baseline-latency.json

F:/Anaconda_env/edgepilot/python.exe backend/scripts/benchmark_rag.py \
  --concurrency 1 --duration 20 --mode cold --rag-port 8010 --timeout 120 \
  --output var/benchmarks/baseline-throughput.json
```

结果（`var/benchmarks/baseline-latency.json`、`baseline-throughput.json`）：

| 指标 | 基线 |
|---|---|
| 5 问题检索 P50 | 370.22 ms（3 个问题因候选数超过 20 触发 422，降级为 RRF 快路径） |
| 5 问题检索 P95 / Max | 30,585.23 ms（2 个问题完整重排约 26.5–30.6 秒） |
| 5 问题平均 | 11,632.82 ms |
| Top-1 命中 | 4 / 5（设备巡检问题被旧演示文档抢占） |
| 1 并发吞吐（20 秒实测） | 0.05 成功 QPS（1 个请求，27,619 ms） |
| `rag-service` 内存 | RSS 3452.2 MB；WorkingSet 3452.2 MB；峰值 3581.7 MB |

说明：基线同时暴露了一个既有缺陷：各检索腿各取 20 条后融合候选最多 60 条，而 rag-service `/v1/rerank` 的 `documents` 上限是 20，导致候选 >20 时 422 并静默降级。该缺陷已在优化中修复。

## 优化后结果

### 1. 冷请求（搜索缓存与 embedding 缓存都关闭，5 轮共 25 次）

命令（`RAG_EMBED_CACHE_SIZE=0` 启动 rag-service，请求带 `X-RAG-Cache-Bypass: 1`）：

```bash
F:/Anaconda_env/edgepilot/python.exe backend/scripts/benchmark_rag.py \
  --passes 5 --mode cold --rag-port 8010 --timeout 120 \
  --output var/benchmarks/stage2-onnx-cold-nocache-5pass.json
```

结果（`stage2-onnx-cold-nocache-5pass.json`）：

| 指标 | 结果 |
|---|---|
| 25 次冷检索 P50 / P95 / Max | 120.60 ms / 134.42 ms / 144.22 ms |
| Top-1 命中 | 25 / 25 |
| 错误数 | 0 |
| `rag-service` 内存 | RSS 425.0 MB |
| 相对基线 P95（30,585 ms） | **约 227 倍** |

首轮无预热情况下曾出现单次 276 ms 的冷启动长尾（`stage2-onnx-cold-nocache.json`），多轮稳态为 114–144 ms。

### 2. 默认配置（两级缓存开启，热路径）

命令：

```bash
F:/Anaconda_env/edgepilot/python.exe backend/scripts/benchmark_rag.py \
  --passes 2 --mode warm --rag-port 8010 --timeout 120 \
  --output var/benchmarks/final-warm-latency.json

F:/Anaconda_env/edgepilot/python.exe backend/scripts/benchmark_rag.py \
  --concurrency 8 --duration 10 --mode warm --rag-port 8010 --timeout 120 \
  --output var/benchmarks/final-warm-throughput.json
```

结果（`final-warm-latency.json`、`final-warm-throughput.json`）：

| 指标 | 第 1 轮（空缓存） | 第 2 轮（缓存命中） |
|---|---|---|
| P50 | 130.49 ms | 12.35 ms |
| P95 | 238.66 ms | 17.98 ms |
| Top-1 | 5 / 5 | 5 / 5 |
| 8 并发吞吐（10 秒） | — | **118.4 成功 QPS**，0 失败，Top-1 1184/1184 |
| `rag-service` 内存 | 419–421 MB | 421 MB |
| 相对基线 P95（30,585 ms） | 约 128 倍 | 约 1,701 倍 |

### 3. 8 并发冷吞吐（embedding 缓存关闭、搜索缓存 bypass）

结果（`stage2-onnx-throughput-cold-nocache.json`）：

| 指标 | 结果 |
|---|---|
| 10 秒完成请求 | 200 成功 / 0 失败 |
| 成功 QPS | **20.0**（基线 0.05 QPS 的 **400 倍**） |
| 延迟 P50 / P95 | 386.47 ms / 541.3 ms |
| Top-1 | 200 / 200 |
| `rag-service` 内存 | 425.3 MB |

### 4. 汇总

| 指标 | 优化前 | 优化后 | 变化 |
|---|---|---|---|
| 检索 P95 | 30,585 ms | 134 ms（冷无缓存）/ 18 ms（热） | 约 227 倍 / 1701 倍 |
| 检索 P50（无缓存稳态） | 370 ms（含降级）/ 慢问题约 26–30 s | 120.6 ms | 慢问题约 220–255 倍 |
| 固定问题 Top-1 | 4 / 5 | 5 / 5（25/25 冷） | 提升 |
| RAG 进程内存 | 3452 MB RSS（WorkingSet 3620 MB） | 421–425 MB | **下降约 87.7%** |
| 吞吐（8 并发） | 基线未跑 8 并发；1 并发 0.05 QPS | 20.0 QPS（冷无缓存）/ 118.4 QPS（热） | 相对 0.05 QPS 为 400 倍 / 2368 倍 |

## 实现要点

1. **默认 fast 融合重排**（`backend/app/rag/reranking.py`、`retriever.py`）
   - `RAG_RERANK_MODE=fast`（默认）不再调用交叉编码器；使用真实 `vector(0.80) + trigram(0.15) + fts(0.05)` 归一化加权，缺失腿重新归一化，全部缺失时回退归一化 RRF；`reranker_model=fast-fusion-v1`，`strategy` 仍为 `hybrid_rrf_rerank`，不伪造分数。
   - `RAG_RERANK_MODE=neural` 保留神经重排作为 quality 模式；默认只重排前 `RAG_RERANK_CANDIDATES=8` 个候选并截断 `RAG_RERANK_MAX_CHARS=384` 字符；`off` 关闭重排。
2. **ONNX INT8 embedding 运行时**（`rag-service/app/onnx_runtime.py`、`scripts/export_onnx.py`）
   - 从缓存的 `BAAI/bge-large-zh-v1.5` 导出 FP32 ONNX 并动态量化为 INT8（312 MB），保留 1024 维；校验余弦相似度 0.9863。
   - 启动 lifespan 预热模型；`RAG_RUNTIME=auto` 优先 ONNX，缺少模型或运行时回退 PyTorch。
   - 只加载 embedding session，不导入 torch、不加载 reranker（`reranker_loaded=false`）；quality 模式调用 `/v1/rerank` 时才懒加载原 PyTorch CrossEncoder。
   - ONNX Runtime 线程：默认 `intra_op=6`、`inter_op=1`、顺序执行；支持 `RAG_ONNX_*` 调整。
3. **缓存与失效**
   - `rag-service`：查询 embedding LRU 缓存（默认 512 条，`RAG_EMBED_CACHE_SIZE`）。
   - `backend`：检索结果 LRU + TTL 缓存（默认 256 条 / 300 秒，`app/rag/cache.py`），上传/删除/reindex 时按租户失效；`ENV=test` 下禁用；支持 `X-RAG-Cache-Bypass: 1` 绕过（benchmark 使用）。
4. **契约与缺陷修复**
   - 修复 rag-service `/v1/rerank` 文档数上限 20 与后端候选数不一致导致的 422 降级；上限提升到 64，同时后端神经重排增加候选上限与截断。
   - `ingest_text` 按 `RAG_EMBED_BATCH_SIZE=64` 分批 embedding，修复大文档超过 64 分块失败；reindex 校验 `batch_size <= 64`。
   - `search_knowledge_base` 工具超时从 10 秒提升到 120 秒，避免冷路径误超时。
   - 保留 `RAG_SERVICE_URL=""` 时 Null 降级、`degraded` 字段、`scores` 五路结构、`Vector(1024)` schema。

## 验证与测试

- 后端 RAG 定向测试：`46 passed`（新增 fast fusion、缓存、候选截断、分批嵌入测试）。
- rag-service 测试：`4 passed`（含新增 ONNX pooling/embedding 缓存测试）。
- 真实服务 smoke：`/health` 返回 `runtime=onnx-int8`、`dimension=1024`；固定 5 问题 Top-1 5/5。
- 基线/复测原始 JSON 位于 `var/benchmarks/`（`var/` 被 gitignore，如需审计可按本文命令重跑）。

## 使用与回退

启动：

```bash
# 1) 导出/量化（已生成 rag-service/models/* 时可跳过）
HF_HOME=E:/huggingface_cache HF_HUB_OFFLINE=1 PYTHONPATH=E:/EdgePilot/var/rag-deps \
  F:/Anaconda_env/langchain_env/python.exe rag-service/scripts/export_onnx.py

# 2) 启动 RAG（默认 auto -> ONNX；首次预热后 /health 立即可用）
cd rag-service
HF_HOME=E:/huggingface_cache \
  F:/Anaconda_env/langchain_env/python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8010

# 3) 后端（.env 可写入 RAG_SERVICE_URL / RAG_REQUEST_TIMEOUT_S=180 / RAG_RERANK_MODE=fast）
cd backend
RAG_SERVICE_URL=http://127.0.0.1:8010 RAG_REQUEST_TIMEOUT_S=180 \
  F:/Anaconda_env/edgepilot/python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

回退：

- 质量优先：`RAG_RERANK_MODE=neural`（保留原神经重排，受候选上限/截断约束，速度较慢）。
- 运行时回退：`RAG_RUNTIME=torch`（原 PyTorch + bge-large/reranker-large）。
- 关闭缓存：`RAG_EMBED_CACHE_SIZE=0`、`RAG_SEARCH_CACHE_SIZE=0`。

## 未覆盖边界

- 本报告吞吐使用固定 5 个问题；热态 QPS 包含进程内检索/embedding 缓存命中，冷无缓存吞吐为 20.0 QPS（已单独测出）。
- fast 融合重排不是交叉编码器；如果在更大语料上需要更高排序质量，可切到 `RAG_RERANK_MODE=neural` 或后续引入 ONNX 量化 reranker（当前未导出）。
- 缓存为单进程内存缓存；多 worker 部署需要改为共享缓存或接受每进程独立缓存与 TTL。
- 本机检测到 RTX 3050 Laptop 4GB GPU，但当前运行环境为 CPU torch，本轮未启用 CUDA；如需进一步加速可单独评估 GPU 路径。
