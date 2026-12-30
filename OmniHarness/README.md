# OmniHarness

> 面向长任务、强交互与端云协同场景的独立 Agent 运行时与工作空间底座。它不依赖 EdgePilot 的业务模型，不预设跨进程自动接管或隐式重试语义；所有能力边界与未接线状态均按实现事实显式声明。

---

## 1. 项目定位与一句话核心价值

OmniHarness 把 Agent 执行中最难被业务代码正确处理的部分收敛为五个基础能力：**可重放的状态机、可回滚的工作区、可隔离的并发 Agent、可离线继续的端云同步、可确定性复放的轨迹**。

一句话：**让 Agent 的每一次工具副作用都有事件记录、有 checkpoint 可退、有沙箱可隔离、有边缘副本可继续，并能脱离模型做确定性重放。**

### 能力矩阵

| 能力 | 主要实现 | 当前状态 | 关键边界 |
|---|---|---|---|
| Runtime 执行循环 | [`runtime/engine.py`](runtime/engine.py)、[`runtime/state_store.py`](runtime/state_store.py)、[`runtime/governance.py`](runtime/governance.py) | 可用（单进程） | 崩溃中断的非幂等工具会停泊到 `WAITING_APPROVAL`，审批出口目前只在进程内 |
| Workspace 沙箱与版本快照 | [`workspace/sandbox.py`](workspace/sandbox.py)、[`workspace/snapshot.py`](workspace/snapshot.py)、[`workspace/engine.py`](workspace/engine.py) | 可用 | 网络只支持 `none`；`allowlist_proxy` 在创建时返回 `not_implemented` |
| 端云文件同步 | [`workspace/sync_server.py`](workspace/sync_server.py)、[`workspace/sync_store.py`](workspace/sync_store.py)、[`cmd/edge-daemon/`](cmd/edge-daemon/) | 可用 | 端侧只收发 `full` / `chunks`，不生成也不应用 `unified_diff` |
| Swarm 并发隔离与合并 | [`workspace/swarm_merge.py`](workspace/swarm_merge.py) | 可用 | 合并后在全新沙箱里跑验证；验证失败原子回滚 |
| 离线确定性回放 | [`eval/recorder.py`](eval/recorder.py)、[`eval/replayer.py`](eval/replayer.py) | `DETERMINISTIC_MOCK` 可用；`SANDBOX_LIVE` PARTIAL | 控制面 `POST /runs/{id}/replay` 拒绝 `SANDBOX_LIVE` |

它与 EdgePilot 是两个独立交付物：OmniHarness 提供运行时/工作空间/同步/回放，EdgePilot 通过 `HARNESS_ENABLED` 与 `/api/v1/harness/*` 代理接入；默认关闭，关闭时后端直接返回 `harness_disabled`（`backend/app/api/v1/harness.py`），二者没有代码级耦合。

> 文档口径：仅描述 `OmniHarness/` 下真实存在的实现，不引用未实测的 QPS、延迟或准确率；所有“已实现 / PARTIAL / 未接线”判断均可追溯到链接到源码的段落。

---

## 2. 整体架构与数据流

### 2.1 组件职责

| 组件 | 进程/部署 | 职责 | 不负责 |
|---|---|---|---|
| `harness_control` | 单进程 FastAPI，默认 `:8100` | Run API、单进程句柄、Trace 生命周期、挂载 Sync Gateway | 不直接接触 Docker，不直接写工作区文件 |
| `HarnessRuntime` | 运行在 control 进程内的 asyncio 后台任务 | 五步循环、事件/快照、预算、幂等、barge-in | 不持久化 `asyncio.Task` 句柄，不做跨进程调度 |
| `workspace/engine.py` | 独立 FastAPI，默认 `:8101` | 唯一持有 Docker socket 与工作区写权限；沙箱、checkpoint、rollback、files/batch、swarm | 不执行 Agent 逻辑，不决定状态机 |
| 沙箱容器 | Docker，`network=none` | 执行 `harness.exec` 等工具命令 | 不挂载引擎私有 Git 元数据 |
| Sync Gateway | 与 control 同进程，`/ws/sync/{workspace_id}` | 校验协议、单写转发、ACK/冲突记录 | 不写 `/data/workspaces`，不把自身 revision 当权威 |
| `cmd/edge-daemon` | Go 边缘进程 | 监听本地目录、bbolt 持久化待发事件、WebSocket 同步、冲突落盘 | 不生成/应用 `unified_diff` |
| `eval` | 库/测试工具 | 记录 span、DETERMINISTIC_MOCK 与 SANDBOX_LIVE 回放、回归报告 | 不修改被回放的源工作区（mock 模式） |

### 2.2 架构图

```mermaid
flowchart LR
  subgraph CP["harness_control（单进程，:8100）"]
    API["FastAPI<br/>/api/v1/runs · trace · diff · replay"]
    SVC["HarnessControlService<br/>_handles + 持久化只读回退"]
    RT["HarnessRuntime<br/>INIT → PLANNING → EXECUTING_TOOL → OBSERVING"]
    TR["TraceLifecycle / TraceRecorder"]
    GW["Sync Gateway<br/>/ws/sync/{workspace_id}<br/>/internal/*"]
    DB[("SQLite StateStore<br/>runs / run_events / run_snapshots")]
  end

  subgraph WE["workspace-engine（:8101，唯一 Docker 持有者）"]
    ENG["FastAPI /internal/v1/*"]
    SB["SandboxManager<br/>Docker 容器 + 进程组"]
    GIT["WorkspaceSnapshotter<br/>外置 --git-dir 影子仓库"]
    SW["SwarmWorkspaceCoordinator<br/>git worktree + merge gate"]
  end

  subgraph EDGE["边缘"]
    D["Go edge-daemon<br/>fsnotify + bbolt + WebSocket"]
  end

  subgraph EV["eval"]
    REC["Span 录制<br/>manifest.json + spans.jsonl"]
    REP["TrajectoryReplayer<br/>mock / live"]
  end

  LLM["LLM<br/>/v1/chat/completions"]
  SANDBOX[("沙箱容器<br/>network=none<br/>USER 10001")]
  VOL[("workspace_data<br/>命名卷")]
  META[("harness_meta<br/>影子 Git / checkpoint 账本")]

  API --> SVC --> RT
  SVC --> TR
  RT --> DB
  RT -->|LLM 请求| LLM
  RT -->|工具调用 / checkpoint / rollback| ENG
  ENG --> SB
  ENG --> GIT
  ENG --> SW
  SB --> SANDBOX
  SANDBOX --- VOL
  GIT --- META
  SW --- GIT
  D <-->|JSON 帧，8 MiB 上限| GW
  GW -->|files/batch| ENG
  RT -.span.-> REC
  REC --> REP
  REP -.DETERMINISTIC_MOCK 只读适配器.-> RT
  REP -.SANDBOX_LIVE detached worktree.-> GIT
```

