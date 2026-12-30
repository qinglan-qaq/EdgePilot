# EdgePilot 改进与完善规格说明（SPEC）

> 状态：设计规格已确认（2026-12-30）；任务级实施计划见 `docs/plans/2026-12-30-edgepilot-phase0-implementation-plan.md`  
> 计划基线：`E:\EdgePilot`，`main @ b754cb8`（工作区有未提交的 README 修改、评审文档和 `.worktrees/`）  
> 参考文档：`docs/edgepilot-project-guide.md`、`docs/reviews/2026-12-08-edgepilot-full-project-review.md`、`docs/reviews/2026-11-26-vision-review.md`、`README.md`、`docs/architecture.md`  
> 生成日期：2026-12-29  
> 最后修订：2026-12-30，确定第一阶段演示闭环优先，补充本地 CPU RAG、DeepSeek、模型配置、受控语料和双展示路径设计；同日根据代码映射修正模型配置页和 Agent 展示实现落点

## 0. 变更总览

这次改进把一个可以演示的双平面系统推进到可以受控上线、持续运营，再逐步扩展成多租户和可规模化的平台。计划分五层：先跑通第一阶段知识库演示闭环，再处理安全和数据正确性，再补可靠性和一致性，再接通真实 AI 能力与运维闭环，最后把产品化新需求单独立项。

**当前优先级已确认（2026-12-30）**：第一阶段采用演示闭环优先，先完成本地 DeepSeek 真实调用、本地 CPU embedding/rerank、知识库上传与检索分数展示、专用问答页面和 Agent/Playground 双路径，再进入安全和可靠性批次。

### 0.1 落地顺序与 PR 依赖图

> 说明：阶段 0 的 P0-A 到 P0-G 是当前已确认的第一优先执行序列，详见 0.4；下方 PR 图是阶段 0 演示闭环完成后的后续主链。P0-B、P0-C、P0-D 会先行完成 PR-01、PR-02、PR-11 的演示最小切片，后续 PR 继续完成硬化和剩余范围。

```text
阶段 0（先执行，见 0.4）
P0-A → P0-B → P0-C / P0-D → P0-E / P0-F → P0-G

阶段 0 完成后的后续主链
主干 trunk
├── PR-01  LLM Key 来源绑定与模型配置安全            （独立）
├── PR-02  全链路租户模型配置接通                    （依赖 PR-01）
├── PR-03  安全默认值与部署暴露面收紧                （独立）
├── PR-04  观测数据治理与保留任务                    （独立）
├── PR-05  edge-agent Outbox 确认与重试预算          （独立）
├── PR-06  后端 MQTT 手动确认与数据库幂等            （依赖 PR-05 做端到端实机验证）
├── PR-07  工作流租约令牌与 stale 重试上限           （独立）
├── PR-08  Vision 任务领取、CAS 与派发恢复            （独立）
├── PR-09  OmniHarness 回放完整性与工具幂等租约       （独立）
├── PR-10  OmniHarness 工作区一致性与跨进程锁          （依赖 PR-09 的 OmniHarness 回归基线）
├── PR-11  RAG 真实 Provider、维度契约与重建索引       （独立）
├── PR-12  观测采集器指标、乱序合并与持久化降级        （依赖 PR-04）
├── PR-13  健康检查、迁移任务与离线包完整性            （依赖 PR-03）
├── PR-14  CI 全子系统矩阵与发布前检查                 （依赖 PR-13）
└── 新需求 N-01..N-08 后续单独立项                     （见第 4 节）
```

### 0.2 每个 PR 的共同规则

- 每个 PR 只做一个可复述的变化，先写失败测试或验收脚本，再改代码。
- 数据库变更采用向前迁移，不允许在同一个 PR 里做破坏性删除；先加列或新表，再切读写，最后再清理旧字段。
- 默认保持本地 mock 和测试环境可用；安全校验在 `ENV=test` 有明确豁免时单独说明。
- 不把未验证的真实模型、外部 Provider 质量或生产基础设施写成已证明；这类结论单独列为未证明。
- 真实运行界面相关修改需要提供操作截图、请求响应或日志证据，不能只凭单元测试宣称完成。
- 性能验收：涉及热路径的 PR 必须记录改动前基线、探针、失败阈值；不涉及热路径的 PR 在 checkbox 中明确写 `perf: n/a` 并说明原因。

### 0.3 执行批次

| 批次 | PR | 目标 |
|---|---|---|
| **阶段 0：演示闭环优先（已确认，先执行）** | **P0-A 到 P0-G** | **本地 DeepSeek + 本地 CPU RAG + 知识库上传/检索分数/引用/问答 + 双展示路径** |
| 后续批次 A：P0 安全止血 | PR-01、PR-02、PR-03、PR-04 | 密钥不泄露、默认配置安全、观测数据可控 |
| 后续批次 B：P0 数据正确性 | PR-05、PR-06、PR-07、PR-08 | 消息不静默丢、节点不重复写、视觉不重复派发 |
| 后续批次 C：P1 一致性与回放 | PR-09、PR-10 | OmniHarness 回放可信、工作区写入一致 |
| 后续批次 D：P1 能力与运维 | PR-11、PR-12、PR-13、PR-14 | RAG 完整硬化、观测可运营、健康检查和 CI 闭环 |
| 后续批次 E：产品演进 | N-01 到 N-09 | 单独立项，不在本计划默认执行范围内 |

### 0.4 第一阶段：演示闭环详细设计（2026-12-30 补充）

#### 目标与最终展示画面

第一阶段先完成一条稳定、可演示的本地 RAG + DeepSeek 闭环：

1. 在知识库页面上传或加载受控中文演示文档；
2. 后端解析、分块，调用本地 CPU embedding 模型写入 PostgreSQL；
3. 检索同时执行 PostgreSQL 全文、trigram 和向量检索；
4. 展示每路原始结果、各路分数、RRF 融合分数和 rerank 分数；
5. 用 DeepSeek `deepseek-flash` 基于检索结果生成回答，并列出引用来源和片段；
6. 同一套检索能力接入 Agent/Playground，配置 `knowledge-qa` 知识库问答 Agent；
7. 模型配置页支持配置 DeepSeek、加密保存 Key、测试连接，列表中只显示是否已配置 Key；
8. 第一轮验收同时覆盖专用知识库问答页面和 Agent/Playground 两种展示方式。

#### 运行形态与组件

- **本地混合开发栈**：Docker Compose 启动 PostgreSQL、Redis、RabbitMQ、Mosquitto；API、Worker、Beat 使用本机 `edgepilot` conda 环境；Web 使用 Vite 开发服务器；本地 RAG 服务作为独立 HTTP 服务运行，使用 CPU 和本地模型缓存。
- **模型组合**：
  - embedding：`BAAI/bge-large-zh-v1.5`，1024 维，BertModel，本地缓存位于 `E:\huggingface_cache\hub\models--BAAI--bge-large-zh-v1.5`；
  - rerank：`BAAI/bge-reranker-large`，XLM-RoBERTa，本地缓存位于 `E:\huggingface_cache\hub\models--BAAI--bge-reranker-large`；
  - 备选：`BAAI/bge-m3`，1024 维，多语言更强但模型更大、CPU 更慢；
  - 模型从 `E:\huggingface_cache` 加载，`HF_HOME=E:\huggingface_cache`，离线运行优先使用本地缓存；
  - 第一轮演示可先用已安装 `FlagEmbedding`/`sentence-transformers` 的 `F:\Anaconda_env\langchain_env` 运行 RAG 服务，同时提供依赖清单，后续再抽成专用 `edgepilot-rag` CPU 环境。
- **DeepSeek**：
  - 模型 `deepseek-flash`（由 DeepSeek-V4.1-Flash-1214 提供服务，旧名 `deepseek-v4-flash` 也可接受）；
  - Base URL `https://api.deepseek.com`；
  - 默认关闭思考模式，使用结构化 JSON 输出（需要时可由模型配置开启思考模式并提高 token 预算）；
  - 租户模型配置优先，未配置时回退到 `backend/.env` 的平台默认配置；
  - `backend/.env` 已配置 `LLM_MODE=real` 和本地生成过的 `JWT_SECRET`/`SECRET_ENCRYPTION_KEY`；测试环境必须强制 `LLM_MODE=mock` 并屏蔽真实 Key，避免误调用外部模型。

