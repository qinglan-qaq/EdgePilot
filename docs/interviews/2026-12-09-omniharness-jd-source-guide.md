# MossCreate「AI Agent Harness 工程师」面试源码导读

- **候选人**：李响
- **目标岗位**：MossCreate（模思）AI Agent Harness 工程师（Workspace / 端云协同 / 云端 Swarm）
- **导读范围**：`OmniHarness/` 的 runtime、workspace、harness_control、cmd/edge-daemon、eval、tests/harness_control；EdgePilot 的 workflow、agents、observability、tenancy、messaging/mqtt、rag、vision-service
- **文档用途**：面试前对照真实代码复习模块结构、执行链路、边界事实与 v2 演进话术

> 阅读口径：本文只引用当前仓库真实存在的类、函数、字段与测试；不把 PARTIAL 或未接线能力写成已完成。`tests/harness_control` 的 92 个用例是当前实际收集数量，不代表全仓所有测试的通过状态。

---

## 1. JD 五大维度与核心模块全景

| JD 维度 | 核心路径 | 核心类 / 结构体 | 关键函数 / 方法 |
|---|---|---|---|
| **1. Agent Harness 运行时** | `OmniHarness/runtime/engine.py`、`state_store.py`、`governance.py`、`idempotency.py`、`barge_in.py` | `HarnessRuntime`、`RunState`、`SQLiteStateStore`、`BudgetGuard`、`IdempotentToolWrapper`、`DuplexInterruptController` | `start()`、`resume()`、`_continue()`、`_call_tracked()`、`_settle_interrupted_tool()`、`_park_for_approval()`、`_replay_state()`、`_transition_locked()`、`_save_snapshot()`；`append_event()`、`load_events()`、`save_snapshot()`、`claim_idempotent()`；`check_llm()`、`record_llm_usage()`、`release_llm()` |
| **1'. EdgePilot 业务工作流** | `backend/app/workflow/engine.py`、`backend/app/services/run_service.py`、`backend/app/tasks/workflow_tasks.py` | `WorkflowEngine`、`EngineResult`、`RunService` | `_mark_running()`、`_run_with_retries()`、`_execute_approval()`、`_close_approval_span()`；`RunService.create()`、`decide()`、`expire_waiting_approvals()`、`find_stale_runs()`；`execute_run`、`scan_approval_timeouts`、`requeue_stale_runs` |
| **2. Workspace 与沙箱** | `OmniHarness/workspace/sandbox.py`、`snapshot.py`、`engine.py`、`swarm_merge.py`、`paths.py` | `SandboxManager`、`WorkspaceSnapshotter`、`SwarmWorkspaceCoordinator`、`WorkspaceRWLock` | `create()`、`_hardened_create_kwargs()`、`exec_command()`、`kill_process_group()`、`reclaim_expired()`；`init()`、`create_checkpoint()`、`rollback_to_step()`、`create_branch()`；`create_agent_workspace()`、`merge_agent_branch()`、`_verify_in_sandbox()` |
| **3. 端云协同** | `OmniHarness/cmd/edge-daemon/`、`OmniHarness/workspace/sync_server.py`、`sync_store.py`、`proto/sync_protocol.json` | Go：`Loop`、`Store`、`Watcher`、`Client`、`Plan`、`Conflict`；Python：`SyncGateway`、`SyncStore` | Go：`Open()`、`Append()`、`MarkAck()`、`PutBlocked()`、`BlockedTombstones()`、`HandleEvent()`、`sendPath()`、`handleInboundUpsert()`、`handleInboundDelete()`、`handleAck()`、`handleError()`；Python：`handle_message()`、`_apply_batch()`、`notify_cloud_change()` |
| **4. 云端 Swarm** | `OmniHarness/workspace/swarm_merge.py`；`backend/app/agents/supervisor.py` | `SwarmWorkspaceCoordinator`、`AgentWorkspace`、`MergeResult`；`Supervisor`、`SupervisorLimits`、`_RunBuffer` | worktree/merge 相关函数；Graph 的 `plan`、`agent`、`assess`、`finalize` 节点，`_route_after_plan()` 的 `Send` 扇出 |
| **5. 可观测性与评估** | `OmniHarness/eval/recorder.py`、`replayer.py`、`regression.py`；`backend/app/observability/` | `TraceRecorder`、`TrajectoryReplayer`、`RecordedTools`、`_ReadOnlyReplayWorkspace`；`Tracer`、`EventCollector`、`BatchWriter`、`LiveLayer` | `start_trace()`、`span()`、`record_event()`；`replay()`、`_tool_index()`；`emit()`、`put_nowait()`、`_write_with_retry()`、`write()`、`publish_many()` |
| **横切：多租户与安全** | `backend/app/core/tenancy.py`、`repositories/base.py`、`core/config.py`、`worker.py` | `ContextVar("tenant_id")`、`BaseRepository`、`Settings` | `get_tenant_id()`、`set_tenant_id()`、`select()`、`count()`、`get_or_404()`；`validate_secret_settings()`、`_init_worker_process()` 的 `SystemExit(1)` |

