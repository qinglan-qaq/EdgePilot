# 知识库演示与验收说明（P0-G）

本文档记录受控中文语料、固定问题集、本地 CPU RAG 与模型配置的本地演示流程。
所有命令默认在仓库根目录执行；后端脚本在 `backend` 目录用
`F:/Anaconda_env/edgepilot/python.exe` 运行，RAG 服务使用
`F:/Anaconda_env/langchain_env/python.exe`。

## 1. 启动顺序

1. 启动基础容器：PostgreSQL（5433）、Redis（6379），以及可选的
   RabbitMQ / Mosquitto（本演示的知识库链路只依赖 PostgreSQL 与 Redis）。

   ```bash
   docker compose -f docker/compose/docker-compose.yml \
     up -d postgres redis rabbitmq mosquitto
   ```

2. 执行数据库迁移（已有库可跳过，新库必须执行）：

   ```bash
   cd backend
   F:/Anaconda_env/edgepilot/python.exe -m alembic upgrade head
   ```

3. 初始化演示账号（已存在则幂等）：

   ```bash
   export SEED_PASSWORD='edgepilot-demo'
   F:/Anaconda_env/edgepilot/python.exe scripts/seed_users.py
   ```

4. 启动本地 RAG 服务（端口 8010，默认自动使用 ONNX INT8 embedding）：

   ```bash
   # 首次或模型缺失时导出/量化（约 60 秒；产物在 rag-service/models/，已 gitignore）
   cd E:/EdgePilot
   HF_HOME=E:/huggingface_cache HF_HUB_OFFLINE=1 PYTHONPATH=E:/EdgePilot/var/rag-deps \
     F:/Anaconda_env/langchain_env/python.exe rag-service/scripts/export_onnx.py

   cd rag-service
   HF_HOME=E:/huggingface_cache \
     F:/Anaconda_env/langchain_env/python.exe -m uvicorn app.main:app \
     --host 127.0.0.1 --port 8010
   ```

   健康检查：

   ```bash
   curl -fsS http://127.0.0.1:8010/health
   ```

   期望返回 `status=ok`、`runtime=onnx-int8`、`device=cpu`、`dimension=1024`，
   `reranker_loaded=false`。模型在应用启动 lifespan 中预热；冷启动加载 ONNX
   embedding 约数秒，`/health` 不再触发 30–40 秒模型加载。若 ONNX 模型或
   `onnxruntime` 不可用，`RAG_RUNTIME=auto` 自动回退原 PyTorch 路径；
   也可显式设置 `RAG_RUNTIME=torch`。性能数据与回退说明见
   `docs/rag-performance.md`。

5. 启动后端 API（需显式配置密钥，示例值不要用于生产）：

   ```bash
   cd backend
   DATABASE_URL=postgresql+asyncpg://edgepilot:edgepilot@localhost:5433/edgepilot \
   RAG_SERVICE_URL=http://127.0.0.1:8010 \
   RAG_REQUEST_TIMEOUT_S=180 \
   RAG_RERANK_MODE=fast \
   JWT_SECRET='<至少 32 位随机串>' \
   SECRET_ENCRYPTION_KEY='<Fernet key>' \
   ENV=dev \
   LLM_MODE=real \
   DEEPSEEK_API_KEY='<真实 Key，仅在本地 .env 配置，不提交>' \
   F:/Anaconda_env/edgepilot/python.exe -m uvicorn app.main:app \
     --host 127.0.0.1 --port 8000
   ```

   只做检索验收、不调用真实 DeepSeek 时，可设 `LLM_MODE=mock`；
   但 `/knowledge/ask` 在 mock 模式下需要对应 LLM 夹具，否则返回
   `mock_fixture_missing`，因此页面“问答”演示请使用真实 Key。

6. 写入受控演示语料（8 篇，直接通过 `RagService.ingest_text` 入库，不走 HTTP）：

   ```bash
   cd backend
   RAG_SERVICE_URL=http://127.0.0.1:8010 \
     F:/Anaconda_env/edgepilot/python.exe scripts/seed_knowledge_demo.py
   ```

   首次输出 8 个 `created` 与合计分块数；重复执行输出 8 个 `duplicate`，
   退出码为 0，视为幂等成功。

7. 写入 `knowledge-qa` Agent（若尚未写入）：

   ```bash
   F:/Anaconda_env/edgepilot/python.exe scripts/seed_knowledge_qa_demo.py
   ```

8. 启动前端：

   ```bash
   cd web
   npm run dev
   # http://127.0.0.1:5173
   ```

## 2. 关键环境变量

