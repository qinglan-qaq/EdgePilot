# EdgePilot Project Status

> 状态日期：2026-12-30  
> 用途：让其他 AI 或工程师在最短时间内确认真实实现状态、验证证据、未验证边界和恢复入口。  
> 证据原则：只写已执行的命令/响应摘要与已知限制；未验证内容明确标注，不把计划或测试替身当作真实运行结果。

## 1. TL;DR

- 仓库仍是双平面：EdgePilot 业务控制面（`backend/`、`web/`、`vision-service/`、`edge-agent/`）+ 可选的 OmniHarness Agent 运行时（`OmniHarness/`）。
- 第一阶段 Knowledge/RAG 演示闭环与 Phase 1 七批加固均已实现，已通过合并提交 `a308038` 合入 `main` 并推送远程。
- 已真实验证：本地 CPU RAG 服务、PostgreSQL 向量/全文/trigram 三路检索与 rerank、租户模型配置、真实 DeepSeek `deepseek-flash` 测试连接和 `/knowledge/ask` 带引用回答。
- 尚未真实验证：浏览器 UI 点击流程/截图、完整后端全量回归（各批次定向测试通过）。
- 主工作树：`E:\EdgePilot`（`main`）；入口提交 `a308038`。`feat/phase1-hardening` 为已合并的本地历史分支。

## 2. 分支与工作树

| 项 | 当前值 |
|---|---|
| main 工作树 | `E:\EdgePilot`，分支 `main`，HEAD `a308038` |
| 实现分支 | `feat/phase1-hardening`（已合并），`E:\EdgePilot-phase0` 为历史实现工作树 |
| Phase 0 分支提交数 | 15（`b754cb8..2d73a79`），随后进入 Phase 1 加固 |
| 最新代码提交 | `a308038 merge: phase0 knowledge demo and phase1 hardening` |
| 主工作树文档 | `docs/PROJECT_STATUS.md`、`docs/edgepilot-project-guide.md`、`docs/specs/2026-12-29-edgepilot-improvement-spec.md`、`docs/plans/2026-12-30-edgepilot-phase0-implementation-plan.md` 等，随文档提交推送 |
| 合并状态 | 已合并到 `main` 并推送 `origin/main`；未创建 PR |

### 分支提交清单

```text
55e3310 test: isolate llm and rag settings in test environment
d43bbad feat: add local rag http service skeleton
cddb735 feat: load cached bge models on cpu for rag service
2715b15 fix: use cross-encoder for cpu rerank
fa8fa1a feat: add http embedding and rerank providers
219d8f9 feat: expose raw retrieval candidates and embedding dimension
b17554d feat: bind tenant model config and add real connection test
ae715fa feat: add model configuration page for deepseek
78b4d6a feat: add knowledge ask api with citations
7fd9112 fix: return 200 for empty knowledge ask retrieval
84ceb33 feat: show retrieval scores and knowledge ask on knowledge page
4684732 feat: add knowledge qa agent test path and seed
92fe76c feat: add knowledge agent test panel
dc9fb25 feat: add controlled knowledge corpus and demo acceptance
2d73a79 fix: send deepseek thinking params via extra_body
```

## 3. 当前整体结构

### 仓库顶层

```text
backend/            FastAPI 控制面、工作流、Agent、RAG、观测、MQTT、视觉对接
web/                Vue 3 控制台
vision-service/     独立 YOLO11n CPU 视觉推理服务
edge-agent/         边缘注册、心跳、SQLite Outbox
OmniHarness/        Agent Runtime、工作区沙箱、同步、回放、评测
rag-service/        [Phase 0 新增] 本地 CPU embedding/rerank HTTP 服务
docker/             Compose、镜像和中间件配置
scripts/            离线打包、保留清理、等待服务、数据种子
docs/               spec、plan、review、runbook、状态文档
```

### Phase 0 新增/修改的核心模块

