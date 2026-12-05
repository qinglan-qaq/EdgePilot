# EdgePilot 架构说明

本文描述 P0–P7 + Vision Center 交付版本的实际结构。目标是把「摄像头/设备 →
视觉事件 → 多 Agent 研判 → 审批与报告 → 可观测追踪」做成一条可配置、可下发、
可离线部署的链路，同时保证观测链路故障不影响业务执行。Vision Center 使用独立
`vision-service` 做预训练 YOLO11n 真实推理，默认 CPU，GPU 不是运行前提；
不训练、不导出。

## 1. 系统上下文

```mermaid
flowchart LR
    subgraph Edge[边缘侧]
        Agent[edge-agent\n注册/心跳/SQLite outbox]
        Cam[摄像头/设备]
    end

    subgraph Control[控制面 Docker Compose]
        MQTT[(Mosquitto 1883)]
        API[FastAPI API :8000]
        Worker[Celery worker]
        Beat[Celery beat]
        PG[(PostgreSQL 16 + pgvector :5433)]
        Redis[(Redis 6379)]
        MQ[(RabbitMQ 5672)]
    end

    subgraph Vision[视觉推理（vision profile）]
        VS[vision-service :8001]
        VData[(vision_data\n/data/vision)]
        VW[(vision_weights\n/app/weights)]
    end

    subgraph UI[前端]
        Web[Vue 3 / Element Plus]
    end

    subgraph Obs[可观测栈（可选 profile）]
        Prom[Prometheus :9090]
        Grafana[Grafana :3000]
    end

    Cam --> Agent
    Agent -- MQTT QoS1 --> MQTT
    MQTT --> API
    API --> PG
    API --> Redis
    API -- 任务投递 --> MQ
    MQ --> Worker
    Worker --> PG
    Beat --> Worker
    Web -- /api/v1 --> API
    API -- 内网 HTTP + X-Vision-Token --> VS
    VS --> VData
    VS --> VW
    API --> VData
    Prom -- 抓取 /metrics --> API
    Grafana --> Prom
```

### 运行组件与端口

| 组件 | 端口 | 职责 |
|---|---|---|
| api | 8000 | REST API、SSE、MQTT 上行消费、`/health`、`/metrics` |
| worker | — | 工作流执行、节点恢复；与 api 共用镜像 |
| scheduler | — | Celery beat：审批超时、僵死运行重投 |
| postgres | 5433→5432 | 业务表 + 观测表，pgvector 扩展 |
| redis | 6379 | 设备去重、令牌拒绝列表、Trace 实时状态 |
| rabbitmq | 5672 / 15672 | Celery broker |
| mosquitto | 1883 | 边缘上行与下行指令 |
| vision-service | 8001（仅 `127.0.0.1`） | YOLO11n CPU 推理、作业状态、结果 artifact；`vision` profile |
| prometheus | 9090 | `observability` profile |
| grafana | 3000 | `observability` profile，预置总览看板 |

## 2. 后端分层

```
api/            HTTP 路由、鉴权、请求/响应信封、SSE
services/       业务用例、事务边界、审计、跨表编排
repositories/   数据访问（SQLAlchemy 2.0 异步）
models/         业务 ORM；observability/models 为观测 ORM
observability/  Tracer、Span、Collector、Writer、Redaction、Prompt、Analytics
workflow/       DSL、校验器、执行引擎、表达式求值
agents/         Supervisor + 五个领域 Agent + LLM 客户端
tools/          工具注册表、执行器、内置工具
rag/            解析、分块、embedding、混合检索、重排
messaging/mqtt/ 上行 handler、去重、节点扫描
vision/         规则引擎、几何、快照
tasks/          Celery 工作流任务
```

约束：

- 路由不直接拼 SQL；查询与写入经 service/repository。
- 所有业务表带 `tenant_id`，请求级租户由 `TenantMiddleware` 与 ContextVar 注入；
  跨租户读取返回 404，不泄露资源是否存在。
