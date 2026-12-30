<div align="center">

# EdgePilot

**双平面工程仓库：EdgePilot 业务控制面 × OmniHarness AI Agent Harness 运行时底座**

工业/边缘事件闭环 · 租约式工作流引擎 · LangGraph 多 Agent 编排 · 沙箱化 Agent 执行 · 全链路 Trace · 单机离线部署

[OmniHarness README](./OmniHarness/README.md) · [架构说明](./docs/architecture.md) · [数据模型](./docs/er.md) · [运维手册](./docs/runbook.md)

</div>

---

## 1. 仓库定位与双子系统导航

EdgePilot 面向工业与边缘场景，把设备/视觉事件、工作流、Agent 编排、人工审批和可观测性组织成可审计、可追溯的业务流程；OmniHarness 为长任务 Agent 提供隔离执行、状态恢复与确定性回放。仓库由两个可独立交付、也可选择集成的平面组成：

- **[OmniHarness](./OmniHarness/README.md)**：Agent Runtime、Workspace 沙箱、Go 端云同步、Swarm 合并与离线回放底座。它以事件溯源、checkpoint/rewind、Docker 隔离和确定性回放为核心。
- **EdgePilot**：面向工业/边缘场景的多租户业务控制面。它把设备/视觉事件、工作流、Agent 编排、人工审批和可观测性组织成可运行的业务流程；默认不依赖 OmniHarness 启动。

### 1.1 两者的关系

| 维度 | EdgePilot 业务控制面 | OmniHarness Agent 运行时 |
|---|---|---|
| **运行范式** | FastAPI + Celery 异步节点推进；LangGraph Supervisor 并行扇出；审批挂起后释放 worker，再由审批服务恢复 | 单进程 asyncio 五步循环（`INIT → PLANNING → EXECUTING_TOOL → OBSERVING → COMPLETED`）；事件溯源、预算预留、barge-in/rewind |
| **状态存储** | PostgreSQL `workflow_runs` / `workflow_node_runs` / 观测表；Celery/RabbitMQ 任务；Redis 去重、denylist、Live 快照 | SQLite `runs` / `run_events` / `run_snapshots`；工作区外置影子 Git；边缘 bbolt 同步 WAL |
| **适用场景** | 多租户业务编排、人工审批、视觉事件闭环、全链路观测、边缘节点接入 | 长任务、强交互、工具副作用可回滚、端云协同、并发 Agent 隔离、离线回放 |
| **集成边界** | `HARNESS_ENABLED=false` 默认关闭；已登录请求访问 `/api/v1/harness/*` 返回 `harness_disabled` 404；开启后通过 HTTP 代理控制面，并可在工作流中使用 `harness_task` 节点 | 通过 `HARNESS_CONTROL_URL` / `HARNESS_CONTROL_TOKEN` 被代理；不反向依赖 EdgePilot 的业务表或服务 |

**设计取向**：EdgePilot 负责业务语义、审批与结果追溯；OmniHarness 负责隔离执行、运行状态恢复与回放。两者默认解耦，避免把运行时可靠性问题耦合进业务控制面。

---

## 2. 全局架构

```mermaid
flowchart LR
  subgraph EDGE["边缘侧"]
    EA["edge-agent<br/>注册 / 5s 心跳 / SQLite WAL Outbox"]
    ED["edge-daemon（Go）<br/>fsnotify / bbolt / WebSocket"]
    DEV["设备 / 摄像头"]
  end

  subgraph CONTROL["EdgePilot 控制面（Docker Compose）"]
    WEB["Vue 3 控制台<br/>dev :5173"]
    API["FastAPI 主 API<br/>:8000"]
    WORKER["Celery Worker<br/>q.workflow"]
    BEAT["Celery Beat<br/>审批超时 / 僵尸重投"]
    PG[("PostgreSQL 16 + pgvector<br/>业务 / 工作流 / 观测")]
    REDIS[("Redis<br/>去重 / denylist / Live")]
    MQ[("RabbitMQ<br/>任务队列")]
    MQTT[("Mosquitto<br/>MQTT QoS1")]
  end

  subgraph RUNTIME["OmniHarness 运行时（按需启用）"]
    HCP["harness_control :8100<br/>Run API / Trace / Sync Gateway"]
    HWE["workspace-engine :8101<br/>唯一 Docker / 工作区写者"]
    SB[("Docker 沙箱<br/>network=none")]
  end

  subgraph INFRA["独立推理与观测"]
    VS["vision-service :8001<br/>FastAPI"]
    YOLO["Ultralytics YOLO11n<br/>CPU"]
    DATA[("vision_data<br/>视频 / artifact / 快照")]
    PROM["Prometheus :9090"]
    GRAFANA["Grafana :3000"]
  end

  DEV -. "RTSP 探测 / 单帧（不接推理）" .-> API
  EA -- "MQTT 上行事件" --> MQTT
  MQTT --> API
  API --> PG
  API --> REDIS
  API -- "投递任务" --> MQ
  MQ --> WORKER
  WORKER --> PG
  BEAT --> WORKER
  WEB -- "/api/v1" --> API
  API -- "内网 HTTP + X-Vision-Token" --> VS
  VS --> YOLO
  VS --> DATA
  API --> DATA
  API -- "HARNESS_ENABLED=true" --> HCP
  HCP --> HWE
  HWE --> SB
  ED <-->|"JSON 帧 / 8 MiB"| HCP
  PROM -- "抓取 /metrics" --> API
  GRAFANA --> PROM
  API -. "W3C trace_id / span_id 写入 PG" .-> PG
```