| 模块 | 文件 | 当前职责 |
|---|---|---|
| RAG HTTP 服务 | `rag-service/app/main.py`、`runtime.py`、`local_runtime.py` | `/health`、`/v1/embed`、`/v1/rerank`；CPU 加载 BGE 缓存模型 |
| RAG 后端接入 | `backend/app/rag/embedding.py`、`reranking.py`、`retriever.py`、`service.py` | HTTP provider 工厂、三路检索和 rerank、原始结果与维度元数据 |
| 模型配置/DeepSeek | `backend/app/agents/llm.py`、`model_runtime.py`、`services/model_service.py`、`models/model_config.py` | 租户模型配置解析、Key 与 `base_url` 绑定、真实测试连接、`has_api_key` |
| 知识库问答 | `backend/app/api/v1/knowledge.py`、`services/knowledge_service.py`、`schemas/knowledge.py` | `POST /knowledge/ask`：检索→上下文→LLM→引用 |
| 知识库 Agent | `backend/app/api/v1/agents.py`、`schemas/agent.py`、`agents/schemas.py`、`scripts/seed_knowledge_qa_demo.py` | `agent_type="knowledge"` 试跑、工具调用和检索证据返回、种子 Agent |
| 前端知识库页 | `web/src/views/Knowledge.vue`、`components/knowledge/KnowledgeEvidenceTable.vue`、`api/platform.ts` | 上传/删除、五路分数、问答、引用展示 |
| 模型配置页 | `web/src/views/observability/ModelConfigs.vue`、`api/models.ts`、路由与导航 | 模型列表、创建/编辑、Key 状态、测试连接 |
| Agents 试跑页 | `web/src/views/Agents.vue` | `knowledge` Agent 输入问题、展示答案、工具调用和检索证据 |
| 受控演示语料 | `backend/demo/fixtures/knowledge_qa/queries.json`、`backend/scripts/seed_knowledge_demo.py`、`knowledge_demo_check.py`、`docs/knowledge-demo.md` | 8 篇演示手册、5 个固定问题、幂等入库和检索验收 |

## 4. 已实现能力

### 4.1 本地 CPU RAG

- 模型：
  - embedding：`BAAI/bge-large-zh-v1.5`，1024 维，CPU
  - rerank：`BAAI/bge-reranker-large`，CPU（通过 `sentence_transformers.CrossEncoder`）
- 缓存：`HF_HOME=E:\huggingface_cache`
- 服务端口默认 `8010`
- 接口：`GET /health`、`POST /v1/embed`、`POST /v1/rerank`
- 空文本/错误返回结构化错误，不返回伪造向量或分数

### 4.2 后端 RAG 与检索

- `RAG_SERVICE_URL` 为空时保持 Null provider 原降级行为
- 文档入库写入真实 embedding、`embedding_model`、`embedding_dimension`
- 检索保留全文、trigram、向量、RRF、rerank 五路分数
- `RetrievalOutcome.to_dict()` 增加 `retrieved_documents`
- 支持 `POST /api/v1/knowledge/ask`：
  - 输入：`query`、`top_k`、可选 `model_config_id`
  - 输出：`answer`、`citations`、`results`、`retrieved_documents`、`degraded`、`strategy` 等
  - 空命中：HTTP 200、`answer=""`、不调用 LLM

### 4.3 模型配置与 DeepSeek

- 模型配置支持 `has_api_key`，响应仍不返回密文/明文
- `resolve_llm_runtime`：租户模型配置优先，无配置回退平台 `.env`
- 存在 `model_config` 时不再回退平台 `DEEPSEEK_API_KEY`
- DeepSeek 默认模型 `deepseek-flash`、默认 `base_url=https://api.deepseek.com`
- DeepSeek `thinking` / `reasoning_effort` 通过 `extra_body` 传递；默认关闭思考模式
- `POST /api/v1/models/{id}/test` 发起真实最小请求并返回 `ok/latency_ms/model/error_code`

### 4.4 前端

- `Knowledge.vue`：文档上传/删除、检索五路分数表、问答回答和引用
- `ModelConfigs.vue`：DeepSeek 模型配置、Key 状态、测试连接；保留 `Models.vue` 分析页不变
- `Agents.vue`：`knowledge` 类型 Agent 试跑，展示答案、`tool_calls`、检索证据

### 4.5 Phase 1 加固批次（已合并）