- 业务表之间不建数据库外键，关联由应用层维护，便于分库/离线迁移。
- 错误统一 `{code, message, data, trace_id}` 信封（成功 `code=0`）。

## 3. 核心数据流

### 3.1 视觉事件上行

1. edge-agent 在 SQLite `pending_messages` 中持久化事件；MQTT 断网时继续入队。
2. 重连后 `MqttClient._on_connect` 循环 flush，直到队列排空或发布失败。
3. 控制面订阅 `edge/+/event`，按 `(tenant_id, node_key, msg_id)` 去重；
   `vision_events.dedup_key` 唯一约束做第二道幂等。
4. 事件写入后可被列表/详情/快照 API 查询，或由工作流触发消费。

关键安全语义：

- 事件载荷缺失字段不补默认值，不伪造置信度或设备读数；
- 模拟事件必须带 `simulated=true`，演示种子数据同样显式标记；
- 离线缓冲语义为至少一次投递，服务端负责去重。

### 3.2 工作流执行

1. `POST /workflows/{id}/runs` 创建 `workflow_runs` 与 `workflow_node_runs`。
2. 引擎按 DSL 推进节点：agent、condition、approval、end；
   发布版本不可变，草稿版本为 0，已发布版本 ≥1。
3. Agent 节点经 Supervisor/领域 Agent 调用 LLM 与工具，写 `agent_runs`。
4. approval 节点暂停运行，operator 在 API/UI 审批后由 Celery 任务恢复。
5. 运行输出、节点状态、报告证据与 trace 关联，可在运行详情与 Trace Detail 查看。

### 3.3 可观测链路

```mermaid
flowchart LR
    Code[业务代码] --> Tracer[Tracer.emit]
    Tracer --> Redact[Redaction 按 capture mode]
    Redact --> Collector[EventCollector 内存队列]
    Collector -- 批量 --> Writer[BatchWriter]
    Writer --> Tables[(traces / spans / trace_events\nllm_calls / tool_calls / retrieval_records)]
    Writer -- 实时状态 --> Redis[(Redis LiveLayer)]
    Tables --> Analytics[Analytics SQL 聚合]
    Tables --> SSE[Trace SSE]
    Analytics --> UI[观测页面]
    SSE --> UI
```

- `trace_id`：W3C 32 位十六进制；`span_id`：16 位十六进制。ID 只做关联，
  页面展示执行时间与内容，不从 ID 编码时间。
- 采样率 `OBS_SAMPLE_RATE`、批量大小 `OBS_BATCH_SIZE`、刷新间隔
  `OBS_FLUSH_MS` 均可配置。
- 采集模式：`OFF` / `METADATA` / `REDACTED` / `FULL`；生产默认
  `REDACTED`。`FULL` 查看完整 prompt/工具参数需管理员权限并写审计。
- 观测写入失败只记录告警并丢弃本批，不向业务调用方抛异常；连续失败会降级到
  `METADATA` 并暴露指标。

### 3.4 视觉推理任务

1. 浏览器 `POST /vision/tasks` 上传视频；backend 做后缀/魔数/大小校验并计算
   SHA-256，写 `vision_tasks`，视频落共享卷 `vision_data`。
2. backend 以 JSON（共享卷路径、哈希、置信度、采样参数）调用
   `vision-service POST /v1/jobs`；服务异步执行，状态写 `/data/vision/jobs/`。
3. API 进程内的轮询器默认每 2s 对账；远端 `completed` 后按「结果 → 事件 →
   `completed`」顺序提交，存在事件且联动开关开启时按配置的工作流名触发运行。
4. 帧级框存 JSON artifact，DB 只存汇总与指针；视频通过签名 URL + Range 播放。
   命中 person 的帧另写 `evidence/` JPEG，事件行保存相对 `snapshot_path`。
5. 结果入库时补记一条 `source=vision_task` Trace（upload/inference/events/trigger
   四段，`span_type=vision`），`vision_tasks.trace_id` 落库；Agent 研判与工作流
   运行仍是独立 Trace，用链接串联。

