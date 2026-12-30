# 【模思】AI Agent Harness 工程师面试代码复盘（基于本地仓库真实源码）

> 仓库：`E:\EdgePilot`（双平面：`EdgePilot` 业务控制面 + `OmniHarness` Agent 运行时底座）
> 复盘日期：2026-12-15
> 说明：所有结论均已按源码路径、类/函数、表字段核对；不引用未实测性能指标，不把 PARTIAL / 原型逻辑说成生产闭环。

---

# 第一部分：仓库拓扑与核心入口地图

## 1.1 目录与模块依赖

| 模块 | 技术栈 | 职责 |
|---|---|---|
| `OmniHarness/runtime` | Python | 事件溯源运行时、状态机、预算、幂等、双工中断 |
| `OmniHarness/workspace` | Python + Git + Docker SDK | workspace-engine HTTP、沙箱、影子 Git、Swarm 合并、sync gateway/store |
| `OmniHarness/harness_control` | Python + FastAPI | 控制面 API、run 生命周期、生产接线、trace / 回放 |
| `OmniHarness/eval` | Python | TraceRecorder、TrajectoryReplayer、回归对比 |
| `OmniHarness/cmd/edge-daemon` | Go | **OmniHarness 端云文件同步守护进程**（fsnotify + bbolt + WebSocket） |
| `OmniHarness/proto/sync_protocol.json` | JSON Schema | 端云同步 envelope 协议 |
| `backend/app` | Python + FastAPI + SQLAlchemy | EdgePilot 业务控制面 |
| `backend/app/workflow` + `backend/app/tasks` + `backend/app/worker.py` | Python + Celery | 工作流执行引擎、节点租约、Worker / Beat |
| `backend/app/agents/supervisor.py` | LangGraph | 多 Agent `Send` 扇出编排 |
| `backend/app/messaging/mqtt` | paho-mqtt | MQTT 上行接入、下行发布、Redis/PG 去重 |
| `edge-agent/edge_agent` | Python | **EdgePilot 设备侧 MQTT Agent**（注册、心跳、SQLite outbox） |
| `vision-service/app` | FastAPI + Ultralytics YOLO11n | 独立视觉推理服务 |
| `web/src` | Vue 3 + TypeScript | 前端控制台 |

### OmniHarness 依赖方向

```text
EdgePilot HarnessService (backend/app/services/harness_service.py)
  -> HarnessControlClient (backend/app/harness/client.py)
    -> harness_control/app.py  (/api/v1/runs, /workspaces/...)
      -> HarnessControlService (harness_control/service.py)
        -> HarnessRuntime (runtime/engine.py)
          -> StateStore -> SQLiteStateStore (runtime/state_store.py)
          -> BudgetGuard (runtime/governance.py)
          -> IdempotentToolWrapper (runtime/idempotency.py)
          -> tools / workspace / sandbox（duck-typed seam）
             -> production.py 注入 SandboxToolRegistry (harness_control/tools.py)
             -> EngineWorkspace / EngineSandbox (harness_control/workspace_http.py)
                -> workspace-engine HTTP /internal/v1/* (workspace/engine.py)
                   -> WorkspaceSnapshotter (workspace/snapshot.py)
                   -> SandboxManager (workspace/sandbox.py)
                   -> SwarmWorkspaceCoordinator (workspace/swarm_merge.py)
```

关键事实：

- `HarnessRuntime` 不直接 import `workspace` / `harness_control`；workspace、sandbox、budget、tracer 都是注入 seam（见 `OmniHarness/runtime/engine.py:228` 类说明）。
- `OmniHarness/harness_control/production.py:268 build_runtime()` 是生产装配点：`SQLiteStateStore`、`TraceRecorder`、`EngineWorkspace`、`EngineSandbox`、`SandboxToolRegistry`、`HttpLLM`。
- `production.py:380 create_production_app()` 把控制面 API 与同步网关挂进同一 FastAPI：调用 `create_sync_router(...)` 提供 `/ws/sync/{workspace_id}`、`/internal/notify_cloud_change`、`/internal/conflicts/...`。
- EdgePilot 默认不依赖 OmniHarness：`backend/app/core/config.py:68 harness_enabled: bool = False`；`backend/app/api/v1/harness.py:43 get_harness_client()` 在关闭时直接抛 `NotFound("harness_disabled")`，不构造 httpx 客户端。

### EdgePilot 依赖方向

```text
backend/app/main.py create_app()
  -> api/v1/router.py api_router (/api/v1)
     -> auth/users/devices/events/workflows/runs/vision/harness/...
        -> services/* -> repositories/* -> models/* -> PostgreSQL
        -> 旁路:
           - enqueue_workflow_run() -> Celery q.workflow
           - MqttService -> MQTT broker / handlers
           - VisionClient -> vision-service HTTP
  -> workflow/engine.py WorkflowEngine.run()
     -> 节点: agent / llm / tool / condition / approval / harness_task / end
     -> agents/supervisor.py Supervisor -> LangGraph Send 扇出
  -> observability/* -> Trace/Span/Event + SSE
```

---

## 1.2 核心入口点

### OmniHarness 控制面 HTTP（`OmniHarness/harness_control/app.py:82 create_app`）

| 方法与路径 | 代码位置 | 说明 |
|---|---|---|
| `POST /api/v1/runs` | `app.py:196` | `202 + RunView`，后台 `asyncio.create_task` 执行 |
| `GET /api/v1/runs` | `app.py:205` | 在线 handle + SQLite 持久化投影 |
| `GET /api/v1/runs/{run_id}` | `app.py:267` | 在线视图或 `_persisted_view` |
| `GET /api/v1/runs/{run_id}/trace` | `app.py:215` | TraceView |
| `GET /api/v1/runs/{run_id}/workspace/diff` | `app.py:223` | 经 `EngineWorkspaceOps.diff` |
| `POST /api/v1/runs/{run_id}/pause` | `app.py:275` | 转发 `runtime.pause` |
| `POST /api/v1/runs/{run_id}/resume` | `app.py:283` | **只接收 `human_input`** |
| `POST /api/v1/runs/{run_id}/cancel` | `app.py:294` | 转发 `runtime.cancel` |
| `POST /api/v1/runs/{run_id}/interrupt` | `app.py:302` | 双工中断 |
| `POST /api/v1/runs/{run_id}/replay` | `app.py:260` | 控制面拒绝 `SANDBOX_LIVE` |
| `GET/POST /api/v1/workspaces/{workspace_id}/checkpoints` | `app.py:232/242` | 工作区 checkpoint |
| `POST /api/v1/workspaces/{workspace_id}/rollback` | `app.py:251` | 按 `step_id` 回滚 |

独立中断契约入口：`OmniHarness/runtime/interrupt_api.py:63 create_app(runtime)`，固定路由 `/api/v1/harness/runs/{run_id}/interrupt`。

鉴权：控制面 `require_auth` 用 Bearer token `hmac.compare_digest` 比较；`token` 为空时所有需鉴权路由返回 401（fail-closed）。

### OmniHarness workspace-engine HTTP（`OmniHarness/workspace/engine.py`）

- 沙箱：`POST /internal/v1/sandboxes`、`POST /internal/v1/sandboxes/{sandbox_id}/exec`、`POST .../kill_pgid`、`DELETE .../sandboxes/{sandbox_id}`。
- 工作区：`POST .../workspaces/{id}/checkpoints`、`POST .../branches`、`GET .../head`、`GET .../checkpoints`、`POST .../rollback`、`POST .../rollback_commit`、`GET .../diff`。
- 文件：`GET .../files`、`POST .../files/batch`（`_batch_lock` + 乐观 `base_sha256` + 顺序应用，遇第一个失败 break）。
- Swarm：`POST .../swarm/agents`、`GET .../swarm/agents`、`POST .../swarm/merge`。
- 生命周期：`lifespan` 启动 `SandboxManager.restore()` + `reclaim_expired()`，并周期运行 `_reclaim_loop()`。

### OmniHarness 同步服务（`OmniHarness/workspace/sync_server.py`）

- WebSocket：`@router.websocket("/ws/sync/{workspace_id}")`（`sync_server.py:1895`）。
- HTTP：`POST /internal/notify_cloud_change`、`GET /internal/conflicts/{workspace_id}`、`POST /internal/conflicts/{workspace_id}/{event_id}/resolve`。
- 分发：`SyncGateway.handle_message()`（`sync_server.py:764`）按 `operation` 处理 `HELLO / SYNC_ACK / CONFLICT / UPSERT / DELETE`。
- 鉴权：`_authorized()`（`:185`）接受 Authorization Bearer 或 query `token`；`_build_sync_gateway()`（`:1792`）在 `HARNESS_SYNC_TOKEN` 缺失且未设 `HARNESS_ALLOW_INSECURE=1` 时启动即抛 `RuntimeError`（fail-closed）。