#### 数据流与接口

**RAG 服务（独立 HTTP 服务，建议目录 `rag-service/`）**：

- `GET /health`：返回服务状态、模型名、加载设备和 CUDA 是否可用；
- `POST /v1/embed`：输入文本数组，返回 1024 维向量、模型名和耗时；
- `POST /v1/rerank`：输入 query 和候选文本，返回每条候选的 rerank 分数、排序和耗时；
- 失败时返回结构化错误，不返回零向量或假分数；
- 接口超时、批量大小、最大候选数可配置；CPU 路径为默认。

**后端**：

- 上传文档时生成 embedding 并写入 `knowledge_chunks`，记录 `embedding_model` 和维度；
- 检索响应保留每一路原始结果和分数，在 RRF 融合后调用 rerank，再返回最终排序；
- 新增 `POST /api/v1/knowledge/ask`：检索 → 拼接检索上下文 → 调用 DeepSeek 生成回答 → 返回回答、引用片段、检索原始结果和分数；
- 保持现有 `/api/v1/knowledge/search` 兼容，并补充原始结果和 rerank 字段；
- 模型配置解析优先使用当前租户配置，无租户配置时按平台默认配置调用。

**前端**：

- 知识库页面支持上传、文档列表、检索和详情展示；
- 检索结果展示来源、片段、全文分数、trigram 分数、向量分数、RRF 分数和 rerank 分数；
- 增加问答区域，展示 DeepSeek 回答和对应引用；
- 模型配置页面新增独立视图和路由，不复用现有 `web/src/views/observability/Models.vue`（该页面是只读的模型分析页）；新页面支持 DeepSeek 的 provider、base_url、model_name、API Key、测试连接和是否已配置 Key 标记；
- Agent 展示路径在 `web/src/views/Agents.vue` 增加知识库问答 Agent 试跑面板（现有 Playground 是 Prompt 模板试跑，不支持 Agent 和工具调用）；后端为 `knowledge` 类型增加确定性检索注入路径，先执行 `search_knowledge_base` 再调用 LLM，并在响应中返回 `tool_calls` 和 `retrieval` 证据；通用 LLM tool-calling 循环留待后续 Agent 改造。

#### 受控演示资料

由本次实施准备 6 到 8 篇中文演示文档和 3 到 5 个固定测试问题，主题包括：

- 设备日常巡检规范；
- 告警分级与处置流程；
- 设备高温或振动故障排查；
- 安全操作与紧急停机；
- 交接班和巡检记录要求；
- 备件与维护管理；
- 视觉事件处置规范。

每个问题配预期命中的文档和片段，便于重复验证检索稳定性和引用准确性。

#### 第一阶段实施切片与依赖关系

```text
P0-A 基线准备与测试隔离
  └── P0-B 本地 CPU RAG HTTP 服务
        ├── P0-C 后端 RAG 接入与受控语料索引
        └── P0-D DeepSeek 配置与模型配置页
              ├── P0-E 专用知识库问答接口与页面
              └── P0-F Agent/Playground 接入
                    └── P0-G 演示验收与固定问题集
```

**P0-A：基线准备与测试隔离**

- [ ] **依赖**：无，先执行。
- [ ] **修改文件**：`backend/tests/conftest.py`、相关测试配置与运行文档。
- [ ] **内容**：确认 `edgepilot` conda 环境依赖；测试环境强制 `LLM_MODE=mock` 并屏蔽真实 `DEEPSEEK_API_KEY`；记录当前后端测试基线；确认本地 Docker 基础依赖启动方式。
- [ ] **结果**：测试不会误调用 DeepSeek 或产生费用；本地混合开发栈可按文档启动。
- [ ] **验证**：运行后端现有测试子集并记录结果；确认真实 Key 只在显式运行配置中生效。

**P0-B：本地 CPU RAG HTTP 服务**

- [ ] **依赖**：P0-A。
- [ ] **修改文件**：新增 `rag-service/`（服务入口、embedding/rerank 模型封装、依赖清单、测试），必要时补充本地启动文档。
- [ ] **内容**：使用 `E:\huggingface_cache` 缓存加载 `BAAI/bge-large-zh-v1.5` 和 `BAAI/bge-reranker-large`；实现 `/health`、`/v1/embed`、`/v1/rerank`；CPU 默认，设置超时、批量和错误结构；不返回伪造分数。
- [ ] **结果**：服务启动后 `/health` 显示模型名和 `device=cpu`；单条和批量文本返回真实 1024 维向量；rerank 返回真实分数和排序。
- [ ] **验证**：最小 smoke 脚本加载模型并记录模型启动耗时、单条 embedding 耗时、单次 rerank 耗时和内存占用；异常输入返回结构化错误。

**P0-C：后端 RAG 接入与受控语料索引**

- [ ] **依赖**：P0-B。
- [ ] **修改文件**：`backend/app/rag/embedding.py`、`reranking.py`、`retriever.py`、`service.py`、`backend/app/core/config.py`、`backend/.env.example`、必要迁移、`backend/tests/`。
- [ ] **内容**：实现 HTTP provider 客户端；上传文档时生成并写入真实 embedding；检索启用全文、trigram、向量三腿和 RRF；调用 rerank；保留各腿原始分数和 rerank 分数；记录 embedding 模型和维度；保持无 provider 时兼容降级。
- [ ] **结果**：`/api/v1/knowledge/search` 返回真实向量分数、各腿结果、RRF 分数和 rerank 排序；受控演示文档可完整入库并被检索命中。
- [ ] **验证**：单元测试和集成测试；用固定问题验证预期文档命中；记录 CPU 检索耗时和入库耗时。

**P0-D：DeepSeek 配置与模型配置页闭环**

- [ ] **依赖**：P0-A（与 P0-C 可并行）。
- [ ] **修改文件**：`backend/app/agents/llm.py`、`backend/app/services/model_service.py`、`backend/app/api/v1/models.py`、`backend/app/schemas/model.py`、`web/src/views/observability/ModelConfigs.vue`（新增）、`web/src/api/models.ts`（新增）、`web/src/router/index.ts`、`web/src/views/observability/ObservabilityLayout.vue`、相关测试。
- [ ] **内容**：支持 `provider=deepseek`、`base_url=https://api.deepseek.com`、`model_name=deepseek-flash`；Key 与 endpoint 同源，禁止租户配置回退平台 Key；Key 加密保存且响应不返回明文；测试连接发最小请求；默认关闭思考模式，结构化输出；租户配置优先、无配置回退 `.env` 平台默认。
- [ ] **结果**：模型配置页可创建、编辑、测试 DeepSeek 配置并显示“已配置 Key”；DeepSeek 真实请求成功返回 `OK`/JSON；非法或缺失 Key 返回清晰错误。
- [ ] **验证**：模型配置 API 和单测；页面截图记录保存、重新加载、测试连接成功和失败场景；真实请求只由显式配置触发。

**P0-E：专用知识库问答接口与页面**

- [ ] **依赖**：P0-C、P0-D。
- [ ] **修改文件**：`backend/app/api/v1/knowledge.py`、相关服务/Schema、`web/src/views/Knowledge.vue`、前端 API 封装、测试。
- [ ] **内容**：新增 `POST /api/v1/knowledge/ask`，按“检索 → 上下文拼接 → DeepSeek 回答 → 引用”返回；页面展示原始检索结果、各腿分数、RRF/rerank 分数、最终回答和引用来源。
- [ ] **结果**：用户在知识库页面可以输入固定问题并看到完整检索证据和 AI 回答；重复问题结果稳定。
- [ ] **验证**：接口单测/集成测试；页面操作截图或录屏；固定问题集的预期命中检查。

**P0-F：Agent/Playground 接入**