### 3.5 LLM、工具与 RAG 埋点

- LLM：`LLMClient` 记录 provider/model、token usage、耗时、finish reason；
  provider 未返回 usage/单价时 `usage`/`cost` 为 `NULL`，绝不用估算值填充。
- 工具：`ToolRegistry.execute` 包裹 `_open_tool_span`，记录输入、输出、权限
  判定、重试与耗时；工具失败不会把观测写入失败传播给调用方。
- RAG：检索器记录 query、策略、top_k、候选/重排结果与耗时到
  `retrieval_records`，并挂到当前 span。
- LangGraph：回调把图节点映射为 `span_type=node` 子 span，interrupt 写事件。

## 4. 跨进程追踪

- HTTP→Celery：`traceparent` 写入任务 kwargs，worker 恢复上下文后继续同 trace。
- HTTP→MQTT→控制面：上行 payload 可携带 `traceparent` 扩展字段。
- 线程池：`contextvars` 显式拷贝，避免线程间 trace 丢失。
- Celery prefork：每个子进程初始化观测组件；`worker_ready` 只注册一次。

## 5. 多租户与权限

| 角色 | 能力 |
|---|---|
| admin | 全部读写、发布/回滚、Agent 试跑、用户管理 |
| operator | 触发运行、审批/驳回、事件 ack，只读配置 |
| viewer | 只读 |

- 所有查询强制带租户条件；跨租户访问统一 404。
- JWT access token 15 分钟、refresh 7 天；登出写拒绝列表。
- 审计日志记录敏感操作（发布、回滚、Agent 试跑、工具执行、命令下发等），
  含 `trace_id` 便于关联。
- 模型密钥只存 `api_key_enc`（Fernet），日志与响应不回显明文。

## 6. 部署形态

1. **开发栈**：`docker/compose/docker-compose.yml`，`app` profile；
   前端 Vite dev server 代理 `/api` 到 `127.0.0.1:8000`。
   视觉推理单独使用 `vision` profile，只暴露 `127.0.0.1:8001`；api 不依赖它，
   未启动时 `/vision/*` 返回可解释的不可达状态，其余模块不受影响。
2. **可观测栈**：叠加 `docker-compose.observability.yml`，`observability`
   profile；Prometheus 抓取 `api:8000/metrics`，Grafana 自动加载看板。
3. **离线包**：`scripts/offline_pack.sh` 产出镜像 tar、前端 dist、compose
   目录树、演示夹具、校验和与 `LOAD.md`；目标机 `docker load` 后直接启动，
   不需要构建上下文。

## 7. OmniHarness Phase 1 工作区执行时序

```mermaid
sequenceDiagram
    participant R as Runtime
    participant S as SandboxManager
    participant D as Docker
    participant G as Snapshotter
    participant M as SwarmCoordinator

    R->>S: create(SandboxSpec)
    S->>D: create volume/container
    R->>S: start()
    S->>D: start + exec true
    R->>G: create_checkpoint("step-1")
    G->>G: git add/commit
    R->>S: exec_command(cmd, timeout)
    S->>D: exec harness-exec (setsid)
    alt timeout
        S->>D: kill -KILL -PGID
        S-->>R: ExecResult(timed_out=true)
        R->>G: rollback_to(step-1)
    end
    R->>M: merge_agent_branch(agent, verify_cmd)
    M->>M: git merge / conflict / verify
    M-->>R: MergeResult
```