### Go `cmd/edge-daemon` 主循环（`OmniHarness/cmd/edge-daemon/main.go:54 run`）

```text
parseConfig()
  -> store.Open(DBPath)                    // bbolt 文件 0600、目录 0700
  -> watcher.New(LocalDir, debounce)        // fsnotify 递归监听 + debounce
  -> transport.Client{URL, Token, ...}      // WebSocket 重连客户端
  -> syncloop.New(...)                      // 同步循环
  -> 并发:
       client.Run(ctx)                      // 连接、HELLO、收发帧
       loop.Run(ctx)                        // ACK 超时重发 ticker
       watcher.Run(ctx)                     // 文件事件 -> events channel
       event goroutine: loop.HandleEvent()
  -> SIGINT/SIGTERM: stop() -> 等 watcher flush/事件转发/transport/loop
  -> st.Close()                             // 关闭 bbolt
```

子包：

- `watcher/watcher.go`：`Watcher.RunWithSource()`、debounce、ignore 规则、溢出/高水位触发 `onNeedsFullReconcile()`。
- `transport/transport.go`：`Client.Run()` 重连（500ms~30s + jitter）、帧大小 8 MiB、30s ping / 60s pong、有界发送队列 `SendQueueSize=1024`。
- `syncloop/loop.go`：`HandleEvent()`（先写 bbolt 再发送）、`HandleMessage()`、`sendPath()`、`handleInboundUpsert()`、`handleInboundDelete()`。
- `store/store.go`：`Open/Append/MarkAck/PutBlocked/ClearBlocked/BlockedTombstones/Snapshot`。
- `reconciler/reconciler.go`：manifest 差分规划。

### EdgePilot 核心入口

| 类型 | 入口 | 说明 |
|---|---|---|
| FastAPI 应用 | `backend/app/main.py:64 create_app()` | `/health`、`/metrics`，挂 `api_router`，启动 MQTT / VisionSyncPoller / TraceCollector |
| API 路由 | `backend/app/api/v1/router.py` | 前缀 `/api/v1` |
| Harness 代理 | `backend/app/api/v1/harness.py` | `/api/v1/harness/runs...`，`HARNESS_ENABLED` 门禁 + 角色校验 + 审计 |
| 工作流引擎 | `backend/app/workflow/engine.py:118 WorkflowEngine`，`run()` :184 | 节点租约、重试、审批暂停、span |
| Celery Worker | `backend/app/worker.py:47 _build_celery_app()` | 队列 `q.workflow` / `q.ingest` / `q.notify`，`task_acks_late=True`、`prefetch=1` |
| Celery 任务 | `backend/app/tasks/workflow_tasks.py` | `workflow.execute_run`、`workflow.scan_approval_timeouts`、`workflow.requeue_stale_runs` |
| Beat | `backend/app/worker.py:73` | 审批超时扫描 + 每 30s stale run 回收 |
| Agent 编排 | `backend/app/agents/supervisor.py:190 Supervisor` | `START -> plan -> Send("agent") × N -> assess -> plan | finalize -> END` |
| MQTT 服务 | `backend/app/messaging/mqtt/client.py:48 MqttService` | 回调入有界队列 -> worker -> handler |
| MQTT 主题 | `backend/app/messaging/mqtt/topics.py` | `edge/{node_key}/register|heartbeat|status|event|task/ack` |
| 视觉推理服务 | `vision-service/app/main.py:58 create_app()` | `/health`、`/v1/models`、`/v1/probe`、`/v1/jobs` 等 |
| 前端 | `web/src/views/HarnessInspector.vue`、`RunDetail.vue`、`web/src/stores/vision.ts` | Harness 详情手动加载；运行/视觉任务轮询 |

### EdgePilot 设备侧 Agent（`edge-agent/edge_agent/main.py:54 run_agent`）

- `MqttClient`：构造时 `will_set(status_topic, "offline", qos=1, retain=True)`；`on_connect` 发布 retained `online`、订阅 `edge/{node_key}/cmd/+`、循环 `outbox.flush()`。
- `Outbox`（`edge-agent/edge_agent/outbox.py`）：SQLite WAL 表 `pending_messages(seq INTEGER PRIMARY KEY AUTOINCREMENT, topic, payload, qos, retain, created_at, attempts, last_error)`；`flush()` 严格按 `seq` 升序发布，成功 `ack(seq)` 删除，失败 `fail()` 并停止本轮。

---

## 1.3 端云通信协议

### OmniHarness 同步 envelope（`OmniHarness/proto/sync_protocol.json`）

必填顶层字段：

```json
{
  "msg_id": "uuid",
  "workspace_id": "string(1..64)",
  "device_id": "string",
  "revision": "integer >= 0",
  "operation": "UPSERT|DELETE|SYNC_ACK|CONFLICT|HELLO|RECONCILE|ERROR",
  "timestamp": "date-time"
}
```

条件约束：

- `UPSERT/DELETE`：必填 `event_id` + `path`；`path` 拒绝绝对路径、盘符、NUL、反斜杠、`..` 路径段。
- `UPSERT`：必填 `sha256`（64 位小写 hex）+ `patch_or_content`。
- `SYNC_ACK`：必填 `ack_msg_id` + `applied_revision`。
- `CONFLICT`：必填 `event_id` + `path` + `conflict` 对象。
- `HELLO/RECONCILE`：必填 `manifest_root` + `manifest` 数组。
- `ERROR`：必填 `code` + `message`；可选 `retryable`。
- 只有 `SYNC_ACK` 允许 `needs_full`。

`patch_or_content` 实现：

- `kind="full"`：`sha256 + data_b64`。
- `kind="chunks"`：`chunk_size/full_sha256/total_size/chunks` + envelope `chunk_index/chunk_count`。
- `kind="unified_diff"`：网关可处理，但 Go 端不生成也不应用。

### Harness 控制面 / EdgePilot 代理

- 控制面模型：`harness_control/models.py` 的 `CreateRunRequest`、`RunView`、`ResumeRequest{human_input}`、`ReplayRequest{mode, llm_mode}`。
- 统一错误 envelope：`{code, message, detail, trace_id}`（`harness_control/app.py:_error`）。
- EdgePilot 代理：`HARNESS_CONTROL_URL` / `HARNESS_CONTROL_TOKEN`；`backend/app/services/harness_service.py:101 control_workspace_id()` 用 `sha256(f"{tenant_id}:{workspace_id}")` 生成全局唯一 workspace key，做租户命名空间隔离。

### 内部 HTTP / MQTT

- `EngineWorkspace` / `EngineSandbox`（`harness_control/workspace_http.py`）调用 workspace-engine，带 `Authorization: Bearer <HARNESS_ENGINE_TOKEN>`。
- `workspace/engine_client.py` 调用 `/internal/v1/workspaces/{id}/files/batch`、`/files`、`/checkpoints`。
- EdgePilot MQTT 载荷为 JSON，含 `msg_id`、`sent_at`；服务端 Redis 按 `(tenant_id,node_key,msg_id)` 去重，PG 事件表以 `(tenant_id,dedup_key)` 唯一约束兜底；下行 `edge/{node_key}/cmd/{action}`。

---

# 第二部分：六条核心主链路代码级拆解

## 2.1 事件溯源运行时与中断收尾

### 状态白名单

`RunState` 8 个值：`OmniHarness/runtime/models.py:30`。

`_LEGAL_TRANSITIONS`：`OmniHarness/runtime/engine.py:89`。

```text
INIT            -> {PLANNING, FAILED}
PLANNING        -> {EXECUTING_TOOL, WAITING_APPROVAL, COMPLETED, FAILED}
EXECUTING_TOOL  -> {OBSERVING, INTERRUPTED, FAILED}
OBSERVING       -> {PLANNING, COMPLETED, FAILED}
INTERRUPTED     -> {PLANNING, EXECUTING_TOOL, OBSERVING, WAITING_APPROVAL, FAILED}
WAITING_APPROVAL-> {PLANNING, EXECUTING_TOOL, FAILED}
COMPLETED       -> {}
FAILED          -> {}
```

`HarnessRuntime._transition_locked()`（`runtime/engine.py:2109`）：

1. 相同目标状态直接 return；
2. `run["finished"]` 后抛 `run_terminal`；
3. `_RunControl` 的 cancel/pause 优先（`FAILED` 除外）；
4. 白名单不合法抛 `illegal_state_transition`；
5. 更新内存状态；
6. append `STATE_CHANGED {from, to}`；
7. `_save_snapshot()`。