### 1.1 运行时与工作流的关键符号

**OmniHarness Runtime**

- `RunState`：`INIT / PLANNING / EXECUTING_TOOL / OBSERVING / INTERRUPTED / WAITING_APPROVAL / COMPLETED / FAILED`。
- `_LEGAL_TRANSITIONS`：显式状态白名单，非法边抛 `illegal_state_transition`。
- `unresolved_tool_ids`：已写 `TOOL_REQUEST`、尚未落 `TOOL_RESULT` 的 step 集合；崩溃恢复时用于停泊。
- `TOOL_RETRY_CONSUMED`：`approval="retry"` 一次性消费的持久事件。
- `_CANCEL_CHILD_TIMEOUT = 1.0`：取消子任务后等待的上限。
- `_TERMINAL_PERSISTED_STATUSES = {COMPLETED, FAILED, INTERRUPTED}`：控制面持久化投影的终态集合。

**EdgePilot Workflow**

- `workflow_node_runs.heartbeat_at` + `attempt`：节点租约的实际状态；没有 `owner` / `lease_expires_at` 列。
- `_mark_running()`：条件 `UPDATE` 抢占，`rowcount == 1` 才执行。
- `heartbeat_factory`：Celery worker 注入独立 session factory，心跳用独立会话续租。
- `_close_approval_span()`：审批恢复时按原 `started_at` 重建 span，使 duration 覆盖人工等待。
- `WorkflowEngine._run_with_retries()`：超时用 `asyncio.wait_for`，重试默认 `agent` / `tool` 最多 2 次，退避 `min(16, 4^n)`。

---

## 2. 四条核心执行链路

### 链路 A：五步循环 + 事件溯源 + 预算预留 + `TOOL_REQUEST` 未决停泊

```text
POST /api/v1/runs
  └─ create_app.create_run
      └─ HarnessControlService.create
          ├─ runtime_factory(workspace_id)
          ├─ trace_lifecycle.start(run_id, workspace_id, initial_commit)
          └─ asyncio.create_task(_execute)
                └─ HarnessRuntime.start(task, config, run_id, trace_id)
                    ├─ _configure_budget()
                    ├─ append_event("RUN_CREATED")
                    ├─ _transition(PLANNING)
                    │    ├─ _append_locked("STATE_CHANGED", ...)
                    │    └─ _save_snapshot()          # 先事件，后快照
                    └─ _continue()
                         ├─ _compact_context()
                         ├─ _check_llm()
                         │    └─ BudgetGuard.check_llm()
                         │         └─ reservation_id -> reserved_tokens
                         ├─ _append("LLM_REQUEST")
                         ├─ _call_tracked(llm.complete)
                         ├─ record_llm_usage(reservation_id)
                         │
                         ├─ 无 tool_calls:
                         │    ├─ _transition(COMPLETED)
                         │    └─ _finish("RUN_FINISHED", status=COMPLETED)
                         │
                         └─ 有 tool_calls:
                              ├─ BudgetGuard.check_tool()
                              ├─ _checkpoint_if_needed()
                              ├─ _append("TOOL_REQUEST")
                              ├─ unresolved_tool_ids.add(step_id)
                              ├─ _transition(EXECUTING_TOOL)
                              │    └─ _save_snapshot()  # 快照带上 unresolved_tool_ids
                              ├─ _call_tracked(_execute_tool)
                              ├─ _append("TOOL_RESULT")
                              ├─ unresolved_tool_ids.discard(step_id)
                              └─ _transition(OBSERVING)
```