**一条主链路**：边缘事件通过 MQTT 进入控制面，写入 PostgreSQL 并触发工作流；工作流节点由 Celery 执行，Agent 节点调用 LangGraph Supervisor，工具节点调用注册表；需要强隔离的 Agent 任务可通过 `harness_task` 交给 OmniHarness；视觉上传由独立 `vision-service` 做真实 YOLO 推理并生成事件；所有链路写入 Trace/Span，再经 SSE、Redis Live 和 Inspector 展示。

---

## 3. EdgePilot 控制面核心工程亮点

### 3.1 租约式工作流引擎：节点不重复执行

**入口**：[`backend/app/workflow/engine.py`](./backend/app/workflow/engine.py)、[`backend/app/services/run_service.py`](./backend/app/services/run_service.py)、[`backend/app/tasks/workflow_tasks.py`](./backend/app/tasks/workflow_tasks.py)

创建运行时，`workflow_runs` 与全部 `workflow_node_runs` 在**同一事务**内以 `pending`、`attempt=1` 预插（[`run_service.py:177`](./backend/app/services/run_service.py#L177)）。worker 可能在任何时刻领取任务，预插节点行让引擎可以幂等推进、恢复或让出，而不需要“先查后插”的竞态窗口。

节点执行前用一条条件 `UPDATE` 原子抢占租约：

```sql
UPDATE workflow_node_runs
SET status='running', heartbeat_at=:now,
    started_at=COALESCE(started_at, :now),
    attempt=CASE WHEN status IN ('running','failed')
                 THEN attempt + 1 ELSE GREATEST(attempt, 1) END
WHERE id=:id
  AND status IN ('pending','running','failed')
  AND (heartbeat_at IS NULL OR heartbeat_at < :now - :stale_after);
```

只有 `rowcount == 1` 才执行；心跳仍新鲜说明另一个 worker 持有租约，本次直接返回 `busy` 让出，绝不重复调用 LLM 或工具（[`engine.py:1238`](./backend/app/workflow/engine.py#L1238)）。

- **独立会话心跳**：长节点启动后台心跳任务，用独立的 `AsyncSession` 只刷新 `heartbeat_at`，间隔默认 `max(5, stale_after/3)`（`stale_after=60` 时为 20s）；节点超时或结束后取消。这样长 LLM/工具调用不会因为主会话长事务被 stale 扫描重投（[`engine.py:1202`](./backend/app/workflow/engine.py#L1202)）。
- **失败恢复**：`stale_after` 默认 60s；Celery Beat 每 30s 扫描心跳过期的 `running` 运行并重新入队；节点重试默认对 `agent`/`tool` 节点最多 2 次（共 3 次尝试），退避 `min(16, 4^n)`；不可重试错误立即收敛（[`worker.py:73`](./backend/app/worker.py#L73)、[`engine.py:1195`](./backend/app/workflow/engine.py#L1195)）。
- **审批挂起释放 worker**：`approval` 节点把 run 与 node 都写成 `waiting_approval`，固化 `approvers` / `expires_at`，然后返回；worker 不阻塞等待人工。审批通过后节点写 `succeeded`，run 回到 `running`，带 `resume_node_id` 重新入队，只从该节点继续（[`engine.py:840`](./backend/app/workflow/engine.py#L840)、[`run_service.py:456`](./backend/app/services/run_service.py#L456)）。
- **Span 耗时回溯拼接**：审批 span 先以 `waiting_approval` 收尾并落库 `span_id`；恢复时 `_close_approval_span` 用原始 `started_at` 重建 `SpanHandle`，再以 `succeeded` 关闭，因此审批 span 的持续时间覆盖“发起审批 → 人工决定 → 恢复执行”的完整等待，而不是只显示 worker 实际执行时间（[`engine.py:446`](./backend/app/workflow/engine.py#L446)）。
- **取消优先**：每次重试和成功落库前都重读 run 状态；取消后立即停止，不覆盖取消服务写入的终态。Beat 每 60s 扫描 `expires_at`，超时审批统一收敛为 `approval_timeout`。

### 3.2 多 Agent 编排与 LLM 契约

**入口**：[`backend/app/agents/supervisor.py`](./backend/app/agents/supervisor.py)、[`backend/app/agents/llm.py`](./backend/app/agents/llm.py)、[`backend/app/agents/base.py`](./backend/app/agents/base.py)

Supervisor 是一个 LangGraph 图：`START → plan → (Send("agent", assignment) × N) → assess → plan | finalize → END`。并行分支只返回 `{"results": [...]}` / `{"errors": [...]}`，通过 `operator.add` reducer 合并，避免并发写入丢结果；超时或图失败时从共享 `_RunBuffer` 返回已完成的部分结果（[`supervisor.py:342`](./backend/app/agents/supervisor.py#L342)）。

`SupervisorLimits` 通过代码层硬阈值强制执行：

| 限制 | 默认值 | 生效点 |
|---|---:|---|
| `max_agent_calls` | 6 | `plan` 节点按 `len(results)` 切片，超出部分标记 `agent_call_limit` |
| `max_replans` | 2 | 仅当前波次存在失败且未超 token 时允许重规划 |
| `max_tokens` | 60,000 | `assess` 波次后判定；超额阻止继续重规划 |
| `timeout_s` | 60s | 整张图 `asyncio.wait_for` |
| `branch_timeout_s` | 30s | 每个 `Send` 分支 `asyncio.wait_for`，超时只失败该分支 |

Token 预算在每轮波次结束（`assess` 节点）后统一校验，用于阻断后续重规划，不会中止已在途的并发分支；Agent 调用次数与重规划次数则在派发前截断。

`LLMClient` 只有三种模式：

- **real**：OpenAI 兼容协议（DeepSeek 同协议），缺 key 返回 `missing_api_key`，不静默降级；
- **mock**：按 `fixture_name` 或 prompt 的规范 JSON SHA-256 前 16 位读取 `tests/fixtures/llm/*.json`；未命中返回空内容 + `mock_fixture_missing`，**不伪造内容**；
- **auto**：有 key 先走 real；无 key 或连续 2 次超时后固定降级为 mock，并在响应上标记 `degraded`。

结构化输出先由 `LLMClient` 按 `response_schema` 校验，失败返回 `output_schema_invalid`；`run_agent` 会附带纠错说明**重试一次**，再失败则落 `agent_output_invalid`，保留抽取到的 JSON 候选但不伪造成功。token 与成本只使用 provider 实际返回值，缺失即 `None`，不估算。

### 3.3 旁路反压观测系统

**入口**：[`backend/app/observability/tracer.py`](./backend/app/observability/tracer.py)、[`collector.py`](./backend/app/observability/collector.py)、[`writer.py`](./backend/app/observability/writer.py)、[`live.py`](./backend/app/observability/live.py)

```text
业务代码 → Tracer.emit → 按 capture mode 脱敏
        → EventCollector（asyncio.Queue，默认 10000）
        → 批量 200 条 / 500ms
        → BatchWriter（一个批次一个事务）
        → PostgreSQL；提交成功后再推 Redis Live / SSE
```

- **非阻塞丢弃**：`put_nowait()` 永不阻塞业务请求；队列满只累加 `observability_event_dropped_total{reason="queue_full"}`，不向 LLM/工具链路抛异常（[`collector.py:62`](./backend/app/observability/collector.py#L62)）。
- **失败重试与降级**：每批最多 3 次写入（等待 0.2s、1.0s），仍失败则整批丢弃并计数；连续 **5 个批次**失败后进入降级，`FULL` / `REDACTED` 被压到 `METADATA`，只保留 ID、状态、耗时和 metadata，不继续放大故障。任意一次写入成功立即恢复原模式（[`collector.py:130`](./backend/app/observability/collector.py#L130)、[`capture.py:4`](./backend/app/observability/capture.py#L4)）。
- **BatchWriter**：一个批次一个事务；`trace.start` / `span.open` 用 `ON CONFLICT DO NOTHING`，`span.close` / `trace.close` 做 upsert 并汇总 `total_spans`、`error_count`、`total_tokens`、`total_cost`。未知记录类型跳过，缺 `retrieval_records` 表只跳过检索行，不拖垮整批。
- **Redis Live**：提交成功后写 `obs:live:{trace_id}` 快照（默认 TTL 3600s）并 `PUBLISH obs:{trace_id}`；Redis 异常被吞掉，不影响落库。SSE 先回放 PostgreSQL 事件，再订阅 Redis 通道，15s 心跳，`trace.close` 发 `done` 事件。
- **链路关联**：`trace_id` 为 32 位十六进制、`span_id` 为 16 位；Celery 通过 `__trace__` 私有参数恢复父/子关系，MQTT 下行携带 W3C `traceparent`，线程池/工作线程通过 context 快照传递，避免跨线程丢 Trace。
- **采集模式**：`OFF / METADATA / REDACTED / FULL`；非法值回退 `REDACTED`，`OFF` 是硬开关；`METADATA` 将输入/输出/消息/检索文档等 body 字段置空，`REDACTED` 对 `api_key / authorization / token（token 计数除外）/ password / secret / cookie / phone / email / id_card` 等做递归脱敏，并清洗 `Bearer ...`、`sk-...`。`OBS_ENABLED=false` 时 Tracer 退化为 `NullTrace`，不产生记录。

### 3.4 多租户隔离与 Fail-closed 安全治理

**入口**：[`backend/app/core/tenancy.py`](./backend/app/core/tenancy.py)、[`backend/app/repositories/base.py`](./backend/app/repositories/base.py)、[`backend/app/core/config.py`](./backend/app/core/config.py)、[`backend/app/worker.py`](./backend/app/worker.py)

- **租户上下文**：请求级 `ContextVar("tenant_id")`；`get_tenant_id()` 在未设置时抛 `TenantNotSetError`，绝不回退到默认租户。`BaseRepository.select()` / `count()` 无条件附加 `model.tenant_id == get_tenant_id()`；`get_or_404()` 对跨租户资源统一返回 404，不泄露“存在但无权”。
- **认证**：JWT 带 `tid`，access 默认 15 分钟、refresh 默认 7 天；`get_current_user()` 校验 `typ=access`、JTI denylist，并复核 `user.tenant_id == tid` 与 `status=active`。
- **密钥**：`SECRET_ENCRYPTION_KEY` 是独立 Fernet key，不再从 `JWT_SECRET` 派生；模型 API key 只存 `api_key_enc`，响应与日志不回显明文。
- **Fail-closed**：非 `test` 环境下，缺失/默认/占位 `JWT_SECRET`、缺失/占位/非法 Fernet key 会让 API 在 `create_app()` 直接 `RuntimeError`；Celery `worker_process_init` 捕获后 `raise SystemExit(1)`，确保弱密钥时 worker 子进程不消费任务（[`worker.py:253`](./backend/app/worker.py#L253)）。
- **已知边界**：登录/刷新限流函数已实现但未挂到路由；租户隔离是应用层过滤，不是数据库 RLS；MQTT 上行固定使用默认租户；登录 email 全局查询，跨租户同名 email 有歧义。

### 3.5 业务验证闭环：MQTT、视觉与检索

- **MQTT + SQLite Outbox**：edge-agent 注册、5s 心跳、LWT 离线状态；事件 QoS1 上行；断网时写入 SQLite WAL `pending_messages`，`seq` 自增，重连后严格按 seq 升序补发；发布后等待 PUBACK/回调确认，带 in-flight 和重试上限。控制面 MQTT 使用手动 ACK（数据库提交后确认）与持久化已处理消息表兜底幂等；Redis 按 `(tenant_id, node_key, msg_id)` 去重，PG 事件表再用 `(tenant_id, dedup_key)` 唯一约束兜底。持久化 DLQ、共享订阅公平性和队列满策略仍待补。
- **Vision 事件源**：`vision-service` 是独立 FastAPI 服务，只接受视频文件上传；按帧步长抽帧后加载 Ultralytics 预训练 `yolo11n.pt` 在 CPU 上推理（`imgsz=640`、默认 `conf=0.6`、`device=cpu`），生成 `vision-result/v1` artifact、快照和视觉事件；`person` 置信度 ≥ 0.6 且满足冷却后事件可自动触发同名已发布工作流。它不是 RTSP 实时流推理；`backend/app/adapters/rtsp.py` 只做设备探测/单帧抓图。
- **知识库检索**：PostgreSQL 全文（`simple`）+ `pg_trgm` 词相似度 + 可选 pgvector 向量腿，按 RRF `sum(1/(k+rank))` 融合，`k=60`。`RAG_SERVICE_URL` 为空时使用 `NullEmbeddingProvider` / `NullRerankerProvider` 并标记 `vector_unavailable` / `reranker_unavailable`；配置本地 `rag-service` 后启用真实 1024 维 CPU embedding 与 `bge-reranker-large` 重排，不以零值或随机向量填充缺失评分。

---

## 4. 真实性声明与已知缺口

### 4.1 真实实现

- 工作流 DSL、条件分支、人工审批、异步执行与恢复；节点租约 fencing、心跳、重试上限、stale 重投上限与 Celery Beat 扫描。
- LangGraph Supervisor 与 `Send` 并行扇出；`LLMClient` 的 `real` / `mock` / `auto` 模式；结构化输出校验与一次纠错重试；租户模型配置解析、Key 加密存储与审计。
- 本地 CPU `rag-service`（BGE embedding/rerank）、知识库检索五路分数与 `/knowledge/ask` 带引用问答；模型配置页面与知识库问答页面。
- Trace/Span/Event、Redis Live、SSE、FULL 采集模式权限与查看审计；JWT/RBAC/租户过滤；MQTT 手动 ACK 与持久化幂等；edge-agent SQLite Outbox 等待 PUBACK。
- `vision-service` 的真实 YOLO11n CPU 视频推理与任务 claim/CAS；PostgreSQL 全文、`pg_trgm` 与 RRF 检索融合。
- 安全默认值：Vision Token、`/metrics` Bearer Token、MQTT 认证、Compose 端口回环绑定、离线包白名单与可选 vision 附加包；CI 覆盖全部子系统。

### 4.2 Mock / 演示数据

- Compose 演示栈默认 `LLM_MODE=mock`，Agent 文本来自确定性 fixture；fixture 未命中返回 `mock_fixture_missing`，不生成内容。
- `seed_demo.py` 的节点、设备、事件与截图显式标注为演示数据；`docs/eval.md` 中的 Mock 延迟只代表编排开销，不代表真实大模型性能。

### 4.3 部分实现

- 默认未配置 `RAG_SERVICE_URL` 时仍使用 `NullEmbeddingProvider` / `NullRerankerProvider`；配置本地 `rag-service` 后启用真实向量与重排，旧文档需执行 `reindex_knowledge.py` 回填向量。
- LLM 自主 tool-calling 未接入，工具只在工作流 `tool` 节点执行；Agent 工具绑定 allowlist 未在执行时强制；发布版本快照与 Prompt 版本不参与实际执行。
- 报告构建器 `build_report` 未接入 Supervisor finalize，目前只由测试/E2E 使用；LangGraph 未显式设置 `recursion_limit`，循环仅靠 `max_replans` / `max_agent_calls` 约束。
- MQTT 下行命令控制面可发布，edge-agent 未注册命令处理器；`register_harness_tools` 无生产调用者，默认 registry 不含 `harness.*`。
- RTSP 仅做设备探测/单帧抓图，不接 YOLO；GPU 推理镜像、K8s 多节点调度、EdgePilot 侧 Replay/评测闭环未提供。

### 4.4 关键生产缺口

- **认证与运维安全**：登录/刷新限流未挂路由；`/health` 只探活，不检查 PG/Redis/RabbitMQ/MQTT；Redis 口令仍可选（默认仅回环绑定）；`/ready` 依赖检查与独立 migration job 未实现。
- **消息可靠性**：后端尚无持久化 DLQ，共享订阅/单活消费公平性、edge 端墙钟 PUBACK 超时仍待补；后端 MQTT 有界队列满时策略需继续收紧。
- **多租户**：租户隔离为应用层 `tenant_id` 过滤，不是数据库 RLS；MQTT 上行固定默认租户；登录 email 全局查询，跨租户同名 email 有歧义。
- **工作流与观测**：驳回/审批超时时 approval span 不会被补关，仍停在 `waiting_approval`；SSE 流期间请求会话生命周期和 retention 定时调度仍待完善。
- **OmniHarness**：跨进程 workspace 锁、Swarm merge 验证移出长锁、Go edge-daemon 部分能力仍待补；`allowlist_proxy` 等 PARTIAL 以 OmniHarness README 为准。
- **交付与测试**：离线包默认不含 vision（需 `scripts/offline_pack.sh --vision` 附加镜像与权重）；完整后端全量回归尚未完成一次全绿记录；仓库根目录暂无 `LICENSE`。

> **OmniHarness 的 PARTIAL 不在本表重复**：`allowlist_proxy` 返回 `not_implemented`、Go daemon 只收发 `full/chunks`、控制面拒绝 `SANDBOX_LIVE`、重启后控制动作 404、单进程 `_handles` 等边界，以 [OmniHarness/README.md](./OmniHarness/README.md) 为准。

---

## 5. 快速启动与仓库导览

### 5.1 最小启动

```bash
cp -n docker/compose/.env.example docker/compose/.env
# 必须显式填入 JWT_SECRET 与 SECRET_ENCRYPTION_KEY；否则 Compose 在插值阶段失败

docker compose -f docker/compose/docker-compose.yml --env-file docker/compose/.env \
  --profile app up -d postgres redis rabbitmq mosquitto

docker compose -f docker/compose/docker-compose.yml --env-file docker/compose/.env \
  --profile app run --rm api alembic upgrade head

docker compose -f docker/compose/docker-compose.yml --env-file docker/compose/.env \
  --profile app up -d --build

export SEED_PASSWORD='edgepilot-demo'
python backend/scripts/seed_users.py
python backend/scripts/seed_demo.py
python backend/scripts/seed_workflow_demo.py --run
```

前端：`cd web && npm ci && npm run dev`，打开 <http://127.0.0.1:5173>；API 文档在 <http://127.0.0.1:8000/docs>，健康检查是 `/health`（不是 `/api/v1/health`）。

视觉服务按需启用：

```bash
cd vision-service && python scripts/fetch_model.py && cd ..
docker compose -f docker/compose/docker-compose.yml --env-file docker/compose/.env \
  --profile app --profile vision up -d --build
docker compose -f docker/compose/docker-compose.yml --env-file docker/compose/.env \
  cp vision-service/weights/yolo11n.pt vision:/app/weights/yolo11n.pt
curl -X POST http://127.0.0.1:8001/v1/models/reload
```

### 5.2 测试

```bash
make test                 # backend 全量（需要 PostgreSQL 测试库 + Redis）
make e2e                  # backend e2e marker
make test-vision          # vision-service（真实权重用例默认跳过）
make test-edge            # edge-agent
make test-omni            # OmniHarness 非 Docker 用例
make test-go              # Go edge-daemon
make test-web             # 前端单测 + 生产构建
make compose-config       # 用 .env.example 校验 base + observability compose
make offline-dry-run      # 离线包前置检查
```

CI 覆盖上述全部子系统（见 `.github/workflows/ci.yml`）。

### 5.3 目录导览

```text
backend/app/
├── api/            # /api/v1 路由、鉴权、SSE
├── services/       # 业务服务、run/workflow、vision 对账
├── repositories/   # tenant-scoped BaseRepository
├── workflow/       # DSL、校验、租约执行引擎
├── agents/         # LangGraph Supervisor、领域 Agent、LLMClient
├── observability/  # Tracer、Collector、BatchWriter、Live、SSE
├── rag/            # 解析、分块、FTS/trigram/RRF、Null embedding/rerank
├── harness/        # OmniHarness 代理、审批 checkpoint、harness_task
└── messaging/mqtt/ # MQTT 消费、去重、topic、traceparent
web/                # Vue 3 控制台
vision-service/     # 独立 YOLO11n CPU 推理服务
edge-agent/         # 边缘注册、心跳、SQLite Outbox
OmniHarness/        # Agent Runtime / Workspace / Sync / Eval（见其 README）
docker/             # Compose、镜像、离线包
docs/               # architecture / er / api / runbook / eval
```

### 5.4 继续阅读

- Agent 运行时、沙箱、端云同步、Swarm、离线回放：[OmniHarness/README.md](./OmniHarness/README.md)
- 组件/时序/部署：[docs/architecture.md](./docs/architecture.md)
- 表结构、索引、迁移：[docs/er.md](./docs/er.md)
- API 与错误码：[docs/api.md](./docs/api.md)
- 启停、迁移、备份、故障排查：[docs/runbook.md](./docs/runbook.md)
- 实测指标与未测边界：[docs/eval.md](./docs/eval.md)