`workspace-engine`（端口 `8101`）是唯一持有 Docker socket 与
`/data/workspaces` 写权限的进程，Runtime 只通过带 Bearer token 的
`/internal/v1` HTTP 契约操作容器与工作区。生产部署中引擎通过
`DOCKER_HOST=tcp://docker-proxy:2375` 访问受限的 docker-socket-proxy，不挂载
裸 socket；示例见 `OmniHarness/workspace/docker-compose.engine.yml`。
所有路径参数统一解析到 `/data/workspaces/<workspace_id>`；启动时解析并固定
根目录，拒绝 symlink/junction/reparse point 的工作区根与路径组件。子 Agent 的
worktree 固定位于 `.harness_worktrees/<workspace_id>/agent-<id>`，因此引擎与
沙箱看到的 worktree 工作目录一致。副作用工具执行前由 Snapshotter 写入隐藏的
Git shadow repo checkpoint；该元数据位于引擎私有卷 `/data/harness_meta`，
沙箱既不可挂载也不可写。执行超时后按 PGID 整组 SIGKILL 并回滚到最近 checkpoint。
子 Agent 完成后由 SwarmCoordinator 执行 Merge Gate：合并、worktree 绑定校验、
可选沙箱内 verify，失败则回滚主工作区并返回结构化冲突报告。

## 8. OmniHarness Phase 2 端云同步对账时序

```mermaid
sequenceDiagram
    participant D as Go Daemon
    participant W as bbolt WAL
    participant G as Sync Gateway
    participant FS as Cloud Workspace

    D->>W: 本地变更入队(event_id)
    Note over D,G: 断网
    D->>W: 继续入队
    G->>FS: 云端 Agent 修改 a.py
    D->>G: 重连 + HELLO(local_revision, manifest)
    G-->>D: RECONCILE(server_revision, manifest)
    D->>D: 三方比较
    alt 双端修改同文件
        D->>D: 本地版本改名 a.py.local.conflict
        D->>G: CONFLICT
        G-->>D: SYNC_ACK + 冲突记录
    else 单端修改
        D->>G: UPSERT/DELETE
        G->>FS: 原子写入
        G-->>D: SYNC_ACK
    end
```

`cmd/edge-daemon` 的 watcher 先算 SHA-256，`syncloop` 把变更写入 bbolt
`events`（断网期间持续追加），再由 WebSocket transport 发送。重连的第一帧总是
`HELLO`：manifest 由本地目录扫描合并 store 中的 `files` 索引生成，已被删除但仍
被 store 记住的路径以 `deleted` 墓碑出现，避免对账时被云端旧文件“复活”。网关
用 SQLite `file_index` + `tombstones` 构造云端 manifest，按 §7.1.4 三方矩阵回
`RECONCILE`，随后把 `to_download` 与冲突路径的内容推送回端侧；端侧收到
`UPSERT/DELETE` 后临时文件 + fsync + 原子替换写入，并记录 `(path, sha256)` 抑制
窗口，watcher 在窗口内命中该路径的事件不再上传，从而消除回声。双端都改同一
文件时，端侧先把本地版本改名为 `<path>.local.conflict`，云端版本写回 `path`，
再向网关发送 `CONFLICT`；网关把冲突记录写入 SQLite，`GET
/internal/conflicts/{workspace_id}` 可查询。每条数据消息由 `msg_id` 跟踪，
`SYNC_ACK` 超时后以同一 `msg_id`/`event_id` 重发；超过 8 MiB 的反向推送按
共享 `event_id`、`full_sha256`、`total_size` 与 chunk 偏移多帧传输，接收端累积
完整并校验 `full_sha256` 后只落盘一次。

## 9. OmniHarness Phase 3 Runtime 状态机与双工打断

Runtime 的每次状态迁移、LLM/工具边界调用与打断结果都写入 append-only 事件流；
快照只在一次完整迁移结束后落盘，因此任意时刻 kill -9 都从最近 snapshot 加上
事件尾部恢复。`cancel` 可从任意活动态直达 `FAILED`；pause 记录
`previous_state`，resume 恢复该状态并从 `PLANNING` 继续。