- [ ] **依赖**：P0-C、P0-D。
- [ ] **修改文件**：`backend/app/schemas/agent.py`、`backend/app/agents/schemas.py`、`backend/app/agents/registry.py`、`backend/app/api/v1/agents.py`、`backend/app/services/knowledge_service.py`、Agent 种子脚本、`web/src/views/Agents.vue`、`web/src/api/platform.ts`、相关测试。
- [ ] **内容**：新增或注册 `knowledge-qa` Agent（`agent_type="knowledge"`），绑定 `search_knowledge_base` 工具，使用当前租户模型配置或平台默认配置；后端试跑采用“先显式执行知识库检索 → 把片段作为证据注入 → 调用 LLM 生成答案”的确定性路径，返回工具调用记录、原始检索结果与分数；`Agents.vue` 增加试跑面板展示答案、引用和检索证据。`Playground.vue` 仍是 Prompt 试跑，不在第一阶段强行改成 Agent 界面。
- [ ] **结果**：在 Agent 试跑页面中提问时可观察 `search_knowledge_base` 工具调用、返回片段/分数和模型回答；同一套检索能力与专用问答接口一致。
- [ ] **验证**：试跑接口和页面演示；确认工具返回的数据与知识库问答接口一致；记录几组问答示例。

**P0-G：演示验收与固定问题集**

- [ ] **依赖**：P0-E、P0-F。
- [ ] **修改文件**：`backend/demo/fixtures/` 或种子脚本、演示说明文档（更新 `docs/edgepilot-project-guide.md` 或新增演示记录）。
- [ ] **内容**：落地 6–8 篇受控中文演示文档和 3–5 个固定测试问题及预期命中；整理 CPU 性能基线（模型启动、embedding、rerank、检索、问答耗时）；编写本地启动和演示步骤。
- [ ] **结果**：按文档从干净本地环境可启动混合栈，完成上传 → 检索证据展示 → DeepSeek 回答 → Agent/Playground 展示的全流程。
- [ ] **验证**：重复执行固定问题集；核对引用来源与预期一致；记录 CPU 耗时和内存；确认测试环境不会调用真实模型。

**与后续 PR 的关系**：P0-B、P0-C、P0-D 包含 PR-01、PR-02、PR-11 的演示最小切片；后续完整 PR 继续完成密钥轮换、完整审计、全调用路径模型配置、维度迁移、reindex、异常降级、测试覆盖和文档硬化，执行后续 PR 时必须先核对 Phase 0 已完成项，避免重复实现。

**第一阶段暂不做**：多租户 RLS、消息队列可靠性改造、Vision/OmniHarness 深度修复、完整 CI 矩阵和新需求 N-01 到 N-09。这些留在后续批次。

---

## 1. 对现有建议的详细展开

这一节对应 `docs/edgepilot-project-guide.md` 第 7 节和 2026-12-08 全项目审查报告第 10、11 节。

### 1.1 P0-1 大模型 Key 来源绑定与模型配置安全

**现状**：`backend/app/agents/llm.py` 在解析模型配置时，按显式 Key、`model_config.api_key_enc`、环境变量 `DEEPSEEK_API_KEY` 的顺序回退；`base_url` 可以来自租户的 `model_config`。当模型配置没有 Key 或解密失败时，会把平台全局 Key 发往租户自定义地址。模型配置 CRUD 缺少严重度较高的校验、清除语义、连通性测试和审计；密钥轮换只支持单个 Fernet Key。

**详细问题**：

- Key 与端点不是同一来源，存在把平台密钥暴露给租户自定义地址的路径。
- 解密失败被静默降级到环境变量，掩盖密钥损坏和轮换问题。
- 模型配置更新时，空字符串会加密空串，`null` 不会清除旧密文。
- `model_type`、`provider`、`status` 缺少枚举校验，`AgentService` 对 `model_config_id` 缺少同租户存在性校验。
- 模型配置的创建、更新、测试连接没有审计，真实连通性测试未实现。
- 观测脱敏正则只覆盖部分密钥前缀和 URL 模式。

**修改动作**：

1. 带 `model_config` 时，Key、`base_url`、模型名、provider 必须来自同一份配置，禁止回退环境变量 Key；解密失败返回结构化错误 `api_key_decrypt_failed` 并记录告警。
2. 显式平台 Key 只允许搭配平台受信 `base_url` 白名单；禁止在 URL 中携带凭据和不受支持的协议。
3. 模型配置 CRUD 明确“不修改 / 清空 / 轮换”三种更新语义，响应只返回 `has_api_key` 布尔标记，不返回明密文。
4. 增加模型配置变更审计，记录操作者、模型、动作、是否轮换 Key，不记录明文或密文。
5. 真实 `test_connection` 发起最小请求并返回脱敏错误；增加多 Key 密钥环和重加密脚本的接口预留。
6. 扩展观测脱敏规则，覆盖 `sk-ant-` 等前缀、JWT、URL 用户密码、自由文本邮箱。

**验收标准**：

- 租户创建自定义 `base_url` 且不填 Key 的模型配置后，调用模型返回 `missing_api_key` 或明确拒绝，永远不会向该地址发送平台 Key。
- 模型配置解密损坏后返回明确错误，不静默回退。
- 创建/轮换/清空 Key 的行为有单测和接口实测，审计表出现对应记录且不包含密钥内容。
- 新增/修改的测试全部通过，管理接口权限矩阵不变。

### 1.2 P0-2 消息确认、去重与重试上限

**现状**：edge-agent 的 `Outbox.ack` 在 MQTT 客户端 `publish` 返回 `rc=0` 后立即删除本地记录，没有等待 QoS1 PUBACK；后端 paho 自动 ACK 后只把消息放入有界队列，队列满会丢弃；Redis 去重先于数据库事务写入，业务提交失败后重投会被误判为重复；工作流 stale 重投没有次数上限，租约缺少 fencing；视觉轮询多实例没有领取标记；同步 daemon 的 `resendExpired` 没有最大 attempts。

**详细问题**：

- 生产者、Broker、消费者三方的确认点没有形成清晰的交付契约。
- 队列满、进程崩溃、数据库回滚都会导致“双方都以为成功，但消息已经丢了”。
- 去重和业务持久化不在同一个事务边界，无法同时保证不丢和不重。
- 重试没有预算和死信，毒消息会长期占用资源。

**修改动作**：

1. 写一张交付语义表，覆盖 edge 上行、后端 MQTT 消费、工作流节点、视觉任务、端云同步五条链路，明确确认点、幂等键、顺序要求、最大重试和死信策略。
2. edge outbox 增加 `in_flight` 状态，用 `on_publish` 回调匹配 mid 后再删除；重连补发移出 paho 回调线程；增加容量、TTL、逐条退避和最大 attempts，超限进入死信或隔离表。
3. 后端 MQTT 启用 manual ACK，业务数据、幂等记录和已处理消息表放在同一事务，提交成功后 ACK；Redis 只做快速路径，数据库唯一约束做最终兜底；Redis 故障时非幂等消息 fail-closed 或走共享持久表。
4. 多实例消费使用 MQTT 共享订阅或单活消费者；`status` 消息增加时间戳/版本条件更新。
5. 工作流 stale 回收增加 `stale_requeue_count`、最大重试和 `failed(stale_exceeded)`；节点租约加令牌或 epoch，心跳续租和结果写入都校验令牌。
6. 视觉任务增加领取标记和状态 CAS，`dispatch_attempts` 在创建任务前不提交不可重试状态，允许有限次补派发。
7. 同步 daemon 增加最大 attempts、指数退避加抖动、隔离区和手动重放工具。

**验收标准**：

- 模拟 Broker 未确认时杀进程，重启后消息仍能重发且最终只产生一条业务记录。
- 模拟数据库事务失败、Redis 已有去重标记，重投仍能成功处理。
- 毒消息达到最大重试后进入死信，不阻塞后续消息。
- 旧 Worker 在租约被接管后写入结果被条件更新拒绝。
- 新增单元测试和 broker 集成场景通过；消息延迟不超过批准基线的约定阈值。

### 1.3 P0-3 安全默认值与部署暴露面

**现状**：`VISION_SERVICE_TOKEN` 为空时 vision-service 关闭鉴权；Compose 使用 `${VISION_SERVICE_TOKEN:-}` 会注入空值；Mosquitto 配置 `allow_anonymous true` 且暴露 1883；`/metrics` 无鉴权；部分数据库、Redis、RabbitMQ 和管理端口发布到宿主机；离线包直接复制 `docker` 目录，可能把本地 `.env` 带入包内；`/health` 返回内部目录路径。