**崩溃窗口与停泊**

```text
崩溃：TOOL_REQUEST 已落盘，TOOL_RESULT 未落盘
  └─ resume()
      └─ _replay_state()
          ├─ 校验 events 从 seq=1 连续
          ├─ 校验 snapshot_seq 存在且 tail 从 snapshot_seq+1 开始
          └─ 重建 unresolved_tool_ids
              ├─ 合成 stale=true / error_code=interrupted_unknown 的 TOOL_RESULT
              ├─ _park_for_approval() -> WAITING_APPROVAL
              └─ 不重新执行原工具

进程内审批出口：
  resume(..., approval="skip")  -> 不执行原副作用，回到 PLANNING
  resume(..., approval="retry") -> 只放行一次，写 TOOL_RETRY_CONSUMED
  HTTP /runs/{id}/resume        -> 只转发 human_input，不暴露 approval
```

**关键防御**

- `StateStore.append_event()` 在一个事务内分配 per-run `seq`；SQLite 使用 WAL。
- `_save_snapshot()` 在 `STATE_CHANGED` 之后写入，快照不会截取未完成事件。
- 预算预留按 `reservation_id` 精确释放；`record_llm_usage()` 收到已释放 ID 是 no-op，避免延迟回调误释放其他在途调用的配额。

### 链路 B：沙箱隔离 + Shadow Git 快照/回滚 + Swarm worktree 合并闸门

```text
Agent 工具调用
  └─ SandboxToolRegistry.execute()
      └─ EngineSandbox.exec_command()
          └─ POST /internal/v1/sandboxes/{sandbox_id}/exec
              └─ workspace.engine.exec_sandbox
                  └─ SandboxManager.exec_command()
                      ├─ 包装 /usr/local/bin/harness-exec
                      ├─ 记录 pgid 到 /tmp/harness/<exec_id>.pgid
                      ├─ 超时或取消：kill -KILL -- -<pgid>
                      └─ 输出上限 1 MiB，超时 exit=124

checkpoint
  └─ HarnessRuntime._checkpoint_if_needed()
      └─ EngineWorkspace.create_checkpoint()
          └─ POST /internal/v1/workspaces/{id}/checkpoints
              └─ WorkspaceSnapshotter.create_checkpoint()
                  └─ git --git-dir=<meta>/<ws> --work-tree=<ws> \
                         add -A; commit -m "checkpoint:<step_id>"

rollback
  └─ EngineWorkspace.rollback_to_step()
      └─ POST /internal/v1/workspaces/{id}/rollback
          └─ WorkspaceSnapshotter.rollback_to_step()
              └─ git reset --hard <commit>
                 git clean -fdx  # 排除 .git/.harness_git/.harness_logs/.harness_worktrees/.harness_sync.db*
```

**Swarm 合并闸门**

```text
POST /internal/v1/workspaces/{id}/swarm/agents
  └─ SwarmWorkspaceCoordinator.create_agent_workspace()
      ├─ snapshotter.lock（harness.lock 文件锁）
      └─ git worktree add -b agent/<agent_id> <path> <base>

POST /internal/v1/workspaces/{id}/swarm/merge
  └─ SwarmWorkspaceCoordinator.merge_agent_branch()
      ├─ _commit_agent_worktree()
      ├─ git merge --no-ff agent/<id> -m merge:<id>
      ├─ conflict -> git merge --abort + reset --hard <pre>
      ├─ _verify_in_sandbox()
      │    ├─ 新建沙箱
      │    ├─ env: CI=true, HARNESS_VERIFY=1
      │    └─ 非 0 -> reset --hard <pre>，status=verification_failed
      └─ 成功 -> status=merged，结果写入 replay.json
```

**关键防御**