```mermaid
stateDiagram-v2
    [*] --> INIT
    INIT --> PLANNING
    PLANNING --> EXECUTING_TOOL: tool_calls
    PLANNING --> COMPLETED: final answer
    PLANNING --> WAITING_APPROVAL: approval/budget/loop
    PLANNING --> FAILED: error
    EXECUTING_TOOL --> OBSERVING: result
    EXECUTING_TOOL --> INTERRUPTED: interrupt/pause
    OBSERVING --> PLANNING
    OBSERVING --> COMPLETED
    OBSERVING --> FAILED
    INTERRUPTED --> PLANNING: append/rewind
    INTERRUPTED --> OBSERVING: resume(paused)
    INTERRUPTED --> WAITING_APPROVAL: resume(paused)
    INTERRUPTED --> FAILED: cancel
    note right of FAILED: cancel 可从任意活动态直达
    WAITING_APPROVAL --> PLANNING: approved
    WAITING_APPROVAL --> FAILED: rejected
    COMPLETED --> [*]
    FAILED --> [*]
```

双工打断通过 `POST /api/v1/harness/runs/{run_id}/interrupt` 进入，请求体严格
为 `InterruptRequest`（字段、类型、默认值与约束同模型完全一致）。
`APPEND_CONSTRAINT` 保留已完成步骤、忽略 `target_step_id` 并将新指令注入下一次
规划；`REWIND_AND_BRANCH` 缺省回滚到上一步 checkpoint，创建
`rewind/<run_id>/<n>` 分支后重新规划；目标 checkpoint 不存在时写
`INTERRUPT_REJECTED(checkpoint_not_found)` 并转 `WAITING_APPROVAL`，不猜测目标。
被打断的工具结果标记 `stale=true` 丢弃，不计入工具调用或状态。

## 10. OmniHarness Phase 4 Trace 录制与回放

录制侧每个 Trace 独占一个目录和一条异步写入队列，Span 以 JSONL 追加落盘，大负载落
`artifacts/`；回放侧从同一份 Trace 重建工具与 LLM 序列，Mock 只复用历史输出，Live 在
隔离 worktree 中真实执行。两条路径都不比较时间戳，缺失成本保持 `null`。录制器失败
只记 `trace_recorder_error` 并丢弃受影响记录，不会让 Runtime 步骤失败；回放未命中
录制的工具输出时立即以 `replay_tool_output_missing` 失败，不伪造结果。

```mermaid
flowchart LR
    T[Trace JSONL] --> R[TrajectoryReplayer]
    R --> M{Mode}
    M -->|DETERMINISTIC_MOCK| P[Proxy ToolRegistry\n返回历史输出]
    M -->|SANDBOX_LIVE| S[恢复 initial_commit\n隔离 Git worktree]
    P --> E[Runtime 重跑]
    S --> E
    E --> C[对比状态/工具/Token/产物]
    C --> G[RegressionRunner]
    G --> MD[Markdown 报告]
```

- **目录布局**：`<trace_root>/<trace_id>/` 固定包含 `manifest.json`、`spans.jsonl`
  与 `artifacts/`；manifest 记录 `initial_commit`、`final_commit` 与终态，`spans.jsonl`
  每行一个 `SpanRecord`，超过阈值的长文本落 `artifacts/` 并在 JSONL 内保留指针。
- **脱敏**：键名命中 `api_key|authorization|secret|password|cookie`，或 token 类键名
  不带用量限定词（`max_tokens`、`prompt_tokens`、`completion_tokens`、`total_tokens`
  等用量统计键保留），或值命中 `sk-...`、`Bearer ...` 时替换为 `[REDACTED]`；属性、
  输入/输出与落盘 artifact 走同一套递归脱敏流程，artifact 写失败时只保留有界、已脱敏
  的截断标记，绝不回退明文。
- **异步写入与故障隔离**：每个 Trace 一条队列与 writer task，按 `batch_size` 或
  `flush_interval_ms` 批量 flush；待写字节超过预算时剥离大 `attributes` 并标记
  `trace_backpressure=true`，仍超限则丢弃该 Span。录制器自身的脱敏、序列化、队列与
  文件错误统一记 `trace_recorder_error`，只影响观测数据，不影响业务执行。