**修改动作**：

1. 非 test 环境要求 `VISION_SERVICE_TOKEN` 必填，缺失时服务启动失败；Compose 使用 `${VISION_SERVICE_TOKEN:?}`；本地开发用显式 dev overlay 或环境标记豁免。
2. Mosquitto 默认关闭匿名，配置密码文件和 ACL；后端启用 MQTT 时要求凭据。
3. 数据库、Redis、RabbitMQ、Grafana 等口令改为必填环境变量；管理端口和数据库端口只绑定回环或内部网络，默认不发布到宿主机。
4. `/metrics` 增加内部 token 或 admin Bearer；让 `metrics_enabled` 配置真正生效；Prometheus 配置认证抓取。
5. `/health` 只返回 alive 和必要状态，不暴露内部路径；就绪检查放到独立 readiness 接口。
6. 离线包改为白名单复制 Compose、配置模板和脚本，禁止复制 `.env`，并记录校验和。

**验收标准**：

- 空 Vision Token 下非 test 服务拒绝启动；本地 dev 模式按文档明确启动成功。
- 匿名 MQTT 发布被拒绝；未带认证的 `/metrics` 返回 401 或 404。
- Compose 缺少必填秘密变量时配置阶段失败；默认端口不对外暴露。
- 离线包目录中没有 `.env`，包含完整白名单校验。

### 1.4 P0-4 观测数据治理与敏感信息保护

**现状**：`OBS_ENABLED` 默认关闭；FULL 采集模式没有管理员门禁和查看审计；viewer 可以读取完整输入输出；`METADATA` 只清空正文，不处理保留字段里的 Key、手机号等；保留脚本默认存储目录与容器视觉目录不一致，没有定时调度和执行审计；SSE 补发与订阅之间可能漏事件，流期间占用数据库会话；前端未消费 SSE，代码与文档口径不一致。

**修改动作**：

1. FULL 模式要求显式开关、非 dev 约束和 admin 或 operator 权限；查看 FULL trace 和事件流写入审计。
2. `METADATA` 模式对保留字段也执行键名脱敏；扩展文本脱敏规则；保留 `token` 计数豁免。
3. 保存 trace 的采集模式，读侧按权限返回完整或脱敏内容。
4. 保留脚本默认目录改为 `vision_storage_root`，接入 Beat 或外部定时任务，写执行审计和指标；补齐设置视图中的保留规则表。
5. SSE 改为先订阅再按序号补发历史事件，释放数据库会话，增加断开检查和租户前缀；明确前端是接入 SSE 还是继续使用轮询，并同步文档。

**验收标准**：

- FULL 模式非授权用户访问 trace 详情或流返回 403；授权访问产生审计记录。
- METADATA 模式下数据库中的输入输出不包含敏感字段原文。
- 保留任务按正确视觉目录执行，dry-run 不写库，execute 有审计和结果摘要。
- SSE 测试覆盖订阅与补发竞态、断开清理和漏事件场景；文档与前端行为一致。

### 1.5 P1-1 真正启用 RAG 的向量检索和重排

**现状**：`get_embedding_provider` 和 `get_reranker_provider` 恒返回空实现；`knowledge_chunks.embedding` 为 NULL；检索实际只有 FTS 和 trigram；`Vector(1024)` 和 1024 维硬编码；检索不按 embedding 模型过滤；重复上传短路不会为旧文档回填；没有 provider 超时和重试；唯一约束不包含 `tenant_id`。

**修改动作**：

1. 增加 embedding/reranker 配置或按租户读取 `model_configs` 的能力，实现真实 provider 适配，统一超时、重试、批量和取消。
2. 明确维度契约：固定维度时启动拒绝不匹配配置；可变维度时迁移并以 `(tenant_id, doc_id, chunk_no)` 约束和模型元数据过滤旧向量。
3. 增加 `reindex` 脚本或任务，支持 dry-run、execute、断点续跑、幂等更新和失败重试。
4. 入库向量失败时明确选择“写 NULL 并标记降级”或“上传失败回滚”，不允许半成功状态。
5. rerank 限制候选数和文本截断长度；检索记录补充延迟和失败指标；补中文检索评测。

**验收标准**：

- 无 provider 时行为与现在一致并返回降级标记；配置 provider 后真实写入向量并能使用向量腿。
- 不同模型和维度的向量不会混算；旧文档可以通过 reindex 补齐。
- provider 超时或异常时按明确语义降级或失败，测试有覆盖率。
- RAG 单元、集成和中文样例评估通过。

### 1.6 P1-2 多 Agent 与跨系统链路接通

**现状**：Supervisor 只在 Agent 试跑接口中调用，工作流 Agent 节点不会走 Supervisor；`harness_task` 把 `WAITING_APPROVAL` 当作节点失败，控制面审批接口未接通；MQTT 边缘事件只入库不触发工作流；前端轮询未用 SSE；对话/工具审批流程需要进一步统一。

**修改动作**：

1. 新增产品决策：工作流 Agent 节点是否允许 `supervisor` 类型，若是则提供配置、预算、事件和失败语义。
2. 打通 `harness_task` 的挂起审批：可选节点等待、记录 `harness_run_id`、审批后恢复或按配置失败，并补测试。
3. 设计边缘事件触发工作流：明确触发条件、幂等键、租户映射和死信，不默认打开，需开关和配置。
4. 评估前端接入 SSE 或正式将轮询写为产品约束；统一审批和运行状态刷新。

**验收标准**：

- 每个开关开启时有端到端测试，关闭时保持现有行为。
- 审批挂起的 Harness 运行不会误判节点失败，恢复路径可追踪。
- 事件触发有幂等验证，重复消息只产生一次运行。

### 1.7 P1-3 过载控制、回放完整性与运维闭环

**现状**：观测采集器丢弃计数仅在进程内，批量重试可能重复写子表，`trace.close` 和 `trace.start` 乱序会留下永久 running；OmniHarness 回放不校验 dropped spans、commit、文件摘要，允许 live 模型与确定性 mock 混用，`SANDBOX_LIVE` 不对控制面开放，工具幂等 claim 进程崩溃后永久 running；健康检查只探活，迁移手工，离线包缺视觉镜像和权重，CI 只跑后端。

**修改动作**：

1. 观测采集器导出队列深度、丢弃和写失败指标；子表增加幂等键或唯一约束；trace/span 合并逻辑兼容乱序；降级状态支持跨实例共享。
2. 回放前校验 manifest 版本、dropped spans、初始和最终 commit、trace 文件摘要和 workspace 归属；拒绝 live 模型与确定性 mock 组合；live replay 使用跨进程锁和唯一 worktree；工具 claim 增加 owner token 和过期接管。
3. readiness 检查数据库、Redis、RabbitMQ、MQTT 和模型状态；迁移改独立任务；离线包纳入视觉镜像和权重并修复保留步骤路径。
4. CI 增加 vision-service、edge-agent、web、OmniHarness、Go、Compose 配置和离线包 dry-run。

**验收标准**：

- 观测队列满和写入失败有 Prometheus 指标；乱序 close/start 测试通过。
- 回放拒绝不完整 trace 和篡改摘要；多进程同 trace 回放不互删 worktree。
- readiness 在依赖不可用时返回失败；离线包在白名单检查下完整且不含 `.env`。
- CI 所有 job 对当前主干通过，新增测试纳入门禁。

### 1.8 P2 长期可维护性和扩展性

**现状**：部分文件过大、前端缺少懒加载和 lint、运维文档与实现有漂移、OmniHarness 单机假设和网络白名单未实现、没有数据库 RLS、RTSP 只探测不推理、下行命令未注册处理器。

**修改动作**：

- 拆分过大的 `workflow/engine.py`、`api/v1/vision.py` 和 Agent 主文件；前端加路由懒加载、lint/format 和守卫测试；清理死代码和过时配置；把多租户隔离下沉到数据库 RLS；按需评估 Kubernetes、GPU、分布式 OmniHarness 和真实设备协议。这些不放进入本批执行，进入第 4 节新需求或后续架构项目。

---

## 2. PR 详细执行计划

### PR-01：LLM Key 来源绑定与模型配置安全