- 沙箱固定 `cap_drop=["ALL"]`、`no-new-privileges`、`read_only`、`network_disabled=True`、`pids_limit=256`、`mem_limit=2g`；`allowlist_proxy` 在 `create()` 入口直接 `not_implemented`。
- 路径校验拦截 symlink/junction/reparse point、`..`、绝对路径、盘符和保留目录 `.git` / `.harness_git`。
- 影子 Git 使用外置 `--git-dir` + `--work-tree`，并关闭系统/全局配置、hooks、fsmonitor、attributes，避免 Agent 通过仓库 hooks/filter 影响 checkpoint。

### 链路 C：Go `edge-daemon` 端云同步与防误删状态机

```text
fsnotify watcher
  └─ debounce 200ms（CLI 50..2000ms）
      └─ Event{Path, Op, SHA256}
          └─ Loop.HandleEvent()
              ├─ 本地回声抑制：isSuppressed(path, sha)
              ├─ Store.Append()
              │    ├─ events bucket：pending event
              │    └─ files bucket：当前 sha256
              └─ sendPath()
                   ├─ BlockedTombstones()：blocked 路径直接跳过
                   ├─ base = files.last_synced_sha256
                   ├─ < 5 MiB -> UPSERT full
                   ├─ >= 5 MiB -> UPSERT chunks（256 KiB/块，18 块/帧）
                   └─ Transport.Send() -> WebSocket（队列 1024，帧上限 8 MiB）
```

**云端写入与 ACK**

```text
SyncGateway.handle_message()
  ├─ validate_message(schema)
  ├─ 路径 containment / workspace_id 校验
  ├─ UPSERT/DELETE -> engine.apply_file_batch()
  │    └─ engine 落盘后返回 revision
  ├─ SyncStore.record_applied(event_id, revision)
  └─ SYNC_ACK(applied_revision=revision)

daemon.handleAck()
  └─ Store.MarkAck(event_id, revision, sha)
       ├─ 删除 pending event
       ├─ revision >= AckRevision 才推进 last_synced_sha256
       └─ 记录 ackRecord，防旧 ACK 回退
```

**失败与防误删**

```text
入站写失败
  ├─ PutBlocked(path)
  ├─ 不发送 ACK
  └─ 后续 sendPath / DELETE 跳过该路径
       └─ 只有后续入站成功才 ClearBlocked()

manifest 构建
  ├─ os.IsNotExist(err) -> 真实删除，可形成 tombstone
  └─ 其他读错误 -> unresolved，不当作删除

断线/超时
  ├─ ACK 超时 5s -> 同一 msg_id 重发
  ├─ fsnotify overflow -> needs_full_reconcile=true -> HELLO
  └─ 本地回声抑制窗口 2s
```

**关键协议字段**

- `proto/sync_protocol.json`：`msg_id`、`event_id`、`workspace_id`、`device_id`、`revision`、`operation`、`path`、`sha256`、`base_sha256`、`patch_or_content`、`ack_msg_id`、`applied_revision`、`needs_full`。
- Go bbolt bucket：`meta`、`events`、`files`、`acks`、`conflicts`、`blocked`。
- Go 端只收发 `full` / `chunks`，不生成也不应用 `unified_diff`；网关可接受发送方的 `unified_diff` 并在失败时回退 `full`。

### 链路 D：控制面鉴权、重启后孤儿投影与 `DETERMINISTIC_MOCK` 回放

```text
GET /api/v1/runs/{id}
  └─ require_auth
      ├─ Authorization: Bearer <token>
      └─ hmac.compare_digest(value, HARNESS_CONTROL_TOKEN)

HarnessControlService.get()
  ├─ _handles 命中 -> 实时 _view()
  └─ 未命中且 state_store 存在
      └─ SQLiteStateStore.get_run(run_id)
          └─ _persisted_view()
              ├─ 终态 COMPLETED / FAILED / INTERRUPTED 原样返回
              ├─ 非终态（PLANNING / EXECUTING_TOOL / WAITING_APPROVAL ...）
              │    -> 投影为 INTERRUPTED
              ├─ 只读加载 latest snapshot（current_step_id / budget / workspace_commit）
              └─ 不写 events、不写 snapshots、不创建 runtime handle
```