- **Mock 回放**：按 `(tool_call_seq, tool_name, args_hash)` 建立索引，代理
  `ToolRegistry` 直接返回录制输出；`tool_call_seq` 是 Trace 内成功 `TOOL_EXEC` 的
  序号，`args_hash` 基于脱敏后的参数计算。未命中抛 `replay_tool_output_missing`，
  不调用真实工具、不伪造输出。
- **Live 回放**：`SANDBOX_LIVE` 从 `manifest.initial_commit` 创建 detached Git
  worktree，使用真实工具与可选 live LLM 重跑，结束后对比最终 tree hash；源工作区
  不被 checkout 或回滚，临时 worktree 在成功或失败后都会清理。
- **回归对比**：`RegressionRunner` 对 baseline/candidate 两臂分别回放同一组 Trace，
  计算完成率、工具报错率、平均延迟、平均恢复耗时、总 Token 与总成本；Markdown 每个
  Trace 一行、汇总一行，差异列用 `+`/`-`/`=` 标记（`+` 表示候选更好）。

## 11. OmniHarness Phase 5 集成与混沌验收

Phase 5 把 Phase 1–4 的 Runtime、Trace、Replay 接入 EdgePilot 后端与 Vue
Inspector，并用真实 Compose 栈验证四条主链路。生产路径是 Vue → EdgePilot
`/api/v1/harness/*` → `harness-control` → `workspace-engine`。控制面与 EdgePilot
后端是两个进程：只有控制面持有 Runtime、SQLite StateStore、TraceRecorder 与
Replayer；`HARNESS_ENABLED=false` 时后端不产生任何控制面调用，既有 MQTT/工作流
链路保持不变。前端不直连 engine 或控制面。

```mermaid
flowchart LR
    subgraph UI[前端]
        Inspector["Vue 3 · Harness Inspector<br/>Trace 树 / Diff / 回放"]
    end

    subgraph Backend[EdgePilot 后端]
        API["/api/v1/harness/*"]
        Gate["harness.* 工具门禁<br/>checkpoint 前置"]
        Workflow["harness_task 工作流节点"]
    end

    subgraph Control[harness-control :8100]
        Runs["Runtime 状态机"]
        Recorder["TraceRecorder"]
        Replayer["TrajectoryReplayer"]
        SyncGW["co-hosted sync gateway"]
    end

    subgraph Engine[workspace-engine :8101]
        Workspace[("/data/workspaces<br/>demo-ws")]
        Sandbox["SandboxManager<br/>Docker 沙箱"]
        Meta[("harness_meta<br/>私有 shadow Git")]
        Swarm["SwarmCoordinator<br/>merge gate"]
    end

    subgraph Mock[mock-LLM :8102]
        Script["确定性五步脚本<br/>第 3 步 sleep 5"]
    end

    subgraph Edge[边缘]
        Daemon["edge-daemon<br/>/data/local + bbolt WAL"]
        Toxi["Toxiproxy :8666"]
    end

    Inspector --> API
    API --> Gate
    Gate --> Workflow
    API --> Runs
    Gate --> Runs
    Workflow --> Runs
    Runs --> Sandbox
    Runs --> Workspace
    Runs --> Script
    Runs --> Recorder
    Replayer --> Recorder
    Replayer --> Workspace
    Swarm --> Meta
    Swarm --> Workspace
    Sandbox --> Workspace
    Meta --> Workspace
    Daemon <-->|WebSocket| Toxi
    Toxi --> SyncGW
    SyncGW -->|"files/batch"| Workspace
    SyncGW -->|"SYNC_EVENT（run 打开时）"| Recorder
```

数据流与验收语义：

- **控制面边界**：EdgePilot 只通过 `HarnessControlClient` 访问 `:8100`，请求/响应
  使用 Pydantic v2（`extra="forbid"`）与统一错误封套；Inspector 的 Trace 树、
  workspace diff 与 replay 全部来自 EdgePilot 的 `/api/v1/harness/*`。