- [ ] **依赖**：无，独立分支；在阶段 0 完成后的后续批次中最先落地（阶段 0 的 P0-D 已先行完成演示所需的 Key 与模型配置最小闭环）。
- [ ] **修改文件**：`backend/app/agents/llm.py`、`backend/app/services/model_service.py`、`backend/app/api/v1/models.py`、`backend/app/schemas/model.py`、`backend/app/core/crypto.py`、`backend/app/observability/redaction.py`、相关测试。
- [ ] **变更内容**：
  - 禁止 `model_config` 场景下回退环境变量 Key；禁止把平台 Key 发往租户自定义 `base_url`。
  - 解密失败返回 `api_key_decrypt_failed`，模型配置 CRUD 校验枚举、清空/保留语义、`has_api_key` 标记。
  - 增加模型配置变更审计和脱敏正则扩展；保留多 Key 轮换接口。
- [ ] **可见结果**：租户创建的自定义模型配置不再诱导平台 Key 外发；配置损坏有明确错误；敏感操作可在审计表追溯。
- [ ] **验证**：
  - [ ] 单元：`cd E:/EdgePilot/backend && python -m pytest tests/unit/agents/test_llm_client.py tests/integration/services/test_model_service.py tests/unit/test_secret_policy.py tests/unit/observability/test_redaction.py -q`
  - [ ] 实机：启动 API 后创建租户模型配置，分别测试无 Key、损坏密文、轮换 Key 三种场景，断言响应和审计记录符合预期。
  - [ ] 性能：n/a（配置解析和鉴权路径不涉及批处理；记录 100 次模型解析 p95 作为基线，若超过基线 20% 需复测）。
- [ ] **风险与回滚**：默认拒绝某些历史模型配置时，回滚为旧配置读取行为并保留安全告警；通过环境开关控制是否要求租户配置自带 Key。
- [ ] **与 Phase 0 的边界**：P0-D 先交付 DeepSeek 配置、租户优先/平台回退、Key 加密保存和测试连接的最小展示闭环；本 PR 继续完成安全硬约束、解密错误码、完整 CRUD 语义、审计与轮换。

### PR-02：全链路租户模型配置接通

- [ ] **依赖**：PR-01（阶段 0 的 P0-D/P0-F 已先行完成知识库问答和 `knowledge-qa` Agent 的演示路径）。
- [ ] **修改文件**：`backend/app/api/v1/agents.py`、`backend/app/agents/supervisor.py`、`backend/app/workflow/engine.py`、`backend/app/services/vision_agent_service.py`、`backend/app/observability/api/prompts.py`、`backend/app/services/agent_service.py`、相关测试。
- [ ] **变更内容**：
  - 抽出按当前租户解析模型配置的公共路径；工作流 Agent、Supervisor、视觉 Agent、Agent 试跑和 Playground 统一使用。
  - `AgentService` 校验 `model_config_id` 存在且属于同租户；无配置时明确使用平台托管模式。
  - 在 Agent 运行记录和观测中记录模型配置来源，支持成本归属。
- [ ] **可见结果**：租户在数据库中配置的模型、地址和 Key 在真实 Agent 路径生效；跨租户配置被拒绝；平台和租户 Key 的来源可区分。
- [ ] **验证**：
  - [ ] 单元：新增租户模型解析、跨租户拒绝、Supervisor/工作流/视觉路径模型配置传递测试。
  - [ ] 实机：用测试 provider 启动一个工作流 Agent 节点和一次 Supervisor 试跑，验证请求发往配置地址、使用对应模型和记录来源。
  - [ ] 性能：模型配置解析加缓存后，单次解析 p95 不超过基线的 1.2 倍；如不满足先修缓存。
- [ ] **风险与回滚**：多租户模型配置缺失可能影响旧演示；保留平台托管默认路径并加显式标记。
- [ ] **与 Phase 0 的边界**：P0-D/P0-F 先覆盖知识库问答和 `knowledge-qa` Agent；本 PR 再覆盖工作流 Agent、Supervisor、视觉 Agent、试跑接口和 Playground 的统一解析、跨租户校验和来源记录。

### PR-03：安全默认值与部署暴露面收紧

- [ ] **依赖**：无，独立分支。
- [ ] **修改文件**：`vision-service/app/auth.py`、`vision-service/app/config.py`、`vision-service/app/main.py`、`backend/app/main.py`、`backend/app/core/config.py`、`docker/compose/docker-compose.yml`、`docker/mosquitto/mosquitto.conf`、`docker/observability/prometheus.yml`、`scripts/offline_pack.sh`、相关文档和测试。
- [ ] **变更内容**：
  - 非 test 环境强制 Vision Token；关闭匿名 MQTT；数据库、Redis、RabbitMQ、Grafana 强口令和端口收窄；`/metrics` 鉴权并让配置开关生效；`/health` 减少信息泄漏。
  - 离线包改为白名单复制并排除 `.env`。
- [ ] **可见结果**：默认部署不能裸奔访问中间件和管理接口；缺少安全配置时启动或 Compose 配置阶段失败；离线包无本地密钥。
- [ ] **验证**：
  - [ ] 单元/配置：安全配置校验和离线包脚本测试。
  - [ ] 实机：用 `.env.example` 起 Compose，空 Token/匿名 MQTT/无认证 `/metrics` 均按预期拒绝；开发 profile 按文档可用。
  - [ ] 性能：n/a；核验新增鉴权中间件对普通 API 的 p95 增加不超过 10ms，超过则回退为内部网络限制或缓存 token。
- [ ] **风险与回滚**：本地开发默认配置变化较大；提供 dev overlay 保留本地便利。

### PR-04：观测数据治理与保留任务

- [ ] **依赖**：无，独立分支。
- [ ] **修改文件**：`backend/app/observability/capture.py`、`redaction.py`、`tracer.py`、`sse.py`、`api/traces.py`、`services/trace_service.py`、`backend/app/observability/services/settings_service.py`、`scripts/retention.py`、`backend/app/services/retention_service.py`、相关测试。
- [ ] **变更内容**：
  - FULL 模式显式开关、角色门禁和查看审计；trace 保存采集模式并按权限读侧脱敏；METADATA 保留字段脱敏；扩展文本规则。
  - 保留任务使用正确视觉目录、定时调度、审计和指标；SSE 订阅/补发顺序、断连和租户频道修复；同步前端轮询或 SSE 说明。
- [ ] **可见结果**：未授权用户不能读 FULL 原文；敏感字段不落库；保留清理可执行、可审计；SSE 不再漏事件。
- [ ] **验证**：
  - [ ] 单元：`pytest tests/unit/observability tests/integration/observability/test_trace_api.py tests/integration/observability/test_sse_stream.py tests/integration/test_retention_dry_run.py -q`
  - [ ] 实机：用 viewer 和 admin 分别请求 FULL trace 和 SSE，检查状态码、脱敏结果与审计记录；执行一次 `retention.py --dry-run` 和临时库 `--execute`。
  - [ ] 性能：列出 1000 条 trace 的查询 p95 不应超过改动前 1.15 倍；SSE 连接数 100 时内存增量记录在验证报告。
- [ ] **风险与回滚**：FULL 权限变更会影响现有 viewer 页面；通过角色配置和审计白名单回退。

### PR-05：edge-agent Outbox 确认与重试预算

- [ ] **依赖**：无，独立分支。
- [ ] **修改文件**：`edge-agent/edge_agent/outbox.py`、`mqtt_client.py`、`edge_agent/config.py`、相关测试。
- [ ] **变更内容**：
  - 引入 `in_flight` 和 mid 匹配，收到确认后再删除；重连补发出回调线程；增加队列容量、TTL、最大 attempts、退避和死信/隔离表。
  - 心跳和状态消息保持原设计的非持久化行为，不变更业务语义。
- [ ] **可见结果**：进程在确认前崩溃后，重启能补发；毒消息不会永久阻塞队头；离线队列有明确上限。
- [ ] **验证**：
  - [ ] 单元：`cd E:/EdgePilot/edge-agent && python -m pytest tests -q`，新增未确认重启、毒消息、容量上限测试。
  - [ ] 实机：用 Mosquitto 和临时 SQLite 启动 edge-agent，断网写队列、恢复后按 seq 补发；在确认前杀进程验证重发。
  - [ ] 性能：1000 条积压补发时 CPU 峰值和补发完成时间记录基线；不得阻塞心跳超过 2 秒。