1. 模型与密钥配置加固：模型 CRUD 校验、`clear_api_key`、审计、脱敏扩展、Compose LLM 环境变量接线。
2. 安全默认值：Vision token 鉴权、`/metrics` Bearer + `metrics_enabled`、回环端口绑定、MQTT 鉴权、最小化健康检查、离线白名单。
3. 消息可靠性：边缘 Outbox PUBACK/在途/重试上限；后端 MQTT 手动 ACK 与持久化幂等表（迁移 `0010_mqtt_processed`）。
4. 工作流/视觉一致性：节点租约 token fencing 与陈旧上限（`0011_workflow_leases`）、Vision 认领/CAS/派发恢复（`0012_vision_claim_dispatch`）。
5. 观测治理：FULL Trace 访问门禁与审计、抓取模式（`0013_trace_capture_mode`）、METADATA 保留字段脱敏、留存根路径、SSE 先订阅后重放与去重、乱序 Trace 合并、队列指标。
6. OmniHarness：回放清单/span 哈希/提交祖先校验、幂等 owner token 与租约过期、工作区批量缓存操作摘要与预检。
7. CI/离线：完整子系统 CI 矩阵与 Makefile、可选 Vision 离线附加包打包与文档、状态存储测试对齐。

## 5. 验证结果（真实执行）

### 5.1 Task 级 TDD 验证

| Task | 结果 |
|---|---|
| Task 1 测试隔离 | `11 passed` |
| Task 2 RAG 服务骨架 | `1 passed` |
| Task 3 CPU 模型加载与 smoke | `2 passed`；真实 smoke：加载约 23s，embedding 约 1.8s，rerank 约 1.9s |
| Task 4 后端 HTTP providers | `13 passed` |
| Task 5 原始结果与维度元数据 | `23 passed` |
| Task 6 模型配置与 DeepSeek runtime | `38 passed`；后续修复提交后相关测试 `24 passed` |
| Task 7 模型配置前端 | 组件测试通过，`npm run build` 通过 |
| Task 8 知识库问答 API | `17 passed` |
| Task 9 知识库页面 | 前端全量 `223 passed`，构建通过 |
| Task 10 知识库 Agent 后端 | `54 passed` |
| Task 11 Agents 试跑页面 | 前端全量 `224 passed`，构建通过 |
| Task 12 受控语料 | fixture 测试 `1 passed`；scripts 语法检查通过 |

### 5.2 真实端到端验证

使用临时数据库 `edgepilot_p0_real`（验证后已删除）、真实 Docker PostgreSQL/Redis、真实 CPU RAG 服务（`8010`）、工作树 API（`8000`）和主目录 `backend/.env` 的真实 DeepSeek Key：

1. Alembic 迁移全部成功
2. `seed_users.py`：创建 3 个演示账号
3. `seed_knowledge_demo.py`：8 篇文档、17 个分块全部写入 embedding
4. 创建租户模型配置：HTTP 200，`has_api_key=true`，没有密钥泄漏
5. 真实 DeepSeek 连通性测试：`{"ok": true, "latency_ms": 2397, "model": "deepseek-flash"}`
6. 真实知识库检索：
   - `strategy=hybrid_rrf_rerank`
   - `degraded=[]`
   - Top 1：`消防通道巡检与占用处置手册`
   - 五路分数示例：`vector=0.7274`、`fts=null`、`trigram=0.2105`、`rrf=0.0325`、`rerank=0.9972`
   - `retrieved_documents=17`
7. 真实 `/api/v1/knowledge/ask`：
   - HTTP 200
   - `provider=deepseek`、`model_name=deepseek-flash`
   - `answer_len=603`，引用 5 条，内容带 `[1]` 引用
   - `degraded=[]`

### 5.3 验证时发现并修复的问题

1. **`FlagEmbedding 1.4.0` 与 `transformers 5.5.4` 不兼容**  
   `XLMRobertaTokenizer.prepare_for_model` 缺失；改用 `sentence_transformers.CrossEncoder` 加载缓存 reranker 后真实 smoke 通过。
2. **DeepSeek `thinking` 参数触发 SDK `TypeError`**  
   直接传给 `client.chat.completions.create(**kwargs)` 不被 OpenAI SDK 接受；改为通过 `extra_body` 传递，提交 `2d73a79`。

## 6. 未验证与已知风险