- **工具门禁**：`harness.*` 工具固定按 enabled → agent 绑定 → permission_scope →
  input_schema → workspace 租约 → checkpoint → 执行 → output_schema → 失败回滚 →
  trace/audit 执行；checkpoint 失败禁止执行副作用工具。`step_id` 始终等于
  `tool_call_id`，审批 checkpoint 使用审批节点 ID。
- **同步链路**：edge-daemon 监听 `/data/local`，200ms 防抖后经 WebSocket 上传；
  展示栈中 8666 由 Toxiproxy 转发到控制面 8100 的同进程 sync gateway，`toxiproxy-init`
  在 daemon 拨号前创建 `sync` 代理，消除冷启动竞态。网关只经 engine
  `files/batch` 写云端，并在该 workspace 存在打开 run 时把成功 apply 记为
  `SYNC_EVENT` span；双端冲突时本地版本改名 `<path>.local.conflict`、云端版本
  回写 `<path>`，冲突记录由 `GET /internal/conflicts/{workspace_id}` 查询。
  engine 的 workspace 租约是读写门：`exec` 与 `files/batch` 是共享读者，
  checkpoint/rollback/branch/merge/sandbox delete 是独占写者，因此 500ms 同步预算
  不会被一次长工具调用（例如 `sleep 5`）阻塞。
- **Swarm 门禁**：每个 agent 在 `.harness_worktrees/<workspace>/agent-<id>` 独立
  worktree 提交；合并后在沙箱内执行 `verify_cmd`，失败以 `git reset --hard` 回到
  pre-merge HEAD 并返回 `verification_failed`；真实冲突则 abort/reset 并返回非空
  `conflict_blocks`，两种情况都不移动目标 HEAD。
- **打断与回放**：`REWIND_AND_BRANCH` 取消在途 LLM/工具任务、杀沙箱进程组、回滚到
  目标 checkpoint commit，创建 `rewind/<run_id>/<n>` 分支后重新规划；被打断工具的
  结果标记 stale 丢弃。`DETERMINISTIC_MOCK` 回放按录制的 LLM/工具输出重跑，不访问
  真实 LLM、不比较时间戳，缺失录制输出时 fail loud。
- **展示栈执行通道**：沙箱命令由 `SandboxManager` 经 Docker API 执行；展示栈的
  `docker-proxy` 是透明 TCP→unix-socket 转发器。HTTP 代理（如 HAProxy）会重新分块
  被 hijack 的 `exec_start` 流，使 docker-py 读到 HTTP chunk 而不是 Docker frame，
  因此不能换回 HTTP 代理而不改引擎读取方式。
- **四场景验收**：`OmniHarness/tests/chaos/e2e_showcase.py` 在 180s 预算内依次验证
  同步时延与 `SYNC_EVENT`、断网冲突、Swarm 合并门禁、打断+确定性回放；只有 4/4
  PASS 且总耗时 ≤ 180s 才退出 0。Trace、冲突文件、merge 结果与 replay 报告落在
  `tests/chaos/artifacts/<timestamp>/`，结论不接受 Mock 或人工伪造。

## 12. 明确的非目标与后续


- 评测范围内本期只交付 Trace 录制、Mock/Live 回放与回归对比；实验管理、LLM judge、
  数据标注仍不在范围。
- 视觉只做**预训练 YOLO11n** CPU 推理：不做训练/微调/自定义数据集，
  不做 TensorRT / ONNX 导出，不把 GPU 作为运行前提；不做目标跟踪；
  不做 K8s 多节点调度。推理失败返回明确失败原因，不使用 Mock 或模拟结果兜底。
- MQTT 演示事件仍显式标记 `simulated=true`，与真实推理结果分开，不能互相替代；
  报告必须遵守“无证据不下结论”。
- 不引入 OpenTelemetry SDK/Collector；仅对齐 traceparent 与语义字段，减少
  离线部署体积。