| 变量 | 说明 |
| --- | --- |
| `DATABASE_URL` | 后端数据库；默认 `postgresql+asyncpg://edgepilot:edgepilot@localhost:5433/edgepilot` |
| `RAG_SERVICE_URL` | 本地 RAG 服务地址，演示设为 `http://127.0.0.1:8010`；留空保持 Null provider 降级 |
| `RAG_RERANK_MODE` | `fast`（默认，轻量融合重排）/ `neural`（原神经重排，quality 模式）/ `off` |
| `RAG_RERANK_CANDIDATES` / `RAG_RERANK_MAX_CHARS` | neural 模式重排候选上限（默认 8）与文本截断（默认 384 字符） |
| `RAG_EMBED_BATCH_SIZE` | 后端入库/重索引每次 embedding 批大小，默认 64（服务端上限 64） |
| `RAG_SEARCH_CACHE_SIZE` / `RAG_SEARCH_CACHE_TTL_S` | 后端检索结果 LRU 条数（默认 256）与 TTL（默认 300 秒）；`ENV=test` 下禁用 |
| `RAG_RUNTIME` | `auto`（默认优先 ONNX INT8，缺失回退 torch）/ `onnx` / `torch` |
| `RAG_EMBED_CACHE_SIZE` | rag-service 查询 embedding LRU 缓存条数，默认 512；0 表示关闭 |
| `RAG_ONNX_INTRA_OP_THREADS` / `RAG_ONNX_INTER_OP_THREADS` | ONNX Runtime CPU 线程数，默认 6 / 1 |
| `HF_HOME` | RAG 模型缓存目录，固定 `E:/huggingface_cache` |
| `RAG_EMBEDDING_MODEL` | 默认 `BAAI/bge-large-zh-v1.5`（1024 维） |
| `RAG_RERANK_MODEL` | 默认 `BAAI/bge-reranker-large` |
| `RAG_BATCH_SIZE` | embedding 批大小，默认 8 |
| `LLM_MODE` | `real` 走真实 DeepSeek；`mock` 仅用于测试/夹具 |
| `DEEPSEEK_API_KEY` | 仅在本地 `backend/.env` 配置真实值，不写入文档或 Git |
| `JWT_SECRET` / `SECRET_ENCRYPTION_KEY` | 非 test 环境启动必填；占位值会被拒绝启动 |
| `SEED_PASSWORD` | 演示账号密码，默认文档使用 `edgepilot-demo` |
| `EDGEPILOT_API_BASE` | 验收脚本 API 前缀，默认 `http://127.0.0.1:8000/api/v1` |
| `EDGEPILOT_ADMIN_EMAIL` | 验收脚本登录账号，默认 `admin@edgepilot.local` |

## 3. 受控演示语料（8 篇）

来自 `backend/scripts/demo_manuals.py` 的 `DEMO_MANUALS`（其余手册保留在
`MANUALS` 中，不属于受控演示子集）：

1. `manual-device-inspection.md` 设备巡检与异常上报手册
2. `manual-vision-alarm.md` 视觉告警复核与误报处置手册
3. `manual-event-triage.md` 事件分级与研判工单手册
4. `manual-fire-access.md` 消防通道巡检与占用处置手册
5. `manual-crowd-control.md` 人群聚集风险分级与现场处置手册
6. `manual-node-onboarding.md` 边缘节点接入与心跳运维手册
7. `manual-power-backup.md` 供电与后备电源运维手册
8. `manual-incident-response.md` 安全事件应急响应手册

入库共 17 个分块（每篇 2–3 块），所有分块写入 1024 维 embedding。

> 注意：若沿用 Phase 0 之前已上传过这 8 篇的旧库，旧分块 `embedding` 为
> NULL，`ingest_text` 会按 `doc_id` 幂等跳过而不会回填向量。演示前请使用
> 全新数据库，或先删除旧演示文档后再执行种子脚本。

## 4. 固定问题集与预期命中

固定问题集位于 `backend/demo/fixtures/knowledge_qa/queries.json`，每个问题
`top_k=5`：

| 问题 | 预期命中标题 |
| --- | --- |
| 消防通道净宽低于设计值怎么判定和处置？ | 消防通道巡检与占用处置手册 |
| 设备巡检发现异常后如何上报和记录？ | 设备巡检与异常上报手册 |
| 视觉告警复核后如何判断误报？ | 视觉告警复核与误报处置手册 |
| 人群聚集风险分为几级，分别怎么处置？ | 人群聚集风险分级与现场处置手册 |
| 边缘节点接入和心跳异常怎么处理？ | 边缘节点接入与心跳运维手册 |

验收命令：

```bash
cd backend
F:/Anaconda_env/edgepilot/python.exe -m pytest tests/integration/test_knowledge_demo_queries.py -q
F:/Anaconda_env/edgepilot/python.exe scripts/seed_knowledge_demo.py
F:/Anaconda_env/edgepilot/python.exe scripts/knowledge_demo_check.py
```