**重启后的行为**

```text
控制面重启 -> _handles 为空
  ├─ GET /runs、GET /runs/{id}：可读，来自 runs 投影
  ├─ POST pause / resume / cancel / interrupt
  ├─ GET trace / diff
  └─ POST replay
       └─ 走 _handle() -> run_not_found（404）
```

**`DETERMINISTIC_MOCK` 回放**

```text
POST /api/v1/runs/{id}/replay
  └─ HarnessControlService.replay()
      ├─ SANDBOX_LIVE -> not_implemented（HTTP 409）
      └─ DETERMINISTIC_MOCK
          └─ TrajectoryReplayer.replay()
              ├─ 读取 manifest.json + spans.jsonl
              ├─ _tool_index()：按 (tool_call_seq, tool_name, args_hash) 建索引
              ├─ RecordedTools.execute()
              │    └─ 未命中 -> replay_tool_output_missing（不伪造）
              ├─ _ReadOnlyReplayWorkspace(initial_commit)
              │    └─ 不调用 live snapshotter、不修改源工作区
              ├─ HarnessRuntime.start()
              └─ 对比 final_state / final_output / tool_sequence / total_tokens
```

**关键边界**

- `RunView` 的 `trace_id` 来自 `runs.trace_id`；`workspace_commit` 来自 latest snapshot。
- `SANDBOX_LIVE` 仍可由库/测试直接调用，但控制面 `service.replay()` 在构造 replayer 前直接拒绝。
- 控制面单进程 `_handles` 是设计边界，不是多 worker liveness 检测。

---

## 3. 简历“明确边界”对照表

### 3.1 已实现且有测试覆盖

| 能力 | 代码事实 | 测试覆盖 |
|---|---|---|
| Runtime 五步循环 / 事件快照 / 崩溃恢复 | `HarnessRuntime.start/resume/_continue/_replay_state`；`SQLiteStateStore` WAL；快照只写状态边界 | `tests/runtime/test_state_machine.py`、`test_crash_resume.py`、`test_state_store.py` |
| 预算 / 幂等 / barge-in | `BudgetGuard`、`IdempotentToolWrapper`、`DuplexInterruptController`；`TOOL_REQUEST` 前置、`unresolved_tool_ids` 停泊 | `tests/runtime/test_governance.py`、`test_idempotency.py`、`test_barge_in.py`、`test_pause_resume_cancel.py` |
| 沙箱安全 / 路径 / TTL | `SandboxManager.create/_hardened_create_kwargs/exec_command/kill_process_group/reclaim_expired` | `tests/workspace/test_sandbox.py`、`test_paths.py`；真实 Docker 用例 `test_sandbox_docker.py` |
| Shadow Git / checkpoint / rollback / branch | `WorkspaceSnapshotter.init/create_checkpoint/rollback_to_step/create_branch` | `tests/workspace/test_snapshot.py` |
| Swarm worktree / merge gate | `create_agent_workspace`、`git merge --no-ff`、`_verify_in_sandbox`、失败回滚 | `tests/workspace/test_swarm_merge.py` |
| 端云同步 / 防误删 | `sync_server.py`、`sync_store.py`、Go `syncloop` + bbolt + WebSocket | `tests/sync/*`、`cmd/edge-daemon/**/*_test.go` |
| 控制面 / 重启后只读 | `HarnessControlService.get/list/_persisted_view`；`INTERRUPTED` 投影；控制动作 404 | `tests/harness_control` 当前收集 **92** 个用例：`test_run_api` 31、`test_rehydrate` 15、`test_production_wiring` 13、`test_run_view_runtime` 3、`test_runtime_tools` 8、`test_trace_workspace_api` 11、`test_workspace_http` 11 |
| 回放 | `TrajectoryReplayer.replay`、`RecordedTools`、`_ReadOnlyReplayWorkspace`；mock 持久化隔离 | `tests/eval/test_replayer_mock.py`、`test_replayer_live.py`、`test_recorder.py` |
| EdgePilot 租约工作流 | `WorkflowEngine._mark_running` 条件 UPDATE、独立心跳、审批挂起、span 回溯拼接 | `tests/integration/test_workflow_engine.py`、`test_workflow_approval_api.py`、`test_workflow_timeout.py` |
| EdgePilot 多 Agent / LLM | LangGraph `Send`、`SupervisorLimits`、`LLMClient` real/mock/auto、一次 schema 纠错重试 | `tests/unit/agents/test_supervisor_budget.py`、`test_supervisor_parallel.py`、`test_llm_client.py`；`tests/e2e/test_agent_flow.py` |
| EdgePilot 观测 / 租户 | `Tracer -> EventCollector -> BatchWriter`；`ContextVar + BaseRepository`；worker `SystemExit(1)` | `tests/unit/observability/*`、`tests/integration/repositories/test_tenant_filter.py`、`tests/unit/test_secret_policy.py` |
| 视觉 / 检索 | `vision-service` YOLO11n CPU；`HybridRetriever` FTS/trigram/RRF | `vision-service/tests/*`、`tests/integration` 视觉链路、`tests/unit/rag` |