白名单外的停泊路径：

- `pause()`（`engine.py:358`）：append `PAUSE`，内存状态切 `INTERRUPTED`；事件投影在 `SQLiteStateStore._status_after()` 映射 `PAUSE -> INTERRUPTED`。
- `_suspend_for_budget()`（`engine.py:2259`）：append `BUDGET_EXCEEDED`，切 `WAITING_APPROVAL` 并保存快照。
- `_park_for_approval()`（`engine.py:2232`）：直接设置 `WAITING_APPROVAL` + 保存快照，不写 `STATE_CHANGED`。

### SQLite WAL 与事件/投影/快照

表定义在 `OmniHarness/runtime/state_store.py:25 _SCHEMA`：

```sql
runs(run_id PK, status, config_json, created_at, updated_at, trace_id)
run_events(event_id PK, run_id, seq, type, payload_json, created_at, UNIQUE(run_id, seq))
run_snapshots(run_id, seq, state_json, workspace_commit, created_at, PRIMARY KEY(run_id, seq))
idempotency_keys(key PK, run_id, step_id, status, result_json, created_at, updated_at)
```

连接配置（`state_store.py:124-141`）：

- `check_same_thread=False` + `threading.RLock()`；
- `PRAGMA journal_mode=WAL`；
- `PRAGMA synchronous=NORMAL`；
- `PRAGMA busy_timeout=10000`。

`append_event()`（`state_store.py:176`）在**同一个 `with self._lock, self._conn` 事务**里：

1. `SELECT COALESCE(MAX(seq),0)+1 FROM run_events WHERE run_id=?`；
2. `INSERT INTO run_events(...)`；
3. `_record_run_state()` 更新 `runs` 投影（`RUN_CREATED`、`STATE_CHANGED`、`PAUSE`、`BUDGET_EXCEEDED`、`INTERRUPT_APPLIED`、`CANCEL`、`RUN_FINISHED` 的映射）。

即**事件追加与 `runs` 投影原子提交**。

快照是派生表：`save_snapshot()` 是独立事务；运行时通过 per-run `asyncio.Lock` 串行化，并保证“先事件后快照”。`_save_snapshot()`（`engine.py:2144`）把 `last_seq` 写入 `run_snapshots.seq`，快照包含 `state/status`、`messages`、`tool_calls`、`tokens`、`config`、`task`、`step`、`current_step_id`、`workspace_commit`、`step_ids`、`budget`、`budget_started_at`、`checkpoint_order`、`rewind_count`、`rewind_force_step_ids`、`stale_results`、`unresolved_tool_ids`、`retry_consumed_step_ids`。

恢复 `_replay_state()`（`engine.py:2472`）：

- 事件 `seq` 必须从 1 连续；
- 快照 `snapshot_seq` 必须有对应事件；
- 尾部第一条必须是 `snapshot_seq + 1`；
- 任一不满足抛 `state_store_corrupt`，拒绝推断副作用是否发生；
- `_append_locked()` 在 `finished` 后拒绝追加（`run_terminal`）。

### 取消顺序与防自锁

`cancel()`（`engine.py:404`）：

1. 标记 `_RunControl.cancel=True`；若有在途 task 则 `interrupt_cancelled=True`、`child.cancel()`；
2. **先杀进程组**：`await _release_sandbox()` -> `SandboxManager.kill_process_group(sandbox_id, None)`；
3. `await _wait_child_dead()`：`asyncio.wait({task}, timeout=1.0)`（`_CANCEL_CHILD_TIMEOUT=1.0`，`engine.py:55`），不用 `wait_for`（`wait_for` 会等取消完成，子任务吞 `CancelledError` 会卡死；超时只 warning）；
4. `await _release_pending_llm()`；
5. 获取 run lock，append `CANCEL` -> transition `FAILED` -> `RUN_FINISHED(FAILED, error_code="cancelled")`，`finally` 释放 lock。

`cancel_current_task()`（`engine.py:557`）用于 barge-in：

- 无子任务：`_settle_interrupted_tool()` + 释放 pending LLM + 释放沙箱；
- 有子任务：LLM 时先精确释放 reservation；`task.cancel()`；`_release_sandbox()`；`_wait_child_dead()`；`_settle_interrupted_tool()` 给未回答 tool_calls 补 `stale/discarded` 的 `TOOL_RESULT`；若被中断的是 tool，调用 `rollback_to_step()` 回滚到 pre-call checkpoint。

底层沙箱实现：

- `workspace/sandbox.py:535 exec_command()` 使用 `/usr/local/bin/harness-exec` 包装命令、写 `HARNESS_EXEC_ID`；
- `_track_pgid()` 记录 pgid；超时 `_kill_pgid()` 执行 `kill -KILL -- -<pgid>`；
- `kill_process_group()`（`sandbox.py:800`）逐个 docker exec `kill -KILL -- -target`，检查 `exec_inspect.ExitCode==0`，成功后 `_prune_exec_pgids()`；
- `_call_tracked()`（`engine.py:1001`）在 `create_task` 后同步登记 `_current_tasks`，保证 interrupt 能找到在途 await；中断触发时返回 `_CALL_INTERRUPTED` sentinel。

---

## 2.2 预算预留与“结果未知”停泊机制

### 预算结构（`OmniHarness/runtime/governance.py`）

- `BudgetConfig`（`:48`）：`max_tokens=60_000`、`max_wall_time_sec=300.0`、`max_tool_calls=50`、`max_consecutive_same_tool=3`、`similarity_threshold=0.90`、`reserve_tokens_per_llm=4_096`。
- `_RunBudget`（`:60`）：`consumed_tokens`、`reservations: dict[str, int]`、`tool_calls`、`history`、`started_at`；`reserved_tokens` 属性 = `sum(reservations.values())`。
- `BudgetGuard.check_llm()`（`:193`）：在 `RLock` 内检查 `consumed + reserved + reserve_tokens_per_llm > max_tokens`，超限抛 `budget_exceeded`；生成/使用 `reservation_id` 写入 `reservations`。
- `release_llm(run_id, reservation_id=...)`（`:171`）：按 ID `pop`，重复释放幂等返回 0；不带 ID 才兼容旧逻辑弹最早一条。
- `record_llm_usage(run_id, usage, reservation_id=...)`（`:233`）：指定 ID 不在 `reservations` 中直接 no-op；存在则 pop 并累加 actual。不带 ID 时兼容旧路径。
- `restore()`（`:145`）：恢复计数，清空 `reservations/history`（未完成预留崩溃后不可信）。

### Runtime 接入

- `_check_llm()`（`engine.py:3316`）：估算 tokens -> `budget.check_llm()` -> 记录 `run["llm_reservation_id"]`；若已有旧 ID 先精确释放；再次检查 stop/interrupt，若已停止则释放刚拿到的 ID；否则写 `BUDGET_RESERVED`。
- `_release_pending_llm()`（`:3210`）：释放当前 ID，并记 `llm_released_reservation_id`。
- `_record_llm_response()`（`:3517`）：先 pop 当前 ID；若为空则用 `llm_released_reservation_id` 传给 `record_llm_usage`。因此迟到响应命中“ID 已不存在 -> no-op”，不会误扣负或释放别人的预留。
- `_budget_snapshot()` / `_restore_budget()`（`:3123` / `:3140`）负责快照持久化与恢复。

### 未决工具结果停泊

执行链路（`_continue()`，`engine.py:1474`）：

1. `_normalise_tool_calls()`（`:3700`）标准化 call（含 `replayed/retry/skipped/blocked/force`）；
2. `_check_tool()` 调 `BudgetGuard.check_tool()`；
3. `_checkpoint_if_needed()` 对 `side_effect`/`mutating` 工具先创建 checkpoint，写 `CHECKPOINT_CREATED`；
4. `_append_unless_interrupted("TOOL_REQUEST", ...)`（`:1793`）；
5. **在 `EXECUTING_TOOL` 快照之前** `run["unresolved_tool_ids"].add(call["id"])`（`:1821`）；
6. `_transition(EXECUTING_TOOL)` -> `_save_snapshot()` 持久化 `unresolved_tool_ids`；
7. `_call_tracked` 执行工具；结果 `_append_unless_interrupted("TOOL_RESULT", ...)`，成功后 `unresolved_tool_ids.discard(id)`，转移 `OBSERVING`。

崩溃恢复（`resume()`，`engine.py:1313`）：

1. `_replay_state()` 恢复快照与尾部事件；
2. `_reconcile_unanswered_tool_calls()`（`:2373`）给每个未回答 tool_call 合成 `TOOL_RESULT`：
   - `stale=True, discarded=True, ok=False`
   - id 在 `unresolved_tool_ids` 中时 `error_code="interrupted_unknown"`，否则 `"interrupted"`；