| 项 | 状态 |
|---|---|
| 浏览器真实交互/截图 | 未执行；只有 Vitest 组件/全量测试和 Vue 构建 |
| 后端全量测试 | 曾尝试 `pytest tests -q`，超过 5 分钟被停止，未取得完整结果；各 Task 定向测试通过 |
| 已知既有失败 | 原 `test_settings_have_safe_defaults` 冲突已在 `816e359` 修复 |
| 已有开发库文档向量 | 现有 `edgepilot` 库中旧 8 篇文档 `embedding IS NULL`；已提供 `backend/scripts/reindex_knowledge.py`（dry-run/execute）回填，需按需执行 |
| CPU 检索性能 | API 曾出现 20–29 秒/问题，已定位为 HTTP 代理环境影响并在 `b3957cb` 关闭 RAG provider 的 `trust_env`；演示前需复测确认 |
| 后续项（阶段外） | 多 Key 轮换/重加密、持久化 DLQ 与共享订阅公平性、跨进程工作区锁与 Go edge-daemon、详细 `/ready` 与独立迁移任务、留存策略调度与审计、SSE 会话生命周期、完整浏览器 UI 冒烟与全量回归 |
| 合并/推送 | 已合并到 `main` 并推送 `origin/main`（`a308038`）；未创建 PR |

## 7. 本地环境状态

- Docker Compose 基础依赖已启动：`edgepilot-postgres-1`（宿主机 `5433`）、`edgepilot-redis-1`（`6379`）
- 测试库 `edgepilot_test` 已创建
- 临时验证库 `edgepilot_p0_real` 已删除
- RAG 服务（`8010`）和验证 API（`8000`）已停止
- 主目录 `E:\EdgePilot\backend\.env` 存在并含本地 DeepSeek Key；工作树未复制 `.env`，运行真实服务需显式注入环境变量
- `F:\Anaconda_env\langchain_env` 被安装了 RAG/测试依赖并调整过版本（`fastapi`、`uvicorn`、`scipy`、`accelerate`、`peft`、`sentencepiece`、`datasets`、`numpy`、`pandas`、`pyarrow`、`huggingface-hub` 等），存在共享环境漂移；后续建议建专用 `edgepilot-rag` 环境

## 8. 其他 AI 的恢复/阅读入口

1. 先读本文件，再读：
   - `docs/specs/2026-12-29-edgepilot-improvement-spec.md`：整体改进规格与后续 PR 计划
   - `docs/plans/2026-12-30-edgepilot-phase0-implementation-plan.md`：Phase 0 12 个任务的原始实施计划
   - `docs/knowledge-demo.md`：如何启动本地混合栈、演示步骤和 CPU 基线
2. 查看实现提交：`git -C E:/EdgePilot-phase0 log --oneline b754cb8..HEAD`
3. 查看任务证据：`E:/EdgePilot-phase0/.superpowers/sdd/2026-12-30-edgepilot-phase0-implementation-plan/progress.md` 及 `task-1-report.md` 到 `task-12-report.md`
4. 下一步建议：
   - 优先做浏览器 UI 冒烟并保存截图/录屏；
   - 运行完整后端回归，确认 Phase 1 合并后全量通过；
   - 评估 CPU 检索 20–29 秒是否满足演示要求；
   - 按 SPEC 后续项推进多 Key 轮换、持久化 DLQ、跨进程锁、就绪检查、留存调度等。

## 9. RAG 性能优化（2026-12-30）

- 新增优化运行时：`rag-service/app/onnx_runtime.py`、`rag-service/scripts/export_onnx.py`、`backend/scripts/benchmark_rag.py`。
- 默认路径改为 ONNX INT8 embedding（1024 维，bge-large-zh-v1.5，余弦一致性 0.986）+ fast 融合重排（`RAG_RERANK_MODE=fast`），神经交叉重排保留为 `neural` quality 模式。
- 实测（13 文档 / 24 分块，固定 5 问题）：
  - 冷检索 P95 30,585 ms → 134 ms（约 227 倍）；热缓存 P95 18 ms；
  - RAG 进程 RSS 3452 MB → 421–425 MB（下降约 87.7%）；
  - 8 并发吞吐 20 QPS（冷无缓存）/ 118.4 QPS（热），基线 1 并发 0.05 QPS；
  - 固定问题 Top-1 4/5 → 5/5。
- 后端 RAG 定向测试 46 passed；rag-service 测试 4 passed。详细数据、命令、回退与未覆盖边界见 `docs/rag-performance.md`。
- 说明：优化改动尚未提交 git；ONNX 模型产物位于 `rag-service/models/`（已 gitignore），ONNX Runtime 依赖位于 `var/rag-deps/`（已 gitignore）。