### 3.2 架构预留 / 未接通边界与 v2 演进

| 边界项 | 代码现状 | 为什么是边界 | v2 落地方向 |
|---|---|---|---|
| **`allowlist_proxy`** | `SandboxManager.create()` 对 `allowlist_proxy` 直接抛 `not_implemented`；“allowlist_proxy is not implemented; use network=none” | 网络策略模型存在，但代理注入与域名白名单未完成；当前所有沙箱 `network=none` | 引入 egress proxy sidecar / CNI 网络策略，代理环境注入 + DNS allowlist + 连接审计；补正向网络测试 |
| **`SANDBOX_LIVE`** | `TrajectoryReplayer` 库路径可从 `initial_commit` 建 detached worktree 并真实重跑；`HarnessControlService.replay()` 对 `SANDBOX_LIVE` 直接 `not_implemented` | 控制面未接线，缺少租户配额、资源回收、权限与审计；当前只演示 deterministic mock | 控制面增加受控 replay endpoint：workspace 租约、临时 worktree、超时/配额、失败清理、审计与结果比对 |
| **Go 增量 `unified_diff`** | Go daemon 出站只发 `full`/`chunks`，入站只接受 `full`/`chunks`；网关自身可处理 `unified_diff` 并回退 full | bbolt 只保存哈希，不保存 base 内容，无法生成可信 diff；端侧也不应用 diff | bbolt 增加 base 内容/块摘要或从云端拉取 base；协议增加 diff 版本/校验；失败回退 full；对 diff 做 hash chain 与冲突检测 |
| **多副本存储 / 控制面 HA** | `SQLiteStateStore` 单连接 + 进程内 RLock；`HarnessControlService._handles` 进程内字典；无租约/心跳注册表 | 单进程、单 SQLite 文件，不能多副本写入；重启只读、控制动作 404 | 将 StateStore 外置到 PostgreSQL/分布式 KV；事件 `(run_id, seq)` CAS；控制面引入租约/心跳注册表与 leader election；同步网关单独部署 |
| **`register_harness_tools`** | 函数在 `backend/app/harness/tools.py`，只有测试调用者；默认 EdgePilot registry 不含 `harness.*`；OmniHarness 生产 runtime 使用自己的 `SandboxToolRegistry` | Agent 工具发现链路在 EdgePilot 主流程未接通；工具绑定 allowlist 也未在执行时强制 | 应用启动时按开关注册，绑定 Agent allowlist；工具执行前做权限/审计；补端到端“Agent 发现并调用 harness.*”测试 |
| **审批 HTTP 出口** | Runtime 支持 `resume(..., approval="skip"/"retry")`；`ResumeRequest` 只有 `human_input` | 崩溃停泊只能观察或 cancel，不能通过 HTTP 完成审批；审批语义未产品化 | 增加受控 `approval` 枚举、一次性消费与幂等键、审计；与工作流审批统一状态机 |
| **重启后控制动作** | `get/list` 有 StateStore 回退；`pause/resume/cancel/interrupt/trace/diff/replay` 无本地 handle 返回 404 | 设计上只保证只读可见性，不保证接管；`_handles` 不持久化 | 持久化 handle/lease 元数据；控制面多副本注册表；重连后按 run lease 决策是否接管 |
| **Edge outbox PUBACK** | `edge-agent` 在 paho `publish` 返回 `rc=0` 后立即 `Outbox.ack(seq)`；没有等待 PUBACK | 断线窗口可能丢消息；“至少一次”语义在 ack 时点不完整 | 用 paho `mid -> on_publish` 映射，PUBACK 后再删除 outbox；按 `msg_id` 幂等，服务端去重 |
| **RAG 向量 / 重排** | `NullEmbeddingProvider` / `NullRerankerProvider`；向量腿跳过，返回 `vector_unavailable` / `reranker_unavailable` | 真实 embedding/reranker 未接入；当前只有 FTS + trigram + RRF | 注入真实 embedding 服务与 reranker；维度/模型版本校验；离线评测与召回率回归 |
| **云端 Swarm 调度** | `SwarmWorkspaceCoordinator` 是单 workspace 的 Git worktree + merge gate；没有跨节点任务队列/放置策略 | “Swarm”当前是合并并发 Agent 的隔离与闸门，不是分布式算力调度 | 增加任务队列、workspace 放置、节点容量/租约、合并队列与验证 worker 池；与 Celery/队列解耦 |
| **审批 span 收口** | 批准恢复时 `_close_approval_span()` 会补关；驳回/超时路径不会调用它，span 仍停在 `waiting_approval` | 观测口径不完整，终态 trace 可能残留等待中的审批 span | 在 `RunService.decide(reject)` 与 `expire_waiting_approvals()` 统一关闭 approval span，并补 duration 断言 |