`knowledge_demo_check.py` 对每个问题输出 `ok`、`top_titles`、`degraded`、
`strategy` 与 `elapsed_ms`，任一未命中、或 `degraded` 包含
`vector_unavailable` / `reranker_unavailable` 时退出码为 1。

## 5. 页面操作步骤

1. 打开 `http://127.0.0.1:5173`，用 `admin@edgepilot.local` / `SEED_PASSWORD` 登录。
2. 进入「知识库」页面：
   - 文档列表应看到 8 篇演示手册及分块数；
   - 可选演示上传：选择一份 Markdown/PDF/TXT 文件，填写标题后点击上传，
     展示入库分块数与幂等重复上传结果。
3. 在检索框输入固定问题（例如“消防通道净宽低于设计值怎么判定和处置？”），
   点击「检索」：
   - 结果首条应命中预期标题；
   - 展开/查看每条结果的五路分数：`vector`、`fts`、`trigram`、`rrf`、`rerank`；
     不可用的腿显示为空（`null`），不会伪造 0 分。中文长问题下 `fts` 可能为
     空，这是 PostgreSQL `simple` 分词的真实结果，`vector` 与 `rerank` 应非空；
   - 顶部 readout 应显示实际 embedding/rerank 模型，`degraded` 为空。
4. 在真实 LLM 配置下点击「问答」：
   - 展示答案与引用列表；
   - 引用条目携带标题、来源、分块号与五路分数；
   - 若知识库为空会返回空答案与 `knowledge_base_empty`，不编造回答。
5. 进入「AI Observability → 模型配置」，确认模型配置可查看/保存，连接测试
   走真实 DeepSeek 时返回成功状态（不要把 Key 写入文档）。
6. 进入「Agents」页面，在“知识问答 Agent 试跑”面板选择 `knowledge-qa`，
   输入固定问题后点击「试跑」：
   - 展示答案、工具调用（`search_knowledge_base`）与检索证据；
   - 检索证据与知识库页面的命中标题一致。
7. 演示前建议保存知识库检索/问答页面截图或录屏到 `docs/evidence/` 下
   （本次代码交付未包含截图文件；页面步骤需在真实浏览器中按上述操作执行）。

## 6. CPU 耗时基线（2026-12-30 历史基线）

> 本节是 ONNX INT8 + fast 融合重排优化前的旧 PyTorch 基线，保留作对照；
> 优化后的启动方式、实测数据（冷检索 P95 约 134 ms、内存约 421 MB、8 并发
> 20–118 QPS）与回退开关见 `docs/rag-performance.md`。

测试环境：Windows + CPU（无 CUDA），`BAAI/bge-large-zh-v1.5` +
`BAAI/bge-reranker-large`，独立临时库 `edgepilot_p0g_smoke`（8 篇 / 17 分块），
后端与 RAG 服务同机运行。

- RAG 服务冷启动到 `/health` 返回 200：约 30–40 秒（两个模型加载）。
- 单条短文本 embedding：约 0.27 秒（服务端 `latency_ms` 约 242 ms）。
- 5 条短文本 rerank：约 0.85 秒（服务端 `latency_ms` 约 839 ms）。
- 固定问题集端到端 `/knowledge/search`（embedding + 三路召回 + 17 条候选
  rerank，CPU 争用下）：

  | 问题 | 预期命中 | `ok` | `degraded` | 策略 | 耗时 |
  | --- | --- | --- | --- | --- | --- |
  | 消防通道净宽低于设计值怎么判定和处置？ | 消防通道巡检与占用处置手册 | true | [] | hybrid_rrf_rerank | 22864.82 ms |
  | 设备巡检发现异常后如何上报和记录？ | 设备巡检与异常上报手册 | true | [] | hybrid_rrf_rerank | 20221.10 ms |
  | 视觉告警复核后如何判断误报？ | 视觉告警复核与误报处置手册 | true | [] | hybrid_rrf_rerank | 29333.01 ms |
  | 人群聚集风险分为几级，分别怎么处置？ | 人群聚集风险分级与现场处置手册 | true | [] | hybrid_rrf_rerank | 27145.56 ms |
  | 边缘节点接入和心跳异常怎么处理？ | 边缘节点接入与心跳运维手册 | true | [] | hybrid_rrf_rerank | 27225.15 ms |

- 结果首条五路分数示例（消防通道问题）：
  `vector=0.7274`、`fts=null`、`trigram=0.2105`、`rrf=0.0325`、
  `rerank=0.9972`。
- 说明：端到端检索耗时主要来自对较长中文分块的 CPU rerank；
  演示机性能不同会明显波动，请以现场 `elapsed_ms` 为准。
  本次 live smoke 使用 `LLM_MODE=mock`，因此 `/knowledge/ask` 返回
  `mock_fixture_missing`（未验证真实 DeepSeek 问答生成）；真实问答需在
  配置真实 `DEEPSEEK_API_KEY` 后按“页面操作步骤”第 4 步验证。