3. `resume()` 先 append `interrupted_results`（只记录，不执行）；
4. 若 unresolved 非空：
   - 无 `approval`：`_park_for_approval()` -> `WAITING_APPROVAL`，返回 `approval_required`；
   - `approval="skip"`：加入 `approval_skipped_step_ids`，进 planning；
   - `approval="retry"`：
     - `pending = unresolved - retry_consumed_step_ids`；
     - 空 -> 已 retry 过一次又崩，绝不第二次自动执行，继续停泊；
     - 非空 -> append `TOOL_RETRY_CONSUMED`，加入 `retry_consumed_step_ids` / `approval_retry_step_ids`，进 planning；
5. 重新规划重发同 id：
   - `approval_retry_step_ids` -> `retry=True, force=True` 允许执行一次；
   - `approval_skipped_step_ids` -> `skipped=True` 不执行副作用；
   - `unresolved_tool_ids` / `retry_consumed_step_ids` -> `blocked=True`，loop 在写 assistant turn 前停泊；
   - 已 settled 的结果 -> `replayed=True`，只写 `replayed` `TOOL_RESULT`，不重跑。

### 进程内 vs HTTP 边界

- Runtime：`HarnessRuntime.resume(run_id, human_input=None, *, approval: str | None = None)` 支持 `retry/skip`。
- HTTP：`harness_control/models.py:47 ResumeRequest` 只有 `human_input`；`app.py:283 resume_run()` 只传 `human_input`；`service.py:230 resume()` 只转发 `handle.runtime.resume(run_id, human_input)`。
- EdgePilot 代理同样只传 `human_input`。
- 结论：**`skip/retry` 目前只是 Runtime 进程内出口，HTTP 控制面未暴露审批恢复**；外部只能观察停泊状态或 `cancel`。这是 PARTIAL。

---

## 2.3 沙箱安全与影子 Git 工作空间

### Docker 安全参数

`OmniHarness/workspace/sandbox.py:189 _hardened_create_kwargs()`：

```python
{
  "image": spec.image,
  "command": ["sleep", "infinity"],
  "working_dir": spec.workdir,
  "environment": self._append_proxy_env(spec),
  "labels": labels,
  "volumes": {spec.volume_name: {"bind": "/data/workspaces", "mode": "rw"}},
  "network_disabled": spec.network_disabled,
  "mem_limit": limits.mem_limit,
  "memswap_limit": limits.memswap_limit,
  "pids_limit": limits.pids_limit,
  "cap_drop": ["ALL"],
  "security_opt": ["no-new-privileges:true"],
  "read_only": True,
  "tmpfs": {"/tmp": _TMPFS_OPTS},
}
```

- `workspace/models.py:53 SandboxSpec` 默认 `network_disabled=True`、`NetworkPolicy.mode="none"`，校验器拒绝不一致组合。
- `SandboxManager.create()`（`sandbox.py:217`）：`allowlist_proxy` 直接抛 `not_implemented`，不会先建容器。
- 容器标签 `omniharness.*`（managed/workspace/sandbox/created_at/last_used_at/ttl_sec/owner_pid/workdir/volume/image/network_policy）。
- `_touch()` 30s 节流更新 `last_used_at`；`restore()` 从标签重建；`reclaim_expired()` 按 `(now - last_used_at) > min(requested_ttl, spec.ttl_sec)` 回收；同 workspace 有活跃沙箱时不删卷。
- `workspace/docker-compose.engine.yml`：`workspace-engine` 通过 `docker-socket-proxy` 访问 Docker；`workspace_data` 挂 `/data/workspaces`，`harness_meta` 私有挂载、不进入沙箱。

### 路径防穿越

`OmniHarness/workspace/paths.py`：