- [ ] **风险与回滚**：旧设备行为变化；保留配置开关可回退旧删除逻辑，但默认开启安全模式。

### PR-06：后端 MQTT 手动确认与数据库幂等

- [ ] **依赖**：PR-05（端到端实机验证需要 edge 端配合；代码分支可独立从 trunk 开）。
- [ ] **修改文件**：`backend/app/messaging/mqtt/client.py`、`handlers.py`、`dedupe.py`、`backend/app/models/`、新增迁移、相关测试。
- [ ] **变更内容**：
  - paho 手动 ACK，数据库事务提交后确认；新增已处理消息幂等表或唯一约束；Redis 降级为快速路径；共享订阅或单活消费策略。
  - `status` 增加版本或时间戳条件更新；`task_ack` 明确记录状态，不静默丢弃。
- [ ] **可见结果**：队列满、进程崩溃、Redis 故障和事务回滚不会造成静默丢消息；重复消息最多产生一次业务写入。
- [ ] **验证**：
  - [ ] 单元：`python -m pytest tests/unit/messaging tests/integration -q` 新增事务回滚重投、Redis 故障、队列满测试。
  - [ ] 实机：启动 PostgreSQL/Redis/Mosquitto 与后端，发送 QoS1 消息并在处理中杀进程，重启后验证唯一业务行。
  - [ ] 性能：记录消息处理 p95 与吞吐基线；新增事务写幂等表后 p95 增幅不超过 15%，队列深度有上限指标。
- [ ] **风险与回滚**：手动 ACK 可能增加重复消费；通过幂等表和共享订阅控制，保留开关回退自动确认。

### PR-07：工作流租约令牌与 stale 重试上限

- [ ] **依赖**：无，独立分支。
- [ ] **修改文件**：`backend/app/workflow/engine.py`、`backend/app/services/run_service.py`、`backend/app/models/`、新增迁移、Celery 任务和测试。
- [ ] **变更内容**：
  - 节点租约加 `lease_token`/epoch，心跳、成功、失败写入都带条件校验；stale 回收增加运行级重投计数、上限和终态 `stale_exceeded`；取消路径保留优先。
  - 心跳间隔和租约超时配置化并写文档。
- [ ] **可见结果**：两个 Worker 不会同时写同一节点；旧 Worker 恢复后写入被拒；poison run 不会无限重投。
- [ ] **验证**：
  - [ ] 单元：`cd backend && python -m pytest tests/unit/workflow tests/integration -q`，新增接管、旧 Worker 写入、stale 上限测试。
  - [ ] 实机：用两个 Worker 执行含慢节点的工作流，暂停/杀进程触发重投，验证最终只有一个成功结果。
  - [ ] 性能：正常节点抢占 SQL p95 增幅不超过 10%；stale 扫描耗时基线记录。
- [ ] **风险与回滚**：新增字段需要迁移；可通过旧字段兼容读取回滚；重试上限阈值配置化。

### PR-08：Vision 任务领取、CAS 与派发恢复

- [ ] **依赖**：无，独立分支。
- [ ] **修改文件**：`backend/app/services/vision_sync.py`、`vision_task_service.py`、`vision_result_service.py`、`backend/app/models/`、新增迁移、相关测试。
- [ ] **变更内容**：
  - 任务领取使用 `FOR UPDATE SKIP LOCKED` 或租约，终态写入做状态 CAS；修复 `dispatch_attempts` 在创建任务前提交导致失败后不再补派发的问题；增加有限派发重试和对账。
  - 保持单实例默认可用，多实例验证加入测试。
- [ ] **可见结果**：两个 API 实例不会重复创建远端 job 或竞争写 completed；派发失败可以恢复，不会一直等 1800 秒超时。
- [ ] **验证**：
  - [ ] 单元：新增多 poller、timeout/ingest 竞态、派发失败重试测试；`pytest tests/unit/services tests/integration -q`。
  - [ ] 实机：启动两个 API 实例上传视频，确认只有一个远端 job 和一份事件；模拟 vision-service 首次失败，验证补派发。
  - [ ] 性能：视觉对账 tick 的单次查询耗时基线；多实例重复调用率降为 0。
- [ ] **风险与回滚**：任务状态字段迁移需要兼容；保留单实例配置回退。

### PR-09：OmniHarness 回放完整性与工具幂等租约

- [ ] **依赖**：无，独立分支；先于 PR-10 落地稳定 OmniHarness 回归基线。
- [ ] **修改文件**：`OmniHarness/eval/recorder.py`、`replayer.py`、`OmniHarness/harness_control/service.py`、`OmniHarness/runtime/idempotency.py`、`state_store.py`、相关测试。
- [ ] **变更内容**：
  - 回放前校验 manifest、dropped spans、commit 和文件摘要；拒绝 live LLM 与 `DETERMINISTIC_MOCK` 组合；明确 `SANDBOX_LIVE` 支持边界。
  - live replay 使用跨进程锁和唯一 worktree；工具幂等 claim 增加 owner token、过期接管和结算条件更新。
- [ ] **可见结果**：不完整或篡改的 trace 不会被误判为通过；多进程回放不互相破坏工作区；崩溃后的工具 claim 有明确处理方式。
- [ ] **验证**：
  - [ ] 单元：`cd OmniHarness && python -m pytest -q tests/eval tests/harness_control tests/runtime`。
  - [ ] 实机：录制一个含工具调用的 run，删除 / 修改一个 span 后回放应拒绝；两个进程同时回放同一 trace 不冲突。
  - [ ] 性能：回放 100 个事件的内存峰值和耗时记录基线；校验开销不超过回放耗时的 10%。
- [ ] **风险与回滚**：严格校验会拒绝历史脏 trace；提供显式 `--allow-incomplete` 仅用于诊断并记录标记。

### PR-10：OmniHarness 工作区一致性与跨进程锁

- [ ] **依赖**：PR-09（建议合入后重新跑 OmniHarness 回归）。
- [ ] **修改文件**：`OmniHarness/workspace/engine.py`、`swarm_merge.py`、`snapshot.py`、`sync_server.py`、`OmniHarness/cmd/edge-daemon/`、相关测试。
- [ ] **变更内容**：
  - 明确单实例部署约束或引入按 workspace 的跨进程锁；`files/batch` 先校验、暂存、提交记录，失败可回滚/续跑；缓存键包含 ops 摘要，限制批次大小和超时。
  - Swarm merge 在临时 worktree 完成 merge 和验证，锁内只做 CAS ref 更新；`_atomic_write` 补父目录 fsync；同步 daemon 增加 pending 容量、TTL 和隔离区。
- [ ] **可见结果**：多进程写入不会互相覆盖；部分失败不再留下永久半成功缓存；长时间 merge 不再长期阻塞同步。
- [ ] **验证**：
  - [ ] 单元：`cd OmniHarness && python -m pytest -q tests/workspace tests/sync`；`cd OmniHarness/cmd/edge-daemon && go test ./...`。
  - [ ] 实机：两个 engine 进程同时 `files/batch` 同一文件验证串行化/拒绝；合并验证超时场景下执行 exec 仍可完成；断线恢复后 pending 不超上限。
  - [ ] 性能：单 workspace 并发 exec 吞吐基线记录；merge 验证期间其他写操作等待时间上限写入报告。
- [ ] **风险与回滚**：跨进程锁增加部署复杂度；可用单实例 guard 作为保底并保留开关。

### PR-11：RAG 真实 Provider、维度契约与重建索引

- [ ] **依赖**：无，独立分支。
- [ ] **修改文件**：`backend/app/rag/embedding.py`、`reranking.py`、`retriever.py`、`service.py`、`backend/app/core/config.py`、`.env.example`、`backend/app/models/knowledge.py`、新增迁移/脚本、相关测试。
- [ ] **变更内容**：
  - 实现可配置 provider 工厂和 HTTP 兼容实现；超时、重试、批量、取消；维度契约和模型元数据过滤；向量不可用时的明确降级语义。
  - `reindex` 脚本/任务支持 dry-run、execute、断点续跑和幂等；修复租户唯一约束；中文评测样例。