### 2.3 一次 Run 的真实数据流

1. `POST /api/v1/runs` 校验 `CreateRunRequest`，为 `workspace_id` 构造 runtime，先开 Trace 并读取当前 workspace HEAD 作为 `initial_commit`，再把 `runtime.start()` 放进后台任务并立即返回 `202 + RunView`（[`harness_control/service.py:104`](harness_control/service.py#L104)）。
2. Runtime 每一步先写事件，再在合法状态转移后写快照；快照只在状态边界落盘，不会截取到未完成的事件（[`runtime/engine.py:2144`](runtime/engine.py#L2144)）。
3. LLM 调用走 `HARNESS_LLM_URL` 的 OpenAI 兼容接口；工具调用经 `SandboxToolRegistry` → `EngineSandbox` → workspace-engine → Docker。
4. 工作区变更通过 checkpoint 进入外置影子 Git；回滚、分支、diff 都由 workspace-engine 完成。
5. 边缘写入走 `edge-daemon watcher → WebSocket → Sync Gateway → engine files/batch`；网关只做协议与冲突判定，实际落盘仍在 engine。
6. 回放读取 Trace：mock 模式用只读工作区适配器重跑 runtime；live 模式从 `initial_commit` 建 detached worktree 真实重跑，结束后删除 worktree。

---

## 3. 五大核心工程机制

### 3.1 事件溯源 Runtime 与故障停泊

**入口**：[`runtime/engine.py`](runtime/engine.py)、[`runtime/state_store.py`](runtime/state_store.py)、[`runtime/governance.py`](runtime/governance.py)

#### 五步循环与状态白名单

```text
INIT -> PLANNING -> EXECUTING_TOOL -> OBSERVING -> PLANNING -> ...
                                         |
                                         +-> COMPLETED
```

`RunState` 共 8 个值：`INIT / PLANNING / EXECUTING_TOOL / OBSERVING / INTERRUPTED / WAITING_APPROVAL / COMPLETED / FAILED`（[`runtime/models.py:30`](runtime/models.py#L30)）。状态转移受显式白名单约束（源码用 `frozenset` 字面量，下面省略包装）：

```python
_LEGAL_TRANSITIONS = {
    RunState.INIT: {PLANNING, FAILED},
    RunState.PLANNING: {EXECUTING_TOOL, WAITING_APPROVAL, COMPLETED, FAILED},
    RunState.EXECUTING_TOOL: {OBSERVING, INTERRUPTED, FAILED},
    RunState.OBSERVING: {PLANNING, COMPLETED, FAILED},
    RunState.INTERRUPTED: {PLANNING, EXECUTING_TOOL, OBSERVING, WAITING_APPROVAL, FAILED},
    RunState.WAITING_APPROVAL: {PLANNING, EXECUTING_TOOL, FAILED},
    RunState.COMPLETED: set(),
    RunState.FAILED: set(),
}
```

`_transition_locked()` 在非法边直接抛 `illegal_state_transition`（[`runtime/engine.py:2109`](runtime/engine.py#L2109)）。对于静态转移表未覆盖的异常停泊路径（例如 `EXECUTING_TOOL` / `OBSERVING -> WAITING_APPROVAL`），实现不写入 `STATE_CHANGED`，而是写原因事件（`BUDGET_EXCEEDED`、`INTERRUPT_APPLIED`）并在内存与快照中切换状态，避免伪造非法转移；能从合法边到达的路径（如 `PLANNING -> INTERRUPTED -> WAITING_APPROVAL`）仍然走白名单。

#### 先事件、后快照：崩溃恢复的唯一依据

```python
await self._append_locked(run_id, "STATE_CHANGED", {"from": previous.value, "to": target.value})
await self._save_snapshot(run_id)
```

- 事件表以 `(run_id, seq)` 唯一，`seq` 从 1 严格递增；快照记录 `last_seq`。
- `resume()` 先加载最新快照，只回放 `seq > snapshot_seq` 的尾部；如果事件序列不是从 1 连续、或快照 `seq` 没有对应事件、或尾部不是从 `snapshot_seq + 1` 开始，直接抛 `state_store_corrupt`，拒绝推断“哪些副作用已经发生”（[`runtime/engine.py:2472`](runtime/engine.py#L2472)）。
- 快照包含 `messages`、`tool_calls`、`tokens`、`config`、`task`、`step`、`current_step_id`、`workspace_commit`、预算计数、`checkpoint_order`、`unresolved_tool_ids` 等恢复所需字段；不把“进行中的 LLM 预留”当作持久状态，恢复时清空。

该设计针对最危险的一类故障：**进程在“工具已执行、结果事件未写”之间崩溃**。只有事件是事实，快照只是加速恢复的检查点；任何不一致都必须显式失败，而不是乐观重放。

#### 预算预留：按唯一 ID 释放，避免误伤其他预留

`RuntimeConfig.max_steps` 默认 100；`BudgetConfig` 的默认值是硬上限：`max_tokens=60_000`、`max_wall_time_sec=300`、`max_tool_calls=50`、`max_consecutive_same_tool=3`、`similarity_threshold=0.90`、`reserve_tokens_per_llm=4_096`（[`runtime/models.py:92`](runtime/models.py#L92)、[`runtime/governance.py:48`](runtime/governance.py#L48)）。

每次 LLM 调用前 `check_llm()` 原子写入 `reservation_id -> reserved_tokens`；`pause/cancel/interrupt` 在取消在途调用时用**精确 ID** 释放，而非按 FIFO 顺序释放：

```python
async def _release_pending_llm(self, run_id: str) -> None:
    reservation_id = run.get("llm_reservation_id")
    ...
    await self._release_reservation(run_id, reservation_id)
```

`release_llm(run_id, reservation_id=...)` 对同一 ID 幂等；`record_llm_usage()` 收到已释放的 ID 时是 no-op，避免延迟回调误释放其他在途调用的预算配额（[`runtime/governance.py:171`](runtime/governance.py#L171)）。`BudgetGuard.restore()` 会清空 `reservations`，因为“未完成的预留”在崩溃后不可信，不能永久占用额度。

该机制避免：并发/延迟响应在 pause 或 barge-in 之后返回时，错误的“退款”释放另一次仍在进行的 LLM 调用额度，导致预算被绕过或运行被误判超限。

#### 非幂等工具结果未知：停泊而不是重放

执行工具前，Runtime 先把 `TOOL_REQUEST` 写成持久事件，再把该 `step_id` 放进 `unresolved_tool_ids`，然后才进入 `EXECUTING_TOOL` 并写快照（[`runtime/engine.py:1793`](runtime/engine.py#L1793)）：

```python
request_seq = await self._append_unless_interrupted(run_id, "TOOL_REQUEST", {...})
run["unresolved_tool_ids"].add(call["id"])
await self._transition(run_id, RunState.EXECUTING_TOOL)
```

崩溃后恢复时，如果某个 `step_id` 有请求没有结果，`_replay_state()` 会保留它为 unresolved，并合成一条 `error_code="interrupted_unknown"`、`stale=True` 的 `TOOL_RESULT`，让对话历史保持 assistant/tool 配对；`resume()` 第一次不会重新执行，而是停在 `WAITING_APPROVAL`，错误码 `approval_required`（[`runtime/engine.py:1364`](runtime/engine.py#L1364)）。

- `approval="skip"`：不执行原副作用，直接回到 planning。
- `approval="retry"`：只放行一次，并写 `TOOL_RETRY_CONSUMED`；如果再次崩溃，不会自动拿到第二次执行机会。
- 不传 `approval`：停泊等待人工。

**边界**：`skip/retry` 目前只是 Runtime 的进程内 `resume(..., approval=...)` 出口；控制面 `POST /runs/{id}/resume` 只转发 `human_input`，不暴露 `approval`。因此外部只能读取停泊状态或 `cancel`，无法通过 HTTP 完成审批。当前为部分实现（PARTIAL），控制面暂不支持通过 HTTP 完成审批恢复。

#### Barge-in：双工中断与子进程收尾

- `InterruptRequest` 只有 `instruction`、`source`（`text` / `voice_barge_in`）、可选 `mode`、`target_step_id`、`transcript_confidence`；`extra="forbid"`（[`runtime/barge_in.py:35`](runtime/barge_in.py#L35)）。每个 run 有一个有界高优先级队列（默认 64），应用阶段由 runtime 级 per-run 锁串行化，避免两个 controller 交错改写 `run["interrupt"]`。
- 无显式 `mode` 时按关键词分类：命中 `重来|回滚|撤销|从第 N 步` → `REWIND_AND_BRANCH`，否则 `APPEND_CONSTRAINT`。
- 语音来源且 `transcript_confidence < 0.6`：仍取消在途工作，但不自动重规划，直接停到 `WAITING_APPROVAL`。
- `begin_interrupt()` 先写 `INTERRUPT_REQUESTED`，再取消子任务，保证事件流能解释“为什么这个 await 消失了”。
- `cancel_current_task()` 的顺序是固定的：标记 → `task.cancel()` → **立即杀沙箱进程组** → 最多等 1 秒（`_CANCEL_CHILD_TIMEOUT`）。先杀再等，避免子进程卡在 sandbox exec 时把取消路径和 run 锁拖死；杀不掉只记 warning，不阻塞。
- 被打断的 assistant turn 会被补成 `stale/discarded` 的 tool 结果，避免下一次 LLM 请求出现悬空 `tool_calls`。

REWIND 走 checkpoint：`rewind/<run_id>/<n>` 分支从目标 commit 创建，恢复 checkpoint 时的消息与计数，删除被回滚 step 的幂等记录并加入 `rewind_force_step_ids`，保证“回滚后重发同一个 step_id”会实际再次执行副作用，而不是命中旧的幂等缓存（[`runtime/engine.py:636`](runtime/engine.py#L636)）。

```mermaid
stateDiagram-v2
  [*] --> INIT
  INIT --> PLANNING
  INIT --> FAILED
  PLANNING --> EXECUTING_TOOL
  PLANNING --> WAITING_APPROVAL
  PLANNING --> COMPLETED
  PLANNING --> FAILED
  EXECUTING_TOOL --> OBSERVING
  EXECUTING_TOOL --> INTERRUPTED
  EXECUTING_TOOL --> FAILED
  OBSERVING --> PLANNING
  OBSERVING --> COMPLETED
  OBSERVING --> FAILED
  INTERRUPTED --> PLANNING
  INTERRUPTED --> EXECUTING_TOOL
  INTERRUPTED --> OBSERVING
  INTERRUPTED --> WAITING_APPROVAL
  INTERRUPTED --> FAILED
  WAITING_APPROVAL --> PLANNING
  WAITING_APPROVAL --> EXECUTING_TOOL
  WAITING_APPROVAL --> FAILED
  COMPLETED --> [*]
  FAILED --> [*]
```

### 3.2 工具请求级幂等与治理

**入口**：[`runtime/idempotency.py`](runtime/idempotency.py)

非幂等工具的键是请求身份，不是输出：

```python
raw = run_id + step_id + tool_name + _canonical_json(args)
key = hashlib.sha256(raw.encode("utf-8")).hexdigest()
```

实现刻意保持与规范一致，**四段拼接没有分隔符**，因此存在理论上的元组碰撞（例如 `run_id="ab", step_id="c"` 与 `run_id="a", step_id="bc"`）。这一点有专门测试刻画，不允许擅自改公式（[`runtime/idempotency.py:26`](runtime/idempotency.py#L26)）。

状态机只有三种持久状态：

| 状态 | 行为 |
|---|---|
| `succeeded` | 直接返回缓存结果，`idempotent_reused=True`，副作用不重复；即使 `force=True` 也不重跑 |
| `running` | 另一个 attempt 持有键；等待者轮询，超过 `in_flight_timeout`（默认 30s）返回 `tool_in_flight` |
| `failed` | 返回缓存失败，**不隐式重试**；只有 `force=True` 才以 `expected_status="failed"` 原子抢占一次新 attempt |

并发控制分两层：

- 进程内：每个 key 一把 `asyncio.Lock`，只保护“读取缓存 + claim/settle”这两个临界区；**锁在实际执行工具之前释放**，所以同 wrapper 的竞争者会看到 `running` 并走有界轮询，而不是排在锁后面无限等待。
- 跨实例：`StateStore.claim_idempotent()` 用 `INSERT ... ON CONFLICT DO NOTHING` 或条件 `UPDATE` 做原子 claim（[`runtime/state_store.py:348`](runtime/state_store.py#L348)）。

执行抛异常（包括取消）时，先用 `BaseException` 捕获并在重新抛出前把 `running` 落成 `failed`，避免坏的 attempt 永久占着键。`attempts` 会随 forced attempt 递增。

该机制避免：LLM 在超时/重试后重复发出同一个工具调用，导致非幂等副作用（写文件、跑命令）被执行两次；同时避免包装层将失败态隐式转化为自动重试。

### 3.3 隔离沙箱与影子 Git Workspace

**入口**：[`workspace/sandbox.py`](workspace/sandbox.py)、[`workspace/snapshot.py`](workspace/snapshot.py)、[`workspace/paths.py`](workspace/paths.py)

#### Docker 安全基线

`SandboxManager._hardened_create_kwargs()` 对每个容器固定设置（[`workspace/sandbox.py:189`](workspace/sandbox.py#L189)）：

| 参数 | 值 | 目的 |
|---|---|---|
| `cap_drop` | `["ALL"]` | 去掉全部 Linux capabilities |
| `security_opt` | `["no-new-privileges:true"]` | 禁止提权 |
| `read_only` | `True` | 根文件系统只读 |
| `tmpfs` | `/tmp: rw,noexec,nosuid,size=64m` | 只给临时可写空间，且不可执行 |
| `network_disabled` | `True` | 默认无网络 |
| `mem_limit` / `memswap_limit` | `2g` / `2g` | 内存上限 |
| `pids_limit` | `256` | 防 fork 炸弹 |
| `cpu_quota` / `cpu_period` | `200000` / `100000`（默认 2 核） | CPU 上限 |
| `ulimits` | `nofile=4096` | 文件描述符上限 |
| 镜像用户 | `USER 10001:10001` | 非 root |
| init | `tini` | 回收僵尸进程 |

工作区只挂载命名卷 `workspace_data` 到 `/data/workspaces`；引擎私有 Git 元数据（`harness_meta`）**从不挂进沙箱**（[`workspace/docker-compose.engine.yml`](workspace/docker-compose.engine.yml)）。

网络模式只有 `none` 实际可用：`NetworkPolicy.mode="allowlist_proxy"` 在 `create()` 一开始就抛 `not_implemented`（“allowlist_proxy is not implemented; use network=none”），不会先创建容器再失败（[`workspace/sandbox.py:218`](workspace/sandbox.py#L218)）。`_append_proxy_env()` 仍存在，但在当前 `create()` 路径不可达。

#### 路径逃逸与重解析点

路径不只看字符串前缀，还做物理检查：

- `SandboxSpec` 只允许 `workdir` 位于 `<root>/<workspace_id>` 或 `<root>/.harness_worktrees/<workspace_id>` 下，拒绝 `..`。
- `assert_real_directory()` 拒绝 symlink/junction/reparse point；Windows 用 `st_file_attributes & 0x400` 识别 reparse point。
- `assert_no_symlink_components()` 逐段检查父路径，防止“中间目录是链接”绕过。
- `safe_relative_path()` 拒绝绝对路径、盘符、`..`、保留目录 `.git` / `.harness_git`，再做 realpath containment。
- `_validate_exec_cwd()` 对每次 `exec` 的 `cwd` 重新做同样的检查，而不是只信创建时的 workdir。

该设计避免：Agent 通过写文件或 `cwd=../..` 逃出工作区，或利用 Windows junction/Unix symlink 让“看似位于根内”的路径实际指向宿主目录。

#### TTL 回收与恢复

容器带一组 `omniharness.*` label（managed、workspace、sandbox、created_at、last_used_at、ttl_sec、owner_pid、workdir、volume、image、network_policy）。`_touch()` 更新 `last_used_at`，Docker label 写入被节流到每 30 秒一次；`reclaim_expired()` 先 `restore()` 从 label 重建内存注册表，再按 `(now - last_used_at) > min(requested_ttl, spec.ttl_sec)` 删除，且同一 workspace 还有其他活跃沙箱时**不删卷**。该机制使控制面/引擎重启后仍能接管遗留容器，避免沙箱成为孤儿；TTL 回收用于避免崩溃/重启后容器与命名卷无限泄漏。

#### 外置 `--git-dir` 影子仓库

工作区本身不是 Git 仓库；引擎在 `harness_meta/<workspace>` 建私有影子仓库，所有 Git 调用都显式带 `--git-dir` 与 `--work-tree`，并注入：

```text
GIT_CONFIG_NOSYSTEM=1
GIT_CONFIG_GLOBAL=/dev/null
GIT_CONFIG_SYSTEM=/dev/null
GIT_TERMINAL_PROMPT=0
GIT_OPTIONAL_LOCKS=0
-c core.hooksPath=<meta>/.empty-hooks
-c core.fsmonitor=false
-c core.attributesFile=/dev/null
```

这样宿主的 `.gitconfig`、全局 hooks、fsmonitor、attributes/filter 都不会影响快照。checkpoint 的真实命令是 `git add -A` → `git diff --cached --quiet` → `git commit -m "checkpoint:<step_id>"`；rollback 是 `git reset --hard <commit>` + `git clean -fdx`，并排除 `.git`、`.harness_git`、`.harness_logs`、`.harness_worktrees`、`.harness_sync.db*`（[`workspace/snapshot.py:338`](workspace/snapshot.py#L338)）。

`checkpoints.jsonl` 是追加式账本，重复 `step_id` 在 commit 仍是 HEAD 祖先时复用第一次的 commit（noop），否则创建新一代 checkpoint；这保证“同一 step 重跑”不会产生无法解释的分支。**当前没有 checkpoint/对象的保留期或 GC**，账本只追加。该隔离设计避免 Agent 通过仓库 hooks/filter 执行代码，或删除 `.git` 影响引擎历史；影子仓库与工作区隔离，Agent 只能看到文件，看不到引擎的 checkpoint 历史。

### 3.4 Swarm 多 Agent 隔离与合并闸门

**入口**：[`workspace/swarm_merge.py`](workspace/swarm_merge.py)

隔离单位是 Git worktree，不是共享目录：

```text
<workspaces_root>/.harness_worktrees/<workspace>/agent-<agent_id>
branch = agent/<agent_id>
git worktree add -b agent/<id> <path> <base>
```

- `create_agent_workspace()` 先检查分支/路径不存在，再在 `snapshotter.lock`（`harness.lock` 文件锁）内创建 worktree；agent id 只允许 `[a-zA-Z0-9_-]{1,64}`。
- `_assert_worktree_binding()` 用 `git rev-parse --git-common-dir` 验证 worktree 绑定到引擎自己的影子仓库；`.git` 指向外部仓库的 worktree 直接 `path_escape`。
- 合并时先提交 agent worktree 的未提交改动，然后 `git merge --no-ff <branch> -m merge:<id>`（[`workspace/swarm_merge.py:335`](workspace/swarm_merge.py#L335)）。
- 冲突：`git diff --name-only --diff-filter=U` 取冲突文件，每个文件最多保留 16 KiB 冲突块，随后 `git merge --abort` + `git reset --hard <pre_merge_hash>`，返回 `status="conflict"`、`rolled_back=true`。
- 验证：如果提供 `verify_cmd`，合入后在**全新沙箱**里执行，注入 `CI=true`、`HARNESS_VERIFY=1`，默认超时 120 秒；退出码非 0 → `verification_failed`，并回滚到 `pre_merge_hash`。
- 合并结果按 `(workspace, agent_id, head_hash)` 写入 `replay.json`；进程重启后对同一 head 重放同一结果，不会重复 merge。
- `cleanup_agent_workspace()` 依次 `git worktree remove --force`、`git worktree prune`、`git branch -D`，失败时兜底 `rmtree` 并再次 prune。

取舍：验证在合并后的主工作区上跑，整个 `merge + verify` 期间持有 workspace 独占租约。独占期间该 workspace 的 `exec`、`files/batch`、checkpoint、rollback 都会被挡在租约外（`workspace_busy` 或等待）；最长 120 秒的验证会直接拉长这段不可并发窗口。没有引入“验证工作区”双阶段提交，是为了保证验证看到的就是将要保留的合并结果；代价是合并吞吐受验证时长限制。

### 3.5 Go 端云双向同步与防误删

**入口**：[`cmd/edge-daemon/`](cmd/edge-daemon/)、[`workspace/sync_server.py`](workspace/sync_server.py)、[`workspace/sync_store.py`](workspace/sync_store.py)、[`proto/sync_protocol.json`](proto/sync_protocol.json)

#### 边缘侧：bbolt + fsnotify + WebSocket

- **bbolt 单文件事务库**保存 6 个 bucket：`meta`、`events`、`files`、`acks`、`conflicts`、`blocked`。待发事件（outbox）就是 `events` bucket；`Append` 在一个事务里写 pending event 并更新文件当前 SHA-256；`MarkAck` 在一个事务里删 pending、推进 `files.last_synced_sha256`、记录 ACK revision（[`cmd/edge-daemon/store/store.go:243`](cmd/edge-daemon/store/store.go#L243)）。打开数据库有 1 秒锁等待，第二个进程打开同一库会失败而不是无限阻塞。
- **watcher** 递归监听目录，debounce 默认 200ms（CLI 限制 50–2000ms），对每个路径计算最终内容的 SHA-256；内置忽略 `.git/`、`.harness_git/`、`.harness_sync.db*`、`.harness-sync-*`、`*.local.conflict*` 等，`.gitignore` / `.harnessignore` 不能反选这些硬规则。fsnotify overflow 或 pending 高水位会调用 `RequestReconcile()`，持久化 `needs_full_reconcile=true`，排空后发 HELLO。
- **transport** 是重连 WebSocket（不是 MQTT，没有 PUBACK/QoS）：JSON 文本帧上限 8 MiB，发送队列 1024（满时阻塞而不是丢弃），30s ping / 60s pong / 10s write deadline / 70s read deadline，指数退避 500ms→30s。队列在重连之间保留，因此断线期间的变更不会因为一次连接失败而消失；可靠交付是应用层“同一 `msg_id` 在 ACK 超时后重发”，不是 broker 的 QoS。
- **syncloop** 把 watcher、bbolt 持久层、transport 串起来：本地变更 < 5 MiB 发 `full`，否则按 256 KiB 分块（每帧最多 18 块）发 `chunks`；ACK 超时默认 5 秒后重发。它不生成 `unified_diff`，入站也只接受 `full` / `chunks`，其他 kind 直接报“unsupported inbound content kind”（[`cmd/edge-daemon/syncloop/loop.go:1106`](cmd/edge-daemon/syncloop/loop.go#L1106)）。注意：网关本身能处理发送方给的 `unified_diff` 并在失败时回退 `full`，但 Go 端既不生成也不应用 diff。

#### 云端侧：单写网关

Sync Gateway 的职责边界很硬：**它不写 `/data/workspaces`，所有落地写入都通过 engine 的 `files/batch`**（[`workspace/sync_server.py:1`](workspace/sync_server.py#L1)）。`_apply_batch()` 的流程是：

```text
UPSERT/DELETE -> engine.apply_file_batch(batch_id, ops)
             -> conflicts? 持久化冲突，抛 sync_conflict，不 ACK
             -> failed?    抛 sync_apply_failed，不 ACK
             -> applied?   store.record_applied + upsert/remove index
             -> 返回 SYNC_ACK(revision)
```

同一个 `event_id` 重复到达时，网关先查 `applied_events`，有记录就直接返回原 revision 的 ACK，不再调用 engine；engine 自己也按 `batch_id` 缓存批结果，跨重启仍幂等。两层幂等保证“网络重发”不会造成重复写。

容量边界：单帧 8 MiB、单文件 100 MiB、工作区默认 10 GiB 配额、chunk 256 KiB、每帧最多 20 块、chunk 缓冲 TTL 300s、最多 8 个并发 chunk buffer、WS 发送队列 64 帧。Go 端对应为：`full` 上限 5 MiB、文件上限 100 MiB、256 KiB 分块、每帧 18 块、入站 chunk 缓冲 8 个且 TTL 5 分钟、watcher 待处理路径 1024（高水位 819）、watcher→loop 通道 256、发送队列 1024。鉴权失败关闭：控制面/网关 token 缺失时拒绝请求，sync 网关只有显式 `HARNESS_ALLOW_INSECURE=1` 才允许无鉴权开发模式。

#### 防误删与 fail-closed

- **baseline 是 `LastSyncedSHA256`**：本地 manifest 的 `last_synced_sha256` 是三方合并的 base。缺失 base 不等于“无条件覆盖”：UPSERT 在云端已存在且哈希不同时返回 `sync_conflict`（只允许创建新文件）；DELETE 在目标不存在时幂等成功，存在则要求 base 匹配，否则冲突。
- **`ENOENT` 与读失败区分**：manifest 构建时，`os.IsNotExist(err)` 被视为路径确实不存在（可形成 delete tombstone）；其他读错误不会被当成删除，避免因为权限/IO 故障把云端文件误删（[`cmd/edge-daemon/syncloop/loop.go:294`](cmd/edge-daemon/syncloop/loop.go#L294)）。
- **入站写失败 fail-closed**：写云版本失败（或冲突备份恢复失败）时，`PutBlocked(path)` 持久化 blocked tombstone；该路径之后既不会被出站 reconcile 成 DELETE，也不会在没有可信本地状态时继续上传。只有后续入站成功才 `ClearBlocked`（[`cmd/edge-daemon/syncloop/loop.go:1173`](cmd/edge-daemon/syncloop/loop.go#L1173)）。
- **本地回声抑制**：入站写成功后，对 `(path, sha)` 标记 2 秒窗口，watcher 随后的同内容事件不会被当成新的本地修改回传云端。
- **冲突不静默覆盖**：本地版本重命名为 `<path>.local.conflict`，云端版本写到原路径；冲突记录进入 bbolt `conflicts` 和云端 `conflicts` 表，网关提供 `/internal/conflicts/{workspace_id}` 查询与 resolve 接口。

---

## 4. 可观测性、离线回放与测试验证

### 4.1 Trace 与 Span

**入口**：[`eval/recorder.py`](eval/recorder.py)、[`eval/models.py`](eval/models.py)

每个 trace 独立一个队列和 writer task，避免并发 trace 的 span 写进别人的 `spans.jsonl`。目录布局：

```text
<trace_root>/<trace_id>/
├── manifest.json
├── spans.jsonl
└── artifacts/
```

`manifest.json` 的真实字段包括：`trace_id`、`run_id`、`workspace_id`、`initial_commit`、`final_commit`、`start_time`、`end_time`、`status`、`omni_version`、`redaction`、`dropped_spans`（[`eval/recorder.py:398`](eval/recorder.py#L398)）。`spans.jsonl` 每行是一个 `SpanRecord`，字段含 `span_id`、`parent_span_id`、`type`、`name`、`duration_ms`、`status`、`input`、`output`、`token_usage`、`context_tokens_before/after`、`workspace_commit_before/after`、`attributes`。

Span 类型是封闭集合：`LLM_CALL / TOOL_EXEC / STATE_TRANSITION / SYNC_EVENT / INTERRUPT / MERGE_VERIFY`；状态只有 `ok / error / cancelled`。录制器对 `authorization / secret / password / cookie`、`Bearer ...`、`sk-...` 等敏感形式做脱敏，缺失 token/cost 时写 `None` 而不是估算。

控制面 `GET /api/v1/runs/{run_id}/trace` 把 manifest 与 span 组装成父子树；重复 `span_id`、自引用、不可达环都返回 `trace_corrupt`，孤儿父节点退化为根，同级按 `(start_time, span_id)` 排序（[`harness_control/service.py:489`](harness_control/service.py#L489)）。

### 4.2 `DETERMINISTIC_MOCK` 与 `SANDBOX_LIVE`

| 维度 | `DETERMINISTIC_MOCK` | `SANDBOX_LIVE` |
|---|---|---|
| 工作区 | 内存只读适配器 `_ReadOnlyReplayWorkspace`，不调用 live snapshotter | 从 `manifest.initial_commit` 创建 detached Git worktree |
| 工具输出 | 从 Trace 的 `(tool_call_seq, tool_name, args_hash)` 索引读取 | 真实工具注册表重新执行 |
| LLM | `llm_mode="recorded"` 按顺序重放录制的 LLM span；`"live"` 可接真实 LLM | 可接真实 LLM |
| 缺失数据 | 抛 `replay_tool_output_missing` / `replay_llm_output_missing`，不伪造 | 真实执行，按现场结果判断 |
| 副作用 | 不修改源工作区 | 只改临时 worktree；源工作区不被 checkout/rollback；结束后删除 worktree |
| 控制面 | `POST /runs/{id}/replay` 可用 | 控制面直接返回 `not_implemented`（HTTP 409） |

mock 回放会比对 `final_state`、`final_output`（recorded LLM 时）、工具调用序列、token 总量；不比较 wall-clock。live 回放还会在 manifest 有 `final_tree_hash` 时比对最终 tree hash。`recovery_ms` 在 mock 模式下是回放准备耗时（校验只读工厂 + 构造适配器），不是工具执行耗时。`SANDBOX_LIVE` 在库/测试路径仍可运行（`tests/eval/test_replayer_live.py`），只是不通过控制面 HTTP 暴露。

### 4.3 可运行的测试与覆盖范围

所有命令在 `OmniHarness/` 下执行。`pyproject.toml` 默认 `addopts = "-m 'not docker'"`，本机收集结果是非 Docker 用例 654 个、Docker 标记用例 4 个（被默认排除）。下面的命令是覆盖范围说明，具体通过数以当前提交和本机环境为准。

```bash
# 非 Docker 全量（默认排除 docker marker）
pytest -q

# 分模块
pytest tests/runtime -q            # 状态机、崩溃恢复、幂等、barge-in、pause/resume/cancel、预算、压缩
pytest tests/workspace -q          # 沙箱参数/路径、快照、swarm、engine API；FakeDocker + 真实 Git
pytest tests/sync -q               # 协议 schema、网关、reconcile、sync_store、engine client
pytest tests/harness_control -q    # Run API、重启后只读回填、生产接线、trace/workspace 适配
pytest tests/eval -q               # recorder、mock/live replay、regression、runtime annotations
pytest tests/chaos -q              # Compose/展示栈契约，不需要 Docker 守护进程

# 需要真实 Docker 的用例
pytest -m docker tests/workspace/test_sandbox_docker.py
pytest -m docker tests/workspace/test_paths.py::test_engine_sandbox_shared_volume_path

# Go 边缘守护进程
cd cmd/edge-daemon && go test ./...

# 真实四场景演示（需要 Docker + Compose v2）
docker compose -f tests/chaos/docker-compose.showcase.yml up -d --build --wait
python tests/chaos/e2e_showcase.py
```

测试分层的事实：

- `tests/runtime` 与 `tests/sync`、`tests/harness_control` 绝大多数用边界替身/`httpx.MockTransport`/临时 SQLite，不需要 Docker。
- `tests/eval` 的 live replay 需要真实 `git` 可执行文件，但不需要 Docker；`tests/workspace` 的沙箱参数、路径、快照、swarm 用 `FakeDocker` 或真实 Git 子进程；只有 `test_sandbox_docker.py` 与 `test_paths.py::test_engine_sandbox_shared_volume_path` 需要真实 Docker（Windows 上后者还会 skip）。
- `tests/chaos` 的 `e2e_showcase.py` 是真实链路验收：sync 通过 Toxiproxy 断网/重连、offline_conflict、swarm 合并闸门、interrupt + REWIND_AND_BRANCH + mock replay 四个场景；断言失败即 FAIL，环境缺失应报 BLOCKED，不允许写成 PASS。具体端口、令牌和清理步骤见 [`tests/chaos/README.md`](tests/chaos/README.md)。

### 4.4 最小启动（独立交付）

```bash
cd OmniHarness
# workspace-engine（Docker socket proxy + workspace_data，:8101）
docker compose -f workspace/docker-compose.engine.yml up -d --build

# harness_control（本地单进程，:8100）
export HARNESS_ENGINE_URL=http://127.0.0.1:8101 HARNESS_ENGINE_TOKEN=dev-token
export HARNESS_LLM_URL=http://127.0.0.1:8102   # 或任意 OpenAI 兼容端点
export HARNESS_STATE_DB="$PWD/var/harness_state.db" HARNESS_TRACE_ROOT="$PWD/var/traces"
export HARNESS_SYNC_DB="$PWD/var/sync.db" HARNESS_CONTROL_TOKEN=dev-control-token
export HARNESS_SYNC_TOKEN=dev-sync-token
python -m uvicorn harness_control.production:create_production_app --factory --host 127.0.0.1 --port 8100
```

`HARNESS_TRACE_ROOT`、`HARNESS_STATE_DB`、`HARNESS_SYNC_DB` 为生产接线必填环境变量；缺少任一必填项会使控制面在启动阶段失败。`HARNESS_SYNC_TOKEN` 缺失时 sync 网关 fail-closed，除非显式启用不安全开发模式。

---

## 5. 已确认的工程边界与演进路线（Truthfulness & Roadmap）

### 5.1 当前边界（按代码事实）

| 边界 | 事实 | 影响 |
|---|---|---|
| 控制面单进程 | `HarnessControlService._handles` 是进程内字典；没有跨进程租约/心跳 | 多 worker 部署时，另一个 worker 的活跃 run 在本进程不可见，持久化非终态 run 会被投影为 `INTERRUPTED` |
| 重启后只读 | `get`/`list` 有 `StateStore` 回退；`pause/resume/cancel/interrupt/trace/diff/replay` 都走 `_handle()`，对持久化但无本地句柄的 run 返回 `run_not_found`（404） | 重启后可以查看历史，但不能接管控制；`checkpoints/checkpoint/rollback` 是 workspace 级接口，不依赖 run 句柄 |
| 非终态投影 | `INTERRUPTED` 只是 `_persisted_view` 的只读投影，不写事件、不写快照；终态 `COMPLETED/FAILED/INTERRUPTED` 原样保留 | 不能把“读到的 INTERRUPTED”误认为“可恢复的暂停” |
| 审批出口未接线 | Runtime 支持 `resume(..., approval="skip" / "retry")`；HTTP `ResumeRequest` 只有 `human_input` | 外部无法通过 API 完成崩溃停泊审批，只能停泊或 cancel |
| 网络白名单未实现 | `allowlist_proxy` 在创建沙箱时直接 `not_implemented`；当前只有 `network=none` | 需要联网的工具无法在沙箱内运行 |
| 端侧无 diff | Go daemon 出站 `full`/`chunks`，入站只接受 `full`/`chunks`；网关可处理 `unified_diff` 但端侧不生成/不应用 | 大文件只能整文件或分块传输，省流量能力有限 |
| `SANDBOX_LIVE` 不对控制面开放 | `HarnessControlService.replay()` 对 `ReplayMode.SANDBOX_LIVE` 抛 `not_implemented`；控制面返回 409 | 真实沙箱回放只能用库/测试路径，不是演示/交付路径 |
| `harness.*` 注册未进生产 | `register_harness_tools` 在 `backend/app/harness/tools.py`，只有测试调用者；默认 EdgePilot registry 不含 `harness.*`。OmniHarness 的 `harness_control/tools.py` 是 `SandboxToolRegistry`，生产 runtime 会注入 5 个 `harness.*` 工具 | “Agent 能自动发现 harness 工具”在 EdgePilot 主链路未成立；OmniHarness 自身 runtime 的工具是接好的 |
| 真实 Docker 进程组 | 单元测试验证 `task.cancel()` + `kill_process_group` 边界；完整进程组残留检查在 chaos 展示栈中做 | 无 Docker 环境下无法端到端验证容器内进程组回收行为 |
| 压缩器不计预算 | `ContextCompactor` 的 summarizer 调用不经过 `BudgetGuard`，其 LLM 用量也不作为独立成本 span | 压缩成本可能绕过 token 预算 |
| 无 checkpoint GC | `checkpoints.jsonl` 追加；没有删除/保留期 API | 长跑工作区的元数据会持续增长 |
| `files/batch` 非原子 | engine 顺序应用，遇到第一个失败就 break；之前的 op 已写入 | 多文件批写部分成功是可见状态；需要上层用 `batch_id`/冲突记录判断 |
| 无请求级限流 | 控制面/引擎/sync 都没有速率限制；配额只覆盖工作区总大小和 sandbox 资源 | 误用或恶意客户端可以打满进程 |
| 测试期望滞后 | `tests/runtime/test_state_store.py` 的两条断言仍按旧 `runs` 列集合和旧 `StateStore` Protocol 表面，未包含 `trace_id` / `get_run` | 当前默认套件不是全绿；属测试断言维护滞后，非运行时逻辑缺陷 |
| 回放索引的边界 | mock 模式只把 `status=="ok"` 且 output 非空的 `TOOL_EXEC` 纳入索引；录制时的 `tool_call_seq` 在回放时按 1..N 重编号 | 失败/取消的工具不会伪造可复用输出；rewind 轨迹按最终分支收敛 |

### 5.2 设计约束（Non-Goals）

| Non-Goal | 当前约束 |
|---|---|
| 跨进程自动接管 | 控制面按单进程句柄设计；多 worker 场景下的 liveness 与接管不在当前范围。 |
| 非幂等工具自动重放 | 结果未知的工具请求停泊到 `WAITING_APPROVAL`，需人工 `skip` / `retry`；不隐式重发。 |
| 重启后继续控制原 run | 当前只提供持久化只读可见性；`pause/resume/cancel/interrupt` 等在无本地句柄时返回 404。 |
| 任意网络访问 | 沙箱网络仅支持 `network=none`；`allowlist_proxy` 仍为 `not_implemented`。 |
| 端侧 diff 同步 | Go 端只收发 `full` / `chunks`，不生成、不应用 `unified_diff`。 |
| 将未实现能力视为生产可用 | 所有 PARTIAL / 未接线项以 §5.1 与源码为准。 |

### 5.3 演进路线（按依赖顺序）

1. **多 Worker 控制信令**：把 `_handles` 换成带租约/心跳的注册表（DB 或 Redis），区分“本进程持有”“他进程持有”“已失联”；在完成租约与失联判定前，不将多 worker liveness 作为能力承诺。
2. **审批 API**：在 `ResumeRequest` 增加受控的 `approval` 枚举，并把 `skip/retry` 的一次性消费语义映射到 HTTP；该能力是崩溃停泊从“可观察”进入“可运营”的前提。
3. **网络白名单代理**：实现 `allowlist_proxy` 的代理注入、域名 allowlist 与 DNS 固定，并补齐沙箱网络策略测试；在此之前保持 `network=none` 的 fail-closed。
4. **合并队列/验证工作区**：把 swarm 的 `merge + verify` 从“持独占租约同步执行”改为队列 + 独立验证工作区/验证沙箱池，避免长验证阻塞其他写操作。
5. **端侧 diff**：在 bbolt 保存可信 base 内容摘要/必要上下文，生成并应用 `unified_diff`，减少大文件传输；先保证 fallback `full` 的正确性。
6. **资源治理**：checkpoint/对象 GC、`files/batch` 原子化或显式部分成功协议、请求限流、压缩器预算接入。

---

## 附录：关键源码索引

| 主题 | 文件 |
|---|---|
| 五步状态机 / 事件快照 / barge-in / 预算 | [`runtime/engine.py`](runtime/engine.py) |
| 事件表、快照表、幂等表、runs 投影 | [`runtime/state_store.py`](runtime/state_store.py) |
| 工具请求级幂等 | [`runtime/idempotency.py`](runtime/idempotency.py) |
| 中断意图路由 | [`runtime/barge_in.py`](runtime/barge_in.py) |
| 预算/循环检测/上下文压缩 | [`runtime/governance.py`](runtime/governance.py) |
| Docker 沙箱、TTL、进程组 | [`workspace/sandbox.py`](workspace/sandbox.py) |
| 影子 Git、checkpoint/rollback/branch | [`workspace/snapshot.py`](workspace/snapshot.py) |
| 工作区 HTTP API、租约、files/batch | [`workspace/engine.py`](workspace/engine.py) |
| Swarm worktree / merge gate | [`workspace/swarm_merge.py`](workspace/swarm_merge.py) |
| 同步网关、冲突、ACK | [`workspace/sync_server.py`](workspace/sync_server.py) |
| 云端同步索引 | [`workspace/sync_store.py`](workspace/sync_store.py) |
| 同步协议 schema | [`proto/sync_protocol.json`](proto/sync_protocol.json) |
| Go 边缘守护进程 | [`cmd/edge-daemon/main.go`](cmd/edge-daemon/main.go) |
| Go bbolt 事务存储（events/acks/files） | [`cmd/edge-daemon/store/store.go`](cmd/edge-daemon/store/store.go) |
| Go fsnotify watcher | [`cmd/edge-daemon/watcher/watcher.go`](cmd/edge-daemon/watcher/watcher.go) |
| Go WebSocket transport | [`cmd/edge-daemon/transport/transport.go`](cmd/edge-daemon/transport/transport.go) |
| Go 三方合并 | [`cmd/edge-daemon/reconciler/reconciler.go`](cmd/edge-daemon/reconciler/reconciler.go) |
| Go 同步循环 | [`cmd/edge-daemon/syncloop/loop.go`](cmd/edge-daemon/syncloop/loop.go) |
| Trace 录制 | [`eval/recorder.py`](eval/recorder.py) |
| 确定性/真实回放 | [`eval/replayer.py`](eval/replayer.py) |
| 回归指标 | [`eval/regression.py`](eval/regression.py) |
| 控制面 API | [`harness_control/app.py`](harness_control/app.py) |
| 控制面服务/持久化回退 | [`harness_control/service.py`](harness_control/service.py) |
| 生产接线 | [`harness_control/production.py`](harness_control/production.py) |