- `_normalised_relative()`（`:120`）：统一 `\` 为 `/`；拒绝空、绝对路径、盘符；拒绝 `..` 段；拒绝 `.git` / `.harness_git`。
- `safe_relative_path()`（`:154`）：词法检查后 `realpath` containment；检查 `extra_denied`；`assert_no_symlink_components()` 逐段检查 symlink/reparse point。
- `assert_safe_leaf()`（`:170`）：写/删前二次 realpath + nofollow 检查（TOCTOU guard）。
- `nofollow_check()` POSIX `O_NOFOLLOW`；`unlink_nofollow()` 用 dir_fd 删除。

`SandboxManager._validate_exec_cwd()`（`workspace/sandbox.py:461`）：

1. 先在原始字符串按 `[\\/]` 切段拒绝任何 `..`（**在 resolve 之前**）；
2. 再 `Path(raw_cwd).resolve(strict=False)`，只允许 `<root>/<workspace_id>` 或 `<root>/.harness_worktrees/<workspace_id>`；
3. 路径存在时再 `assert_no_symlink_components(abs(root), absolute)`。

### 独立 `--git-dir` 影子仓库（`OmniHarness/workspace/snapshot.py`）

- `WorkspaceSnapshotter.__init__`：
  - `git_dir = metadata_root / workspace_dir.name`；
  - `hooks_dir = metadata_root / ".empty-hooks"`；
  - `FileLock(git_dir / "harness.lock")`；
  - 账本 `checkpoints.jsonl`、`replay.json`。
- `_git_env()`（`:63`）：`GIT_CONFIG_NOSYSTEM=1`、`GIT_CONFIG_GLOBAL=/dev/null`、`GIT_CONFIG_SYSTEM=/dev/null`、`GIT_TERMINAL_PROMPT=0`、`GIT_OPTIONAL_LOCKS=0`。
- `_git_command()`（`:76`）：`-c core.hooksPath=...`、`-c core.fsmonitor=false`、`-c core.attributesFile=/dev/null`；cwd 为空时 `--git-dir=<git_dir> --work-tree=<workspace_dir>`。
- `init()`：写 `info/exclude`，`git init`，配置 `user.email=harness@local`、`user.name=OmniHarness`，`git add -A` + `git commit -m baseline --allow-empty`。
- `create_checkpoint()`（`:226`）：持锁；重复 `step_id` 若 commit 仍是 HEAD 祖先 -> noop；否则 `git add -A` -> `git diff --cached --quiet` -> `git commit -m "checkpoint:<step_id>"`，`os.open(O_APPEND)` + `fsync` 追加账本。
- `_rollback_locked()`（`:346`）：`git reset --hard <commit>` + `git clean -fdx` 并排除 `.git`、`.harness_git`、`.harness_logs`、`.harness_worktrees`、`.harness_sync.db*`。
- `create_branch()`（`:303`）：`check-ref-format` + `_resolve_commit` + `git branch --force`。

---

## 2.4 Swarm 多 Agent 并发与 Worktree 合并闸门

### 分支与 Worktree（`OmniHarness/workspace/swarm_merge.py`）

- `worktrees_root = workspaces_root / ".harness_worktrees" / workspace_dir.name`。
- `create_agent_workspace()`（`:113`）：
  1. agent_id 正则 `^[a-zA-Z0-9_-]{1,64}$`；
  2. 持 `snapshotter.lock`；
  3. `base = current_head()` 或 `_resolve_commit(base_branch)`；
  4. `branch = agent/<id>`，`path = worktrees_root/agent-<id>`；
  5. 拒绝已存在 branch / worktree；
  6. `git worktree add -b <branch> <path> <base>`。
- `_assert_worktree_binding()`（`:182`）：`git rev-parse --git-common-dir` 必须等于 `snapshotter.git_dir`，防伪造 worktree。

### 租约

1. workspace-engine 路径锁：`POST /internal/v1/workspaces/{id}/swarm/merge`（`workspace/engine.py:1119`）持有 `with _workspace_lease(workspace_id):`（独占）。`WorkspaceRWLock`（`workspace/engine.py:123`）是进程内 `threading.Lock + readers set + writer token`；`_workspace_lease()`（`:498`）`finally` 释放；默认 `timeout=0`，冲突抛 `workspace_busy`。exec/文件同步/读用 `shared=True`，merge 独占。
2. 快照文件锁：`merge_agent_branch()` 内部 `with self.snapshotter.lock:`，覆盖 commit、merge、**整个 verify_cmd 验证周期**。

### 合并与回滚

`merge_agent_branch()`（`swarm_merge.py:284`）：

1. `_commit_agent_worktree()` 先提交 worktree 未提交改动；
2. 分支不存在 -> `branch_not_found`；
3. replay ledger key `(workspace, agent_id, head_hash)` 命中直接返回；
4. `pre = current_head()`；`head_hash == pre` -> `status="noop"`；
5. 有 `verify_cmd` 但无 `sandbox_manager` -> `status="error", message="sandbox_required", rolled_back=True`；
6. `git merge --no-ff <branch> -m merge:<agent_id>`：
   - 失败且有 unmerged 文件 -> 读取冲突块（前 16 KiB），`git merge --abort` + `git reset --hard pre`，返回 `status="conflict", rolled_back=True`；
   - 失败且无冲突 -> `merge --abort` + `reset --hard pre`，返回 `status="error"`；
7. 合并成功；若有 `verify_cmd`：
   - `_verify_in_sandbox()` 创建沙箱（`CI=true`、`HARNESS_VERIFY=1`），`exec_command(verify_cmd, cwd=workspace_dir)`，`finally` stop 沙箱；
   - 验证异常 -> `git reset --hard pre`，`status="error", rolled_back=True`；
   - 退出码非 0 -> `git reset --hard pre`，`status="verification_failed", rolled_back=True`；
8. 成功 -> `status="merged", merge_commit=commit`；
9. `cleanup_agent_workspace()`：`worktree remove --force` -> `worktree prune` -> `branch -D`。

---

## 2.5 Go 端云同步与防误删保护

### 先 bbolt 后 WebSocket

- `watcher.go`：debounce 计算最终 SHA-256；`REMOVE/RENAME` sha 为空；溢出/高水位触发 reconcile。
- `main.go`：watcher 事件 -> 有界 `events` channel（256）-> `loop.HandleEvent()`。
- `loop.go:206 HandleEvent()`：
  1. `isSuppressed()` 过滤云端刚写入的回环事件；
  2. 生成 UUID `eventID`；
  3. `Store.Append(store.Event{...})`；
  4. 成功后才 `sendPath()`。
- `store.go:171 Append()` 单 bbolt 事务：检查 `acks`/`events` 幂等；`NextSequence()` 写事件；更新 `files` 中 `SHA256`/`UpdatedAt`。
- 重连：`Pending()` 按 seq 重发；`resendExpired()` ACK 超时重发；`transport.Client` 的有界队列 + `inflight` 帧跨连接保留。

### `LastSyncedSHA256` 更新

`FileState`（`store.go:80`）：`SHA256`（本地当前）、`LastSyncedSHA256`（云端确认基线）、`AckRevision`、`Size`、`Mode`、`UpdatedAt`。

- `Append()` 只改 `SHA256`。
- `MarkAck()`（`store.go:253`）单事务：删除 pending event；`revision == 0 || revision >= AckRevision` 时更新 `LastSyncedSHA256 = sha`；推进 `AckRevision`；记录 `acks`；推进 `meta.local_revision`。**不改 `SHA256`**，避免旧 ACK 回退新 pending hash。
- `sendPath()`（`loop.go:702`）`base_sha256` 只取 `LastSyncedSHA256`。

### 防误删：ENOENT vs 读取异常

`Loop.BuildManifest()`（`loop.go:289`）：

- 根目录遍历失败且非 `os.IsNotExist` -> 直接返回错误，不生成 manifest；
- 子目录不可读且非 `IsNotExist` -> 加入 `unresolved` 并 `SkipDir`，其下文件不 tombstone；
- `blocked[rel]` -> 不读不上传不 tombstone，保留 `LastSyncedSHA256` 或省略；
- 文件读取失败：
  - `os.IsNotExist(readErr)` -> 缺失，后续可 tombstone；
  - 其他错误（权限/IO）-> 加入 `unresolved`，保留旧 hash；
- 遍历 `snapshot.Files` 中缺失路径：
  - `ignored` 跳过；
  - `blocked` / `unresolved` / `underUnresolvedDir` -> 保留 `LastSyncedSHA256` 或省略；
  - 否则才生成 `Deleted: true` tombstone。

### 入站写失败阻断与 fail-closed

- `store` bucket `blocked`：`PutBlocked` / `ClearBlocked` / `BlockedTombstones`。
- `handleInboundUpsert()`（`loop.go:1079`）：
  - 冲突检测 -> `preserveInboundConflict()` 备份本地到 `.local.conflict`；
  - `writeAtomic` 失败 -> 恢复备份、`PutBlocked(path)`、**不发 ACK**；
  - 成功 -> `ClearBlocked()`、`markSuppressed()`、`recordInbound()`、再 ACK。
- `handleInboundDelete()`（`loop.go:1205`）：
  - 删除失败（非 `IsNotExist`）-> 恢复备份、`PutBlocked`、不 ACK；
  - 成功 -> `ClearBlocked` 后 ACK。
- 出站 fail-closed：`sendPath()` 先读 `BlockedTombstones()`，读取失败直接返回；path blocked 则跳过 UPSERT/DELETE。
- `handleError()`：永久错误清 pending 并触发 `RequestReconcile()`；`sync_conflict` 先请求 reconcile 再清 pending。

### 云端网关

`workspace/sync_server.py`：

- `/ws/sync/{workspace_id}` 校验 token，按 `proto/sync_protocol.json` 校验消息；
- `HELLO` -> `_handle_hello()` -> `_plan_sync()` -> 返回 `RECONCILE` + 需要下发的 `UPSERT/DELETE`；
- `UPSERT/DELETE` 幂等：`SyncStore.get_applied_revision(event_id)`，命中直接回 ACK；
- 文件写入走 `EngineClient.apply_file_batch()`，成功后 `record_applied`、`update_revision`；
- 配额检查 `_check_workspace_quota()`；
- `CONFLICT` 记录 `conflicts` 表并回 ACK；
- `SYNC_ACK` 仅镜像 revision。

---

## 2.6 只读回放、控制面容灾与 EdgePilot 底座

### DETERMINISTIC_MOCK 只读隔离（`OmniHarness/eval/replayer.py`）

`TrajectoryReplayer.replay()`（`:783`）在 mock 模式：

- `_final_replay_spans()` + `_tool_index()` 建录制输出索引；
- `RecordedTools` 只返回录制输出，缺失抛 `replay_tool_output_missing`；
- `llm_mode="recorded"` 用 `RecordedLLM`，`live` 用 `_MeteredLLM`；
- 若注入 `mock_snapshotter_factory` 且 `mutates_workspace` 为 true -> 抛 `replay_workspace_not_isolated`；
- workspace 固定为 `_ReadOnlyReplayWorkspace(manifest.initial_commit)`（`:690`）：
  - `mutates_workspace = False`；
  - `init()`/`rollback_to_step()` no-op；
  - `current_head()` 恒为 `initial_commit`；
  - `create_checkpoint()` 返回 noop；
  - `rollback_to(target)` 只允许初始化时调用一次，之后（即使同 commit）抛 `replay_workspace_not_isolated`；
  - `create_branch()` 不建真实分支。
- 不调用 `snapshotter_factory`，不会改真实 workspace / 影子 Git。
- 对比 `final_state`、`final_output`（recorded LLM）、工具序列、token 总量等；`recovery_ms` 为准备耗时。
- `SANDBOX_LIVE`：控制面 `HarnessControlService.replay()`（`harness_control/service.py:307`）直接抛 `not_implemented`（409）；库/测试路径才可运行 `_replay_live()`（detached worktree，结束删除，并比对 `final_tree_hash`）。

### 控制面重启孤儿运行投影

`OmniHarness/harness_control/service.py`：

- `_handles: dict[str, _RunHandle]` 进程内（`:100`）。
- `get()` 无 handle 时查 `state_store.get_run(run_id)` -> `_persisted_view(row, with_snapshot=True)`；未知 -> 404。
- `list()` 合并在线 handles 与 `state_store.list_runs(limit)`，跳过已在线 run。
- `_persisted_view()`（`:764`）：
  - `_TERMINAL_PERSISTED_STATUSES = {COMPLETED, FAILED, INTERRUPTED}` 原样保留；
  - 其他非终态（或无法解析状态）一律投影为 `INTERRUPTED`；
  - 纯投影：不 append 事件、不写 snapshot、不写 idempotency；
  - `with_snapshot=True` 才读最新快照补 `current_step_id/budget/workspace_commit`。
- 控制接口 `pause/resume/cancel/interrupt` 走 `_handle()`，无本地 handle 返回 404；`replay` 也走 `_handle()`，重启后孤儿 run 无法通过控制面回放。
- 单进程假设、只读可见性，不是多 worker liveness。

### EdgePilot 底座核心代码

#### 1) ContextVar 租户隔离

- `backend/app/core/tenancy.py`：`_tenant_id: ContextVar[uuid.UUID | None]`；`set_tenant_id/reset_tenant_id/get_tenant_id`；缺失抛 `TenantNotSetError`。
- `backend/app/api/deps.py:19 get_current_user()`：JWT 取 `tid` -> `set_tenant_id` -> 用户查询并校验 `user.tenant_id == tid`，失败 reset。
- 服务层统一 `get_tenant_id()` 过滤。
- Worker：`backend/app/tasks/workflow_tasks.py:_execute_run()` 读 `WorkflowRun` 后 `set_tenant_id(run.tenant_id)`，`finally reset_tenant_id(token)`，防 worker 串租户；通过 `run_in_worker_loop()` 复用进程内事件循环。
- 跨平面：`HarnessService.control_workspace_id()` 用 `sha256(tenant_id:workspace_id)` 隔离控制面 workspace。

#### 2) `heartbeat_at` 租约抢占

- `WorkflowNodeRun.heartbeat_at`。
- `backend/app/workflow/engine.py:1238 _mark_running(row)`：单条条件 `UPDATE`，`WHERE status IN (pending,running,failed) AND (heartbeat_at IS NULL OR heartbeat_at < now - stale_after_s)`；成功才返回 True，否则调用方 `_NodeResult("busy")`。
- `_heartbeat_loop()`（`:1218`）：每 `heartbeat_interval_s = max(5, stale_after_s/3)` 用独立 `heartbeat_factory()` 会话更新 `heartbeat_at`；`_start_heartbeat/_stop_heartbeat` 管理生命周期。
- `backend/app/services/run_service.py:610 find_stale_runs()`：对 `running` 的 `WorkflowRun` 左连接 `WorkflowNodeRun`，`GROUP BY run`，`HAVING max(coalesce(heartbeat_at, run.started_at, run.created_at)) < cutoff`。
- Celery Beat 每 30s `workflow.requeue_stale_runs` -> `enqueue_stale_runs()` -> `enqueue_workflow_run()`。
- Worker `task_acks_late=True`、`prefetch=1`；审批节点也先 `_mark_running()` 再写 `waiting_approval`。

#### 3) YOLO11n 三重 SHA 校验

1. **权重 SHA**：`vision-service/app/model.py:15 sha256_file()`、`ModelRegistry.weights_sha256`（`:42`）、`model_version = f"{model_name}-{sha[:12]}"`；artifact `model.weights_sha256` 记录。
2. **视频 SHA / 指纹**：上传 `vision_storage.py` 流式 sha256；`vision_task_service.py:62 fingerprint()` 包含 `tenant_id + video_sha256 + model_key + model_version + conf + target_samples + frame_stride + zones`；`VisionTask.video_sha256` 派发时传 `VisionClient.create_job`，artifact `video.sha256` 记录。
3. **结果证据链**：
   - `vision-service/app/jobs.py:269-285`：`_write_json_atomic(tmp -> os.replace)` 先落盘；计算 `result_sha256 = artifact_digest(artifact)`（canonical JSON SHA-256）与 `result_file_sha256 = sha256_file(result_path)`；连同 `result_bytes`、`result_schema_version` 写入状态后才置 `completed`。
   - `backend/app/services/vision_result_service.py:226 _read_verified()` 要求四个字段齐全，再 `storage.read_artifact()` 校验：
     1. 文件大小 == `result_bytes`；
     2. 文件字节 SHA-256 == `result_file_sha256`；
     3. JSON 可解析、`schema_version` 匹配期望与当前版本；
     4. 重新计算 `artifact_digest(artifact)` == `result_sha256`；
     5. `frames` 非空；
   - 任一失败 -> `_mark_failed()`，任务置 `failed`，trace 关闭。
   - 入库顺序：`VisionResult` -> 事件 -> `completed` -> 触发联动。

---

# 第三部分：真实代码边界与“防踩坑”诚实清单

## 3.1 已完整闭环且有测试覆盖

### `tests/harness_control/` 覆盖点

| 测试文件 | 覆盖内容 |
|---|---|
| `test_run_api.py` | `/health` 匿名、鉴权必需、create 202 -> `INIT` -> `COMPLETED`、status 每次刷新 runtime、per-run workspace runtime 工厂、pause/resume/cancel 转发、interrupt 严格 body、未知 run 404、请求模型禁 extra、非法 config 在任何副作用前 422、后台异常/取消 -> FAILED 且 trace/sandbox 关闭一次、非终态结果保持 trace 打开、resume after suspension 只关一次 trace、cancel suspended run 关 trace failed、list 快照并发安全、resume 只转发 human_input、非 ASCII bearer 拒绝、错误 envelope 带 trace_id、sandbox 关闭幂等、active trace 选最新 open run、RunView 投影 step/budget/commit |
| `test_rehydrate.py` | `runs.trace_id` 持久化、旧 schema 自动加列、`list_runs(limit)` 取最新 N 再升序、重启后 list/get 走持久化投影、非终态孤儿投影 `INTERRUPTED`、WAITING_APPROVAL 孤儿投影 `INTERRUPTED`、终态保留、终态不重写、get 缺失 404、list bounded/离线、get 从 snapshot 补齐、读路径不写 events/snapshots、孤儿控制调用仍 404、并发 create 的 run 不被误投影、trace_id_for 读 store 异常吞掉 |
| `test_trace_workspace_api.py` | trace 父子环/自环/孤立环判 corrupt、span 树分组排序、坏 span 行 typed error、trace_reader 注入绕过磁盘、diff/checkpoints/rollback 转发、workspace_ops 未配置 503、replay 转发 mode/llm_mode、replay 未配置 503、未知 run/trace 404 |
| `test_production_wiring.py` | import 不因缺 env 构造对象、recorder 记录 initial/final commit、close 错误吞掉、close head 失败回退 None、`build_runtime` 注入预期端口、`create_production_app` 接线、HttpLLM OpenAI 响应映射与 typed error、legacy/malformed tool_calls、sync trace sink 元数据有界、无 trace no-op、recorder 失败吞掉、mock replayer 接线 |
| `test_run_view_runtime.py` | 真实 runtime 在 tool 边界后的 RunView 投影、未加载 run 只读 replay 不写、store corruption 向上抛出 |
| `test_runtime_tools.py` | 5 个 harness 工具列表、exec 转发 cmd/timeout、checkpoint 使用 ctx.step_id、rollback 转发、未知工具 fail-closed、sandbox 错误映射 `execution_failed`、write_file 拒绝 `..`、非零 exit 不 ok |
| `test_workspace_http.py` | EngineWorkspace 路径/body/鉴权、错误 envelope 映射、5xx -> retryable、checkpoint 路由、EngineSandbox 懒创建/exec/kill/stop、rollback_commit 新路由、branch 合约、close 只 kill+stop 一次、无 sandbox no-op、kill 忽略传入 id、workspace_id 正确拼接 |

### 其他 OmniHarness 测试面

按测试函数定义数量粗略统计（`grep '^def test_|^async def test_'`）：

- `tests/runtime/`：约 165 个测试函数。覆盖 `test_state_machine.py`、`test_crash_resume.py`、`test_governance.py`、`test_idempotency.py`、`test_barge_in.py`、`test_pause_resume_cancel.py`、`test_interrupt_contract.py`、`test_compaction.py`、`test_state_store.py`。
- `tests/workspace/`：约 117 个。覆盖 `test_paths.py`、`test_snapshot.py`、`test_swarm_merge.py`、`test_sandbox.py`、`test_sandbox_docker.py`、`test_engine_api.py`、`test_models.py`、`test_logging.py`、`test_smoke.py`。
- `tests/sync/`：约 121 个。覆盖 `test_protocol.py`、`test_gateway.py`、`test_gateway_reconcile.py`、`test_sync_store.py`、`test_engine_client.py`。
- `tests/eval/`：约 97 个。覆盖 `test_recorder.py`、`test_replayer_mock.py`、`test_replayer_live.py`、`test_regression.py`、`test_runtime_annotations.py`。
- Go `cmd/edge-daemon` 各子包有 `*_test.go`（watcher/transport/syncloop/store/reconciler/main）。
- EdgePilot：`backend/tests/integration/test_harness_workflow.py` 覆盖 `harness_task` 完成/失败/WAITING_APPROVAL 收敛与 validator；`backend/tests/integration/test_harness_tools.py` 覆盖 `HarnessToolGate` 门禁（在测试路径）。

### 已知测试债（要诚实说）

`tests/runtime/test_state_store.py` 仍按旧表面断言：

- 第 166 行 `set(row) == {"run_id","status","config","created","updated"}`，而当前 `SQLiteStateStore.list_runs()`（`state_store.py:465`）返回还包含 `"trace_id"`；
- 第 238 行 `StateStore` Protocol 表面断言缺少 `get_run`，而当前 `StateStore`（`state_store.py:101`）已有 `get_run`。

所以默认套件并非全绿，这是测试断言维护滞后，不是运行时逻辑失败——面试时不要声称“全量测试全绿”。

## 3.2 单机 / Mock 简化 / 未接线点

### 控制面与运行时

1. **`HARNESS_ENABLED` 默认关闭**：`backend/app/core/config.py:68` 默认 `False`；`/api/v1/harness/*` 在 `harness.py:45` 直接 404 `harness_disabled`，不构造 HTTP 客户端。`harness_task` 执行器虽然可被懒加载，但 `HarnessService.create()`（`harness_service.py:215`）会 `_enabled()` 检查并拒绝控制面调用。
2. **HTTP 审批缺口**：`ResumeRequest` 只有 `human_input`；`skip/retry` 仅 `HarnessRuntime.resume(..., approval=...)` 进程内能力，控制面 HTTP 未暴露。
3. **`harness_task` 不接审批**：`workflow/engine.py:1020` 明确把所有非 `COMPLETED`（含 `WAITING_APPROVAL`）收敛为节点失败，避免生成无 `approvers/expires_at` 的无法处理等待。
4. **控制面单进程**：`_handles` 仅内存；重启后非终态 run 只读投影 `INTERRUPTED`；pause/resume/cancel/interrupt/replay 在无本地 handle 时 404；有多 worker 时无法判断其他进程持有者的 liveness。
5. **`SANDBOX_LIVE` 不对控制面开放**：`HarnessControlService.replay()` 对 `SANDBOX_LIVE` 抛 `not_implemented`（409）；库/测试路径可用。
6. **Mock 回放是只读替身**：`_ReadOnlyReplayWorkspace` 不碰真实工作区；这不是“真实沙箱回放”。
7. **SQLite 单机存储**：`SQLiteStateStore` 单连接 + 进程内 `RLock`，不是分布式事务；`SyncStore` 也是 SQLite WAL。
8. **同步 token 失败即启动失败**：`_build_sync_gateway()` 缺 `HARNESS_SYNC_TOKEN` 且未 `HARNESS_ALLOW_INSECURE=1` 时抛 `RuntimeError`。
9. **未实现项**：`allowlist_proxy` 抛出 `not_implemented`；`files/batch` 顺序应用、非原子；无 checkpoint/对象 GC；`ContextCompactor` 的 summarizer 不进 `BudgetGuard`；控制面/引擎/sync 无请求级限流。
10. **边缘 daemon 限制**：不生成/应用 `unified_diff`，只 `full`/`chunks`；bbolt 单进程文件锁 1s 超时，第二进程打开失败；blocked 只能靠后续成功入站写清除。
11. **Swarm 合并同步持锁**：merge 路由持 workspace 独占租约 + `snapshotter.lock` 覆盖整个验证周期，长验证会阻塞其他 exec/sync；没有队列或独立验证沙箱池。workspace 租约是进程内锁，不是跨实例锁。

### EdgePilot 侧

1. **默认工具注册链未包含 harness 工具**：`backend/app/tools/registry.py:get_default_registry()` 只调用 `register_builtins()`，注册 `backend/app/tools/builtin` 的 9 个内置工具；`backend/app/harness/tools.py:540 register_harness_tools()` 的 docstring 明确“当前没有生产调用者”，`grep` 也只在测试里调用。因此 EdgePilot 主链路的 Agent registry 不包含 `harness.*`。
   - 注意不要混淆：**OmniHarness 自己的生产 runtime** 通过 `harness_control/tools.py:SandboxToolRegistry` 注入了 5 个 `harness.*` 工具（`production.py:279`），这一侧是接好的。
2. **MQTT 投递语义缺口**：`edge-agent/edge_agent/mqtt_client.py` 在 paho 入队并 `rc=0` 后立即 ack outbox，不等待 PUBACK；`backend/app/messaging/mqtt/client.py` 有界队列默认 1000，满时丢弃并计数；`MqttService` 上游固定 `tenant_id = settings.tenant_default_id`。
3. **前端现状**：
   - `web/src/views/RunDetail.vue:33` 注释明确“后端没有运行级 WebSocket，这里明确使用轮询而非实时推送”，3s 轮询，带 `pollInFlight`、`stateVersion` 防并发/过期覆盖。
   - `web/src/stores/vision.ts` 同样是 `setInterval` 轮询视觉任务。
   - `web/src/views/HarnessInspector.vue` 是加载 + 手动 refresh/操作，不自动轮询。
   - 后端存在 SSE：`backend/app/observability/api/traces.py:113 GET /api/v1/observability/traces/{trace_id}/stream`（`observability/sse.py:54 stream_trace_events`，先 PG 历史再 Redis 实时），但 `web/src` 中没有 `EventSource` 消费者，实时流主要通过该 SSE 端点提供给外部/后续接入。
4. **Vision 现状**：
   - `VisionResultService._read_verified()` 的证据链校验完整（大小 + 文件 SHA + schema + canonical SHA + frames 非空）；但 `vision-service/app/auth.py:require_token` 在 `VISION_SERVICE_TOKEN` 为空时直接放行（本地开发模式）。
   - 推理是视频文件上传后抽帧 CPU YOLO11n，不是 RTSP 实时流。
5. **其他已知边界**（README 4.4 与源码一致）：登录/刷新限流未挂路由；`/health` 只探活；`/metrics` 无鉴权；租户是应用层 `tenant_id` 过滤而非 PG RLS；CSI/离线包/CI 覆盖等交付限制，面试时如被问到可直接承认。

## 3.3 架构权衡话术：为什么 SQLite / bbolt，不直接上分布式存储？

### 面试回答模板（30~60 秒）

> “这不是‘不懂分布式’才用 SQLite/bbolt，而是按当前交付形态做的显式 MVP 权衡：  
> 1）运行时是单机单进程、单 workspace 的 agent 执行体，核心诉求是**本地事务一致性与零外部依赖**。SQLite WAL 把 `run_events` 追加和 `runs` 投影放在同一事务里，快照作为派生表，事件流是唯一事实；这在单机上用最小复杂度实现了可审计、可恢复。  
> 2）边缘 daemon 与云端天然间歇连接，bbolt 是嵌入式、单写多读、带事务和 `fsync` 语义的单文件数据库，适合‘先持久化待发事件，再通过 WebSocket 发送’的 WAL outbox，不要求边缘节点运维数据库。  
> 3）我们保留了 `StateStore` Protocol、`SyncStore`、`WorkspaceEngineClient`、`HarnessRuntime` 等 seam，所以换存储是替换适配器，不是重写业务逻辑。  
> 代价也很清楚：控制面 handle 是单进程的，workspace lease 是进程内锁，SQLite/bbolt 不跨节点，所以当前不宣称多 worker 高可用。”

### 规模扩大 100 倍时的演进路线（按依赖顺序）

1. **状态存储换分布式**：把 `StateStore` 适配到 PostgreSQL/分布式 SQL，`run_events` 用 `(run_id, seq)` 唯一 + 事务或 per-run advisory lock/optimistic seq；`run_snapshots` 放大对象；`idempotency_keys` 加 TTL/归档。若事件吞吐更高，可把事件流换 Kafka/NATS JetStream + 冷存储，但保持“事件是事实、快照可重建”。
2. **控制面多 worker**：`_handles` 换租约/心跳注册表（DB 或 Redis），区分本进程持有/他进程持有/失联；run 调度与执行拆开；状态读取走事件流/缓存，前端用 SSE/WebSocket 推送替代轮询；`run_not_found` 与 `INTERRUPTED` 投影语义保留并加 owner 字段。
3. **workspace 执行层**：workspace-engine 按 workspace 做 sticky routing 或分布式租约 + fencing token；长验证从持锁同步改为合并队列 + 独立验证工作区/沙箱池；Git 对象存储/快照放对象存储；并发写用 version/fencing 防旧持有者。
4. **Sync Gateway**：`SyncStore` 换 PG（或 PG + Redis 缓存），connection manager 用 pubsub 跨实例广播；按 workspace 分片；冲突表与配额检查放到事务/原子计数；边缘 bbolt 保持不变（单机边缘正确性优先）。
5. **预算与配额**：多租户共享配额时把 `BudgetGuard` 的 reservation 放中心账本（DB row + 过期回收 + 租约），保留 reservation_id 幂等释放语义。
6. **可观测性**：Trace 元数据与对象存储分离，采样/归档策略；跨进程传播保留 W3C `traceparent` 思想（代码中已有 `observability/propagation.py`）。

关键原则：**不要先换成“更分布式”但丢失事件流/幂等/审批语义；先扩 seam，再用租约、fencing、幂等键守住一致性。**

---

# 第四部分：关键架构决策（ADR）问答卡

## ADR-1：事件溯源 + 快照 vs 可变状态表

| 维度 | 事件溯源 + 快照（当前实现） | 常见替代：直接更新 `runs.status/messages` |
|---|---|---|
| 为什么选 | 每次状态转移先写不可变事件 `STATE_CHANGED`，附 `seq`；快照只是恢复加速，事件是唯一事实 | 实现简单、读快，但崩溃/并发下难以证明“工具副作用是否发生” |
| 一致性 | 事件与 `runs` 投影同事务；恢复校验 `seq` 连续、快照 seq 存在、尾部从 `snapshot_seq+1` 开始，否则 `state_store_corrupt` | 容易半更新；出问题只能猜 |
| 回放/审计 | `_replay_state()` 可重建，rewind 按事件 seq 截断，Trace 可回放 | 历史不可追溯 |
| 代价 | 事件表增长、需要快照/GC；写放大 | 简单场景更省事 |
| 面试一句话 | “为了让崩溃恢复和 replay 有可证明的事实基础，我选择事件流为 truth，快照为派生加速；一致性靠同事务 + 恢复校验，不靠乐观猜测。” |

## ADR-2：未决工具停泊 `WAITING_APPROVAL` vs 自动重试 / 直接失败

| 维度 | 停泊 + skip/retry（当前实现） | 替代 A：自动重试 | 替代 B：直接 FAILED |
|---|---|---|---|
| 为什么选 | `TOOL_REQUEST` 落盘后、`TOOL_RESULT` 未落盘时，副作用是否发生未知；非幂等工具重放可能写两次/跑两次 | 对非幂等动作不安全，可能重复副作用 | 丢失可继续性，需要人工重新跑整段 |
| 实现关键 | `TOOL_REQUEST` 前加 `unresolved_tool_ids` 再写 `EXECUTING_TOOL` 快照；恢复时合成 `interrupted_unknown` stale 结果；`retry` 用 `TOOL_RETRY_CONSUMED` 只放行一次，`skip` 用 `interrupted_unknown` 保持对话平衡 | 需要服务端幂等键/事务；当前工具并非都幂等 | 简单但业务不可恢复 |
| 代价/边界 | HTTP 控制面未暴露 `approval`，只有进程内 Runtime 出口；`harness_task` 遇 WAITING_APPROVAL 收敛为失败 | 无法给出通用 exactly-once 保证 | 运维成本高 |
| 面试一句话 | “结果未知时我宁可停泊到人，也不把失败自动变成隐式重试；`skip/retry` 的一次性消费写进事件流，保证重试也只放行一次。” |

## ADR-3：`--git-dir` 影子仓库 vs 每次全量拷贝 / 工作区内 `.git`

| 维度 | 影子 Git 仓库（当前实现） | 替代 A：目录全量拷贝快照 | 替代 B：直接用工作区内 `.git` |
|---|---|---|---|
| 为什么选 | 工作区只存业务文件，Git 对象/历史在私有 `metadata_root`；快照只存增量，rollback 用 `reset --hard` + `clean -fdx`，diff 由 Git 原生完成 | 每次拷贝空间/时间开销大，难以 diff | 宿主/Agent 的 hooks、attributes、fsmonitor 会影响快照；Agent 删 `.git` 会破坏历史 |
| 隔离措施 | `GIT_CONFIG_NOSYSTEM=1`、`GIT_CONFIG_GLOBAL/SYSTEM=/dev/null`、空 hooks、`core.fsmonitor=false`、attributes 指向 `/dev/null`；`git_dir` 不挂进沙箱 | 隔离但无历史 | 需要额外清理，仍可能污染 |
| 代价 | 依赖 Git 可用；`checkpoints.jsonl` 追加无 GC；窗口路径/权限需防逃逸 | 无依赖但重 | 简单但不安全 |
| 面试一句话 | “用外置 `--git-dir` + `--work-tree` 把引擎历史从 Agent 可写工作区剥离，既获得 Git 的增量快照/diff/回滚，又不让仓库配置和 hooks 成为攻击面。” |

## ADR-4：Git Worktree 合并闸门 vs 文件锁 / 原地分支

| 维度 | Worktree + merge gate（当前实现） | 替代 A：文件锁 | 替代 B：在共享工作区原地切分支/改文件 |
|---|---|---|---|
| 为什么选 | 每个 Agent 在独立 worktree + `agent/<id>` 分支上工作，互不覆盖；合并时统一 commit、`merge --no-ff`、必要时在**全新沙箱**跑 verify，失败 `reset --hard pre` 原子回滚 | 文件锁只能防并发写，不能提供分支隔离、冲突块、验证回滚 | 无法并行多 Agent，容易互相踩文件 |
| 实现关键 | `git worktree add -b agent/<id>`；`_assert_worktree_binding()` 防伪造；`merge --no-ff`；冲突 `merge --abort` + `reset --hard pre`；verify 非零/异常同样 reset | 简单但表达力弱 | 简单但不可并发 |
| 代价 | 路由持 workspace 独占租约 + 快照锁直到 verify 结束；长验证阻塞其他写；单机锁不是分布式 | 无法语义化冲突 | 不适合多 Agent |
| 面试一句话 | “Worktree 把并发隔离和合并语义交给 Git，验证失败回滚到 `pre`；代价是长验证期间持独占租约，所以我把它列为下一步队列化/独立验证工作区演进项。” |

## ADR-5：Go 端侧 bbolt 预写日志 vs 直接 WebSocket 发送 / 其他嵌入式库

| 维度 | bbolt WAL outbox（当前实现） | 替代 A：直接发 WebSocket | 替代 B：SQLite / LevelDB |
|---|---|---|---|
| 为什么选 | 端云链路间歇断网；先 `Append` 落 bbolt 再发送，重连后 `Pending()` 补发；单文件事务、无 CGO、单写多读，适合边缘单进程 | 断网即丢，无法保证至少一次 | SQLite 也适合但 Go 侧需 CGO/驱动选择；LevelDB 无事务语义/并发写更复杂；bbolt 的纯 Go、事务和 `fsync` 更契合 |
| 防误删保护 | `blocked` bucket + `LastSyncedSHA256` 基线；ENOENT 才 tombstone，权限/IO 错误保留旧 hash；入站写失败阻断、不 ACK、fail-closed | 需另造状态 | 需自己实现等价保护 |
| 代价 | 单进程锁（第二进程 1s 打开失败）；本地状态增长无自动 GC；只收发 `full/chunks` | 不可靠 | 运维/依赖复杂度更高 |
| 面试一句话 | “边缘正确性优先于传输便利：bbolt 做持久 outbox，发送只是投递；`LastSyncedSHA256` 是云端确认基线，读失败绝不误判成删除。” |

---

## 附：面试速答清单（10 条）

1. 状态机白名单：`runtime/engine.py:89`；非法边 `illegal_state_transition`；特殊停泊不伪造 `STATE_CHANGED`。
2. 先事件后快照：`append_event` 事件 + `runs` 投影同 SQLite 事务；快照独立表、恢复校验连续 seq。
3. 取消顺序：标记 -> `task.cancel()` -> 立即 `kill_process_group` -> `asyncio.wait(timeout=1.0)`，防卡死。
4. 预算：`consumed + reserved + reserve` 检查；`reservation_id` 精确释放；迟到回调 no-op；`restore()` 清空未完成预留。
5. 未知工具：`unresolved_tool_ids` 随 `EXECUTING_TOOL` 快照落盘；恢复合成 `interrupted_unknown`；`skip/retry` 一次性消费；HTTP 未暴露 approval。
6. 沙箱：`cap_drop ALL`、`no-new-privileges`、`read_only`、`tmpfs /tmp`、`network_disabled`；`_validate_exec_cwd` 先拒 `..` 再 resolve。
7. 影子 Git：`--git-dir/--work-tree` + 空 hooks + 禁全局配置；`checkpoints.jsonl` 追加 fsync；rollback `reset --hard` + `clean -fdx` 排除元数据。
8. Swarm：`agent/<id>` + worktree；`merge --no-ff`；冲突/验证失败 `merge --abort` / `reset --hard pre`；路由独占 `_workspace_lease` + 快照 FileLock。
9. Go 同步：`HandleEvent` 先 `Store.Append` 再 `sendPath`；`MarkAck` 更新 `LastSyncedSHA256` 且不回退 `SHA256`；ENOENT vs 权限错误区分；blocked 入站失败阻断 + 出站跳过。
10. 只读回放/容灾：mock 用 `_ReadOnlyReplayWorkspace` 不碰真实 workspace；控制面重启无 handle 的非终态 run 投影 `INTERRUPTED`；EdgePilot `ContextVar` + `_mark_running` 条件 UPDATE + vision 字节 SHA/canonical SHA/schema 校验。