- [ ] **可见结果**：配置真实 provider 后向量检索生效；旧文档可回填；模型切换不混算；失败不伪造结果。
- [ ] **验证**：
  - [ ] 单元：`pytest tests/unit/rag/test_rag_units.py tests/integration/test_rag.py tests/integration/observability/test_retrieval_recorded.py -q`。
  - [ ] 实机：使用 Fake provider 验证向量腿和降级，使用本地或测试模型服务验证真实 embedding 写入和 reindex。
  - [ ] 性能：记录检索 p95 和入库吞吐基线；超时配置生效，慢 provider 不阻塞请求超过设定上限。
- [ ] **风险与回滚**：真实外部模型依赖网络和费用；默认 Null 行为保持兼容；通过配置开关启用。
- [ ] **与 Phase 0 的边界**：P0-B/P0-C 先交付本地 CPU embedding/rerank 与知识库最小闭环；本 PR 继续完成完整 provider 配置、维度迁移、`reindex`、异常降级、模型元数据过滤、租户约束和测试硬化。

#### PR-11 本机 RAG 运行环境判断（2026-12-29 补充）

**本机检查结果**：

| 环境或资源 | 检查结果 | 结论 |
|---|---|---|
| `F:\Anaconda` 默认环境 | 没有 torch、transformers、sentence-transformers、FlagEmbedding | 不能直接用于 RAG |
| `F:\Anaconda_env\langchain_env` | 有 `FlagEmbedding 1.4.0`、`sentence-transformers 5.4.0`、`transformers 5.5.4`、`faiss-cpu 1.13.2`、`huggingface_hub 1.11.0` | 库最齐全，可做第一轮 CPU 验证；其中 `torch 2.6.0+cpu`，只能跑 CPU |
| `F:\Anaconda_env\my_pytorch` | 有 `torch 2.5.1+cu121`，CUDA 可用 | 没有 embedding/rerank 库，不适合直接作为 RAG 环境 |
| `F:\Anaconda_env\edgepilot` | 当前没有 embedding/rerank 库 | 保持项目后端环境精简，不直接塞入模型依赖 |
| GPU | RTX 3050 Laptop，4GB 显存 | 显存有限，embedding 与 rerank 同时加载时容易紧张 |
| Hugging Face 缓存 `E:\huggingface_cache` | 已缓存 `BAAI/bge-large-zh-v1.5`（1024 维，约 1.3GB）、`BAAI/bge-m3`（1024 维，约 2.27GB）、`BAAI/bge-reranker-large`（约 2.24GB） | 可直接本地离线加载；选定 `bge-large-zh-v1.5` 作为默认 embedding，`bge-reranker-large` 作为 rerank |

**判断结论**：

1. **当前阶段以 CPU 为默认方案**。EdgePilot 目前是单机、离线部署优先，知识库检索不是持续高并发的主链路；CPU 更稳定、易部署、易复制到 Docker 和离线包，不依赖显卡驱动和 CUDA 版本。CPU 的慢主要体现在批量入库和重建索引，可以通过后台任务、批处理和进度展示吸收。
2. **第一轮验证临时使用 `langchain_env`**，直接验证 `sentence-transformers` / `FlagEmbedding` 加本地缓存的 `bge-reranker-large` 的 CPU 链路。验证完成后，正式实现使用专用的 `edgepilot-rag` CPU 环境，或者把 embedding/rerank 做成独立的本地 HTTP provider 服务，避免把大体积模型依赖放进 EdgePilot API 主容器或共享 `langchain_env`。
3. **GPU 只作为可选加速模式保留在接口后面的配置项**。配置支持 `device=cpu|cuda|auto`，默认 `cpu`；GPU 不可用时回退 CPU。只有 CPU 实测的检索延迟或重建索引耗时不能满足需求，且确认能在 4GB 显存下稳定运行时，才新建独立的 `edgepilot-rag-cuda` 环境（CUDA 版 torch 加 embedding/rerank 库），不直接复用 `my_pytorch`。
4. **模型选择先以可验证为目标**。默认 embedding 使用本机已缓存的 `BAAI/bge-large-zh-v1.5`，与现有 `Vector(1024)` 对齐，不需要先迁移向量列；rerank 使用已缓存的 `BAAI/bge-reranker-large`。`BAAI/bge-m3` 同为 1024 维，可作为多语言备选；如果 CPU 延迟过高，再评估 base/small 级模型及对应的维度迁移。不要同时加载多个大模型。
5. **验收展示内容**：在 CPU 上跑通“文档入库 → 真实 embedding 写入 → 查询向量召回 → reranker 排序 → 返回引用片段、各腿分数和耗时”的完整演示，记录模型名称、运行设备、单次查询延迟、批量入库耗时和内存占用；GPU 加速结果作为后续对比项，不作为本轮必需交付。

**PR-11 验证补充 checkbox**：

- [ ] 在 `langchain_env` 或新建的 `edgepilot-rag` CPU 环境中确认 `torch.cuda.is_available() == False` 时 CPU 路径仍能加载模型并完成一次 embedding 和 rerank。
- [ ] 记录 CPU 下 embedding 批量耗时、rerank 单次耗时、峰值内存和模型启动时间，作为是否评估 GPU 的基线。
- [ ] 如未来启用 GPU，单独记录显存峰值和设备回退路径；CPU 路径保持默认可用。

### PR-12：观测采集器指标、乱序合并与持久化降级

- [ ] **依赖**：PR-04。
- [ ] **修改文件**：`backend/app/observability/collector.py`、`writer.py`、`live.py`、`capture.py`、相关测试。
- [ ] **变更内容**：
  - 导出队列深度、丢弃、写失败和降级指标；子表增加幂等键或唯一约束；trace/span 兼容乱序 start/close；降级状态支持共享开关。
- [ ] **可见结果**：队列满和写库失败可监控；整批重试不会重复插入子表；乱序不再留下永久 running trace。
- [ ] **验证**：
  - [ ] 单元：新增 collector 指标、writer 乱序、提交后异常重试测试；运行 `pytest tests/unit/observability -q`。
  - [ ] 实机：本地开启 Prometheus 抓取 `/metrics`，制造队列满和数据库短暂失败，验证计数和告警路径。
  - [ ] 性能：业务请求路径 p95 增幅不超过 5%；观测吞吐基线记录。
- [ ] **风险与回滚**：指标和 schema 变更需迁移；通过旧表兼容读取回滚。

### PR-13：健康检查、迁移任务与离线包完整性

- [ ] **依赖**：PR-03。
- [ ] **修改文件**：`backend/app/main.py`、`backend/app/api/v1/` 健康接口、`docker/compose/docker-compose.yml`、`Makefile`、`scripts/offline_pack.sh`、`docs/runbook.md`、相关测试。
- [ ] **变更内容**：
  - 拆分 liveness 和 readiness，readiness 检查 PostgreSQL、Redis、RabbitMQ、MQTT、模型状态；迁移改独立 job 或明确启动顺序；离线包纳入视觉镜像、权重说明和校验，修复保留步骤路径。
- [ ] **可见结果**：依赖不可用时 readiness 失败；部署升级不会因迁移顺序返回 500；离线包可独立安装包含所有组件。
- [ ] **验证**：
  - [ ] 单元/脚本：健康接口与离线包 dry-run 测试。
  - [ ] 实机：停掉 Redis/MQTT 后调用 `/ready` 失败、恢复后成功；按离线包文档在干净目录执行安装 smoke test。
  - [ ] 性能：readiness 探针超时设置和平均响应记录；不得拖慢 API 主流程。
- [ ] **风险与回滚**：离线包增大；可把视觉镜像/权重拆成附加包，主包保持轻量。

### PR-14：CI 全子系统矩阵与发布前检查

- [ ] **依赖**：PR-13。
- [ ] **修改文件**：`.github/workflows/ci.yml`、`Makefile`、新增测试配置、相关文档。
- [ ] **变更内容**：
  - 增加 vision-service、edge-agent、web 测试和构建、OmniHarness、Go、Compose config、离线包 dry-run；
  - 统一本地 `make verify` 和 CI 命令；必要时拆分快速 PR 检查和夜间全量检查。