> 说明：以上“已实现”只表示代码路径与测试存在；“当前收集 92 个用例”不等于全仓所有测试都通过。真实 Docker、Go、chaos 与 vision/web 套件需要各自环境。

---

## 4. 面试时应优先报出的“硬符号”

- 运行时：`_LEGAL_TRANSITIONS`、`unresolved_tool_ids`、`TOOL_REQUEST`、`TOOL_RETRY_CONSUMED`、`_replay_state()`、`_park_for_approval()`、`reservation_id`、`_CANCEL_CHILD_TIMEOUT`。
- 工作流：`_mark_running()` 的条件 `UPDATE`、`heartbeat_at`、`attempt`、`resume_node_id`、`_close_approval_span()`、`workflow_runs` / `workflow_node_runs`。
- 沙箱：`cap_drop=["ALL"]`、`no-new-privileges`、`read_only`、`network_disabled`、`reparse point`、`--git-dir` / `--work-tree`、`git reset --hard` + `git clean -fdx`。
- 同步：`LastSyncedSHA256`、`AckRevision`、`PutBlocked()`、`BlockedTombstones()`、`ENOENT` vs read error、`needs_full_reconcile`、2s echo suppression、5s ACK timeout。
- 控制面：`hmac.compare_digest`、`_handles`、`_persisted_view()`、`_TERMINAL_PERSISTED_STATUSES`、`run_not_found` 404、`SANDBOX_LIVE -> not_implemented`。
- 观测：`EventCollector` 10000 队列、200 条/500ms、5 连续失败批次降级 `METADATA`、`BatchWriter` 单批事务、Redis `obs:live:{trace_id}`、15s SSE heartbeat。

---

## 5. 面试表达顺序建议

1. **先给结论**：EdgePilot 是业务控制面，OmniHarness 是 Agent 运行时；两者默认解耦，通过 `HARNESS_ENABLED` 代理集成。
2. **再给主链路**：工作流租约/审批 → LangGraph 编排 → 工具/沙箱 → Trace；或 OmniHarness 五步循环 → 事件/快照 → 工具 → checkpoint。
3. **主动给边界**：`allowlist_proxy`、`SANDBOX_LIVE`、Go diff、多副本、`register_harness_tools` 不掩饰，但要能说出 v2 落地路径。
4. **最后给取舍**：为什么选择事件溯源、为什么快照只在状态边界、为什么审批要释放 worker、为什么同步要 base/blocked tombstone/ACK 重发。