- [ ] **可见结果**：任意子系统回归会在 CI 可见；发布前检查与本地命令一致。
- [ ] **验证**：
  - [ ] 单元/CI：在本地逐条执行 CI 命令并记录结果；PR 上所有 job 通过。
  - [ ] 实机：检查一次完整 CI run 的日志和 artifact。
  - [ ] 性能：CI 总时长基线记录；快速 job 目标 10 分钟内，夜间 job 可以延长。
- [ ] **风险与回滚**：新增 job 可能暴露历史失败；先记录基线、按目录拆分 required 和 informational job。

---

## 3. 需要审批确认的问题

以下问题涉及产品偏好或部署边界，代码和现有文档不能替用户决定，执行前需要确认：

**已在 2026-12-30 确认的第一阶段决策**：

- 第一阶段目标为演示闭环优先：本地 DeepSeek 真实调用 + 本地 CPU embedding/rerank + 知识库检索与问答展示；安全与可靠性批次其后执行。
- 运行方式采用本地混合开发栈：Docker 基础依赖、`edgepilot` conda 环境跑 API/Worker、独立本地 HTTP RAG 服务、Vite 前端。
- RAG 默认模型：`BAAI/bge-large-zh-v1.5`（1024 维）+ `BAAI/bge-reranker-large`，CPU，使用 `E:\huggingface_cache` 本地缓存。
- 问答展示同时覆盖专用知识库问答接口/页面与 Agent/Playground，并展示原始检索结果和各阶段分数。
- 模型配置页做完整闭环：租户配置优先、无配置回退 `.env` 平台默认；DeepSeek 使用 `deepseek-flash` 和 `https://api.deepseek.com`，默认关闭思考模式。
- 演示语料由本次实施准备 6–8 篇中文受控文档和 3–5 个固定问题及预期命中。

**仍待后续确认的问题**：

1. **租户自带 Key 与平台托管 Key 的产品语义（后续安全批次）**：默认是否允许平台托管 Key 搭配租户自定义 `base_url`？本计划默认禁止，仅允许平台白名单地址。
2. **OmniHarness 部署边界**：是否接受单实例部署约束，还是必须支持多实例同步？本计划先做单实例 guard 和跨进程文件锁两条路径，具体默认值需确认。
3. **FULL 采集模式的权限策略**：是否只允许 admin 查看，还是 operator 也可以？本计划默认 admin。
4. **前端实时更新方案**：第一阶段保留轮询；后续决定继续保留轮询并同步文档，还是投入接入 SSE。
5. **工作流 Agent 节点的 Supervisor 能力**：是否作为近期功能？本计划放入新需求单独立项，不影响 P0/P1 修复。
6. **离线包交付形态**：视觉镜像和权重是并入主包，还是单独一个 vision 附加包？本计划默认先支持附加包，保持主包体积可控。

---

## 4. 符合当前发展的新需求建议

以下需求不阻塞 P0/P1 修复，建议在主线稳定后按季度立项。

### N-01 观测与运营闭环

- **需求**：为工作流、视觉任务、消息队列、Agent 和同步链路提供统一仪表盘、告警规则和运营统计；按租户展示失败率、耗时和成本。
- **价值**：从“事后查日志”变成“提前发现异常”，支撑真实运营。
- **依赖**：PR-04、PR-12。

### N-02 多租户 SaaS 能力

- **需求**：数据库行级安全、租户配额、按设备凭据解析租户、租户级审计导出和品牌化配置。
- **价值**：支持多个组织共享一套部署，减少应用层遗漏过滤的风险。
- **依赖**：PR-06、PR-07。

### N-03 Agent 产品化与评测

- **需求**：工作流中可选 Supervisor 多 Agent；提示词和工具版本管理；对话式运行界面；离线评测集和回归报告；模型成本预算与降级策略。
- **价值**：让 Agent 能力从技术演示变成可管理、可比较、可计量的产品能力。
- **依赖**：PR-01、PR-02、N-04。

### N-04 知识库完整闭环

- **需求**：文档上传后的审核、版本化、引用来源展示、增量索引、真实 embedding/rerank、中文效果评测和知识库权限。
- **价值**：让 RAG 结果可解释、可更新、可评估，而不是只有检索接口。
- **依赖**：PR-11。

### N-05 工业设备真实接入

- **需求**：真正支持 RTSP 实时流推理、设备协议适配、下行命令处理器、设备证书与 TLS、离线策略和 OTA/配置下发。
- **价值**：从“扫描到设备”走向真正管理现场设备。
- **依赖**：PR-06。

### N-06 视觉运营能力

- **需求**：GPU/批处理推理、模型版本管理、检测结果复核、事件告警订阅、视觉任务取消和资源清理、误报统计。
- **价值**：让视觉从单次上传演示走向持续监控。
- **依赖**：PR-08、PR-13。

### N-07 工作流增强

- **需求**：可视化流程编辑与校验、定时触发和事件触发、失败重跑与补偿、审批通知和审批委派、版本对比和回滚。
- **价值**：业务人员可以自行调整流程，减少研发介入。
- **依赖**：PR-07。

### N-08 OmniHarness 运行时演进

- **需求**：多节点共享状态与分布式同步、沙箱网络白名单代理、`SANDBOX_LIVE` 控制面能力、检查点生命周期管理、评测与回归平台化。
- **价值**：把当前单机运行时扩展为可承载多团队、长任务的执行平台。
- **依赖**：PR-09、PR-10。

### N-09 安全与合规

- **需求**：密钥轮换自动化和审计、SSO/RBAC 扩展、数据分级与保留策略、合规导出、依赖漏洞扫描和镜像签名。
- **价值**：满足企业上线和审计要求。
- **依赖**：PR-01、PR-03、PR-04、PR-14。

---

## 5. 每个 PR 的完成定义与验收流程

1. 实施前先确认当前基线和相关已有测试通过，记录基线结果。
2. 每个 PR 先加失败测试或验收脚本，再实现，再跑单元、实机、性能三类证据。
3. 每个 PR 的说明必须写清：改了什么、为什么、影响范围、回滚方式、验证命令和结果。
4. 涉及数据库的 PR 必须提供迁移、向前兼容验证和回滚说明；涉及 UI 的 PR 必须提供截图或录屏。
5. 每个 PR 完成后更新相关文档和 runbook，避免代码与文档继续漂移。
6. 所有 P0/P1 PR 合并后，在干净的 Compose 环境和测试数据库上执行一次完整回归，记录未通过项和残余风险。

## 6. 未证明与不做什么

- 不承诺真实大模型供应商在所有网络和地区可用；需要实际 Key 和外部服务验证的内容单独标注。
- 不承诺当前单机架构可以直接支撑高可用生产；多实例、Kubernetes、GPU 和分布式 OmniHarness 属于新需求，不在本批默认实现。
- 不编造性能数字；每个 PR 的性能项在执行时先测基线，再按阈值验收。
- 不把历史评审文档里已修复的条目重复算成当前问题；执行前先按当前提交复核。
- 不在审批前修改业务代码、数据库或部署配置；本计划文件是本次唯一新增产物。

---

## 7. 审批后执行建议

如果批准，建议按以下顺序启动：

1. 阶段 0：按 P0-A → P0-B → P0-C/P0-D → P0-E/P0-F → P0-G 的顺序完成本地演示闭环；每完成一个切片先跑对应测试和记录证据，再进入下一个切片。
2. 后续批次 A：PR-01、PR-03、PR-04 可并行准备，PR-02 等 PR-01 合入；执行前核对阶段 0 中已完成的 Key 绑定、模型配置和测试隔离内容，避免重复实现。
3. 后续批次 B：PR-05 和 PR-07、PR-08 可并行；PR-06 等 PR-05 后做端到端。
4. 后续批次 C：PR-09 完成后做 PR-10，期间保持 OmniHarness 全量测试通过。
5. 后续批次 D：PR-11、PR-12、PR-13、PR-14 按依赖推进，最后执行全仓回归。
6. 后续批次 E：把 N-01 到 N-09 按业务优先级挑选成下一阶段计划，不直接塞进当前批次的 PR。
