# OmniHarness · Agent Sandbox & Workspace Engine 设计规范

| 项目 | 内容 |
|---|---|
| 状态 | **已定稿（v1.4）** |
| 日期 | 2026-12-04 |
| 版本 | v1.4 |
| 修订 | v1.4：安全收口——Git shadow repo 元数据迁至引擎私有根 `HARNESS_META_ROOT`（默认 `/data/harness_meta`），所有 Git 调用禁用 hooks/fsmonitor/attributes；工作区根与路径组件拒绝 symlink/junction/reparse point；容器默认 2 核配额与完整 hardening；补 Docker 重试、持久化幂等账本、结构化日志与 §12 真实性；v1.3：按 TDD 基线完善测试内容——新增 §5.11（公开 Seam、边界 mock、反模式、垂直切片、固定 fixture），五个 Phase 测试表改为 Given/When/Then 并补测试顺序；v1.2：按评审意见订正 37 项——worktree 双合法根、socket-proxy `DELETE`、showcase 构建路径与镜像依赖、命名卷测试通道、回放索引、单一写者、状态机、base hash、Trace 挂载、API 模型、矩阵实施状态等；v1.1：统一 `/data/workspaces` 挂载路径；修复超时 stream 阻塞；新增 `workspace-engine` HTTP 契约、`InterruptRequest`、Toxiproxy 初始化、§11.6 与追溯条目 |
| 范围 | 新增独立工程 `OmniHarness/`；Phase 5 以适配层接入 `EdgePilot` |
| 关联 | `docs/architecture.md`、`backend/app/tools/registry.py`、`backend/app/workflow/engine.py`、`backend/app/agents/supervisor.py`、`edge-agent/edge_agent/outbox.py` |
| 运行前提 | Python 3.11+、Go 1.22+、Docker Engine 24+（Linux 容器）、Git 2.40+ |
| 不改动 | `HARNESS_ENABLED=false` 时，EdgePilot 现有视觉、设备、工作流链路零行为变化 |
| 需求基准 | 用户提供的《5 阶段硬实力落地计划》及其 5 段 Execution Prompts（见附录 A） |

## 0. 阅读约定

- 本文用 **MUST / SHOULD / MAY** 表示强制、建议、可选；未标注者为 MUST。
- 每个阶段的需求都有编号（`P1-R*`、`P2-R*`…），与 §12 追溯矩阵、对应测试一一对应。
- **阶段门禁**：上一阶段全部测试绿、验收命令通过，才允许进入下一阶段；不设日历时间限制，只按工程依赖排序。
- **绝对符合**的定义：附录 A 的 5 段执行提示词中的每一条要求，都能在正文找到落点，并在 §12 矩阵中有对应测试或验收项；不允许静默删减、降级或替换为“以后再说”。
- 本文是 **spec**，不是逐 Task 的实施计划；Phase 内的文件清单、接口签名、验收命令已经足够直接生成实施计划。

---

## 1. 背景与目标

### 1.1 项目定位

`OmniHarness` 是面向长链路 Agent 的底层执行引擎，最终作为 `EdgePilot` 的 Agent Sandbox & Workspace Engine 接入。它解决五个问题：

1. Agent 执行副作用工具时的**隔离、资源约束与进程清理**；
2. 危险操作前的**确定性快照、回滚与多 Agent 变更合并**；
3. 本地目录与云端 Workspace 的**增量同步、断网对账与冲突保护**；
4. 长任务运行时的**暂停/恢复/取消、双工打断、上下文与预算治理**；
5. 全链路**轨迹录制、确定性回放、回归评测与故障归因**。

它不是另一个聊天框架，也不是只跑 demo 的脚本。判断它成立的唯一标准是：**一条真实长任务在断网、并发、打断、失败注入的条件下仍可恢复、可回滚、可回放、可审计**。

### 1.2 JD 映射矩阵

| 阶段 | 核心模块 | 精准命中的 JD 职责与加分项 |
|---|---|---|
| **Phase 1** | 隔离 Workspace 与快照/分支合并引擎 | 职责 2（创建/快照/恢复/回收/版本管理/多 Agent 隔离与变更合并）、加分 2 & 4 |
| **Phase 2** | Go 端侧守护进程与端云增量同步对账 | 职责 2 & 3（端云同步/断网重连/状态对账/幂等/权限边界）、要求 1（Go+Python） |
| **Phase 3** | 核心 Runtime 状态机、双工打断与预算熔断 | 职责 1 & 4（执行循环/暂停恢复/取消超时重试/Swarm 调度/Token 与算力预算）、加分 6 |
| **Phase 4** | 全链路轨迹录制与离线确定性回放系统 | 职责 5（执行轨迹/日志/回放/失败归因/回归评估）、要求 7 |
| **Phase 5** | 接入 `EdgePilot` 与混沌测试验收 | 完整业务闭环落地、端到端可运行演示证据 |

### 1.3 成功标准

| 编号 | 标准 | 验证方式 |
|---|---|---|
| S1 | 5 个 Phase 按依赖顺序全部通过门禁，无跨阶段债务 | §11 阶段门禁清单 |
| S2 | 附录 A 的每条执行提示词要求都有正文落点 | §12 追溯矩阵 100% 覆盖 |
| S3 | 沙箱超时能杀死整个进程组，无孤儿/僵尸进程 | `test_exec_timeout_kills_process_group` |
| S4 | 多步 checkpoint 可精确回滚并输出 unified diff | `test_checkpoint_rollback_multi_step` |
| S5 | 两个子 Agent 改同一文件能被 Merge Gate 拦截并回滚 | `test_two_agents_same_file_conflict` |
| S6 | 断网期间双端修改同一文件，恢复后不静默覆盖 | Phase 2 E2E |
| S7 | 第 3 步打断后能取消进程、回滚并重规划 | `test_barge_in_rewind` |
| S8 | 同一 Trace 可 Mock 回放和真实沙箱重放 | `tests/eval/test_replayer_mock.py`、`tests/eval/test_replayer_live.py` |
| S9 | 4 个混沌场景可在 3 分钟内全自动跑完并输出 PASS/FAIL | `tests/chaos/e2e_showcase.py` |
| S10 | 接入 EdgePilot 后，前端 Inspector 可看 Trace 与 Workspace Diff | Phase 5 验收 |
| S11 | 每个 Phase 的测试只测 §5.11.1 的公开 Seam，且用固定 fixture 连续运行 3 次结果一致 | 测试评审 + 连续 3 次运行 |

---

## 2. 范围与非目标

### 2.1 范围内

- `OmniHarness/workspace/`：沙箱生命周期、Git 快照、worktree 合并门禁。
- `OmniHarness/cmd/edge-daemon/`：Go 端侧文件监听、WAL、WebSocket 同步、断网对账。
- `OmniHarness/workspace/sync_server.py`：Python FastAPI 云端同步网关。
- `OmniHarness/runtime/`：事件溯源状态机、双工打断、预算与上下文治理。
- `OmniHarness/eval/`：Trace 录制、回放、回归评测。
- `OmniHarness/proto/`：同步协议 JSON Schema。
- `OmniHarness/tests/chaos/`：4 场景混沌演示与验收。
- `EdgePilot` 适配层：工具、工作流节点、API、前端 Inspector、Compose profile。

### 2.2 明确不做

| 不做 | 原因 |
|---|---|
| 模型训练、微调、推理部署 | 本文只做 Harness 执行层 |
| 公网多租户不可信代码沙箱 | Docker 不是强隔离边界；不可信代码需 gVisor/Kata/Firecracker，另开 spec |
| 真实 ASR/TTS 硬件接入 | 双工打断只定义 `audio_transcript` 适配协议，demo 用文本/API 注入 |
| 替换 EdgePilot 现有 Vue3 视觉/设备页面 | 只新增 Harness Inspector 与适配入口 |
| Kubernetes 生产编排 | 只交付 Compose showcase 与单机运行说明 |
| Git LFS / 超大二进制仓库优化 | Phase 1 以 Git 为主；超大卷的 CoW 快照不在本 spec 范围 |
| 公网 SaaS 计费、组织权限模型 | 复用 EdgePilot 现有租户/角色体系 |

---

## 3. 锁定决策

以下决策已锁定；实施时不得自行改动。若必须改，走 §14 变更控制。

| 编号 | 决策 | 取值 | 理由 |
|---|---|---|---|
| D1 | 仓库形态 | 在 EdgePilot 根目录新增 `OmniHarness/`，独立 `pyproject.toml` + `go.mod`；Phase 5 通过 `backend/app/harness/` 适配 | 满足提示词目录；可整体拆仓，不影响接口 |
| D2 | 语言/运行时 | Python 3.11+、Go 1.22+、Docker Engine 24+、Git 2.40+ | 提示词要求 |
| D3 | Docker 接入与路径 | Python `docker` SDK；同步 SDK 调用放 `asyncio.to_thread`；独立 `workspace-engine` 进程持有 socket；`workspace-engine`、控制面与所有沙箱共享命名卷 `workspace_data`，容器内统一挂载到 `/data/workspaces`；沙箱禁止挂载任意宿主目录，仅 Linux 专机部署且显式设置 `HARNESS_ALLOW_HOST_BIND=true` 时允许把宿主 `/data/workspaces` 绑定到同名容器路径；Git 操作只在容器内使用该绝对路径 | 避免 API/worker 持 root 等价权限；保证引擎容器、控制面容器与沙箱容器内的文件与 Git 绝对路径一致 |
| D4 | 快照机制 | Git shadow repo 元数据存放于引擎私有根 `/data/harness_meta/<workspace_id>`（env `HARNESS_META_ROOT`，不挂载进任何沙箱）+ `git worktree`；workspace 根为 `/data/workspaces/<workspace_id>`，子 Agent worktree 为 `/data/workspaces/.harness_worktrees/<workspace_id>/agent-<agent_id>`；Phase 1 不引入 OverlayFS。worktree 的 `.git` 指针只供引擎使用，沙箱内不执行 Git | 提示词明确要求 Git；diff/merge 语义最强；同时保证沙箱无法写入 hooks/config 或以引擎身份执行代码 |
| D5 | 端侧存储 | Go `bbolt`（纯 Go、无 CGO）作为 WAL/事件队列 | 跨平台、单文件、事务语义足够 |
| D6 | 同步协议 | JSON Schema；文本用 unified diff，二进制用 256 KiB 固定偏移块；SHA-256 | 可执行、可校验、实现成本低 |
| D7 | 状态存储 | `StateStore` 协议；默认 SQLite WAL，EdgePilot 集成用 PostgreSQL 适配 | 满足提示词双实现 |
| D8 | Trace 存储 | 每 Trace 一个目录：`manifest.json` + `spans.jsonl` + `artifacts/` | 易回放、易归档、无额外数据库依赖 |
| D9 | Demo LLM | showcase 使用脚本化 Mock LLM；live 模式可选 | 3 分钟演示必须确定性 |
| D10 | 鉴权 | 内部服务 Bearer token；外部部署强制 TLS；WebSocket 支持 `Authorization` 或短期 query token | 与 EdgePilot `X-Vision-Token` 模式一致 |
| D11 | 参考平台 | Linux 为进程组、网络、文件锁的参考平台；Windows/macOS 用 Docker Desktop，限制写入文档 | `setsid`/`kill -PGID` 是 Linux 语义 |
| D12 | 集成策略 | 适配层 + `HARNESS_ENABLED` 开关；关闭时现有链路零变化；开启时新工作流节点与工具走 Harness | 满足“接入/替换”且不破坏既有验收 |

---

## 4. 总体架构

### 4.1 仓库结构

```text
OmniHarness/
├── pyproject.toml                  # Python 工程与依赖
├── proto/
│   └── sync_protocol.json          # 端云通信与状态对账 JSON Schema
├── cmd/
│   └── edge-daemon/                # [Go] 端侧守护进程
│       ├── go.mod
│       ├── main.go
│       ├── watcher/                # fsnotify、防抖、忽略规则、哈希
│       ├── store/                  # bbolt WAL、事件队列、幂等表
│       ├── transport/              # WebSocket、重连、鉴权
│       ├── reconciler/             # Merkle 清单、对账、冲突
│       └── Dockerfile
├── workspace/
│   ├── __init__.py
│   ├── models.py                   # Pydantic v2 输入输出模型
│   ├── sandbox.py                  # SandboxManager
│   ├── snapshot.py                 # WorkspaceSnapshotter
│   ├── swarm_merge.py              # SwarmWorkspaceCoordinator
│   ├── sync_server.py              # FastAPI 云端同步网关
│   ├── engine.py                   # workspace-engine 内部 HTTP 服务
│   ├── assets/
│   │   └── harness-exec            # 容器内进程组执行包装器
│   ├── Dockerfile.workspace        # 沙箱基础镜像（python/git/harness-exec）
│   └── Dockerfile.engine           # workspace-engine 运行镜像（docker SDK）
├── runtime/
│   ├── __init__.py
│   ├── models.py
│   ├── engine.py                   # HarnessRuntime
│   ├── state_store.py              # StateStore 协议 + SQLite/Postgres
│   ├── barge_in.py                 # DuplexInterruptController
│   ├── governance.py               # BudgetGuard + ContextCompactor
│   └── protocols.py                # LLM/Tool Protocol
├── eval/
│   ├── __init__.py
│   ├── models.py
│   ├── recorder.py                 # TraceRecorder
│   ├── replayer.py                 # TrajectoryReplayer
│   └── regression.py               # RegressionRunner
└── tests/
    ├── workspace/                  # Phase 1 单测 + Docker 集成测试
    ├── sync/                       # Phase 2 Python 网关测试
    ├── runtime/                    # Phase 3 异步单测
    ├── eval/                       # Phase 4 录制/回放测试
    ├── support/                    # FakeDockerClient、ScriptedLLM、FakeToolRegistry、FakeClock、FakeEngineClient、TCP 代理
    ├── fixtures/                   # 固定 Trace、仓库快照、期望 diff、期望报告
    └── chaos/                      # Phase 5 混沌演示
        ├── docker-compose.showcase.yml
        ├── Dockerfile.control      # Control Plane 镜像
        ├── Dockerfile.mockllm      # 脚本化 Mock LLM 镜像
        ├── toxiproxy-init.sh       # 一次性创建 sync 代理，避免 8666 冷启动竞态
        ├── tinyproxy.conf          # 可选 egress profile 的域名白名单代理配置
        ├── e2e_showcase.py
        └── artifacts/              # 运行产物（gitignore）
```

EdgePilot 侧新增/修改：

```text
backend/app/harness/
├── __init__.py
├── client.py                       # 调 workspace-engine 的内部 HTTP 客户端
├── runtime_bridge.py               # HarnessRuntime ↔ 工作流节点
├── tools.py                        # harness.exec/write/read/checkpoint/rollback 工具
└── sync_bridge.py                  # 云端变更 → 同步网关
backend/app/api/v1/harness.py       # 运行、Trace、Diff、回放 API
backend/app/models/harness.py       # harness_runs 映射表
backend/migrations/versions/00xx_harness.py
web/src/views/HarnessInspector.vue  # Trace + Workspace Diff
web/src/api/harness.ts
web/Dockerfile                      # Phase 5 showcase 前端镜像（可选 profile）
```

### 4.2 运行时拓扑

```mermaid
flowchart LR
    subgraph Edge[端侧]
        Local[本地开发目录]
        Daemon[Go edge-daemon]
        WAL[(bbolt WAL)]
        Local --> Daemon
        Daemon <--> WAL
    end

    subgraph Cloud[云端 / 控制面]
        API[FastAPI Control Plane]
        Sync[Sync Gateway]
        Engine[workspace-engine]
        Runtime[HarnessRuntime]
        Store[(StateStore\nSQLite/Postgres)]
        Eval[Trace Recorder/Replayer]
        API --> Runtime
        API --> Sync
        Runtime --> Engine
        Runtime --> Store
        Runtime --> Eval
        Sync --> Engine
    end

    subgraph Docker[Docker Host]
        SB[隔离沙箱容器]
        Vol[(workspace_data\n/data/workspaces)]
        Proxy[egress proxy]
        SB --- Vol
        Engine --> SB
        SB -. 仅允许代理 .-> Proxy
    end

    Daemon -- WebSocket + JSON --> Sync
    Daemon -. 文件分片 .-> Sync
```

### 4.3 进程与端口

| 进程 | 端口 | 职责 | 是否持有 Docker socket |
|---|---|---|---|
| `workspace-engine` | 8101 | 容器生命周期、exec、快照、文件应用、Merge Gate 执行 | **是**（经 docker-socket-proxy 限制） |
| `harness-control` | 8100 | FastAPI：Runtime API、Sync WebSocket、Trace API | 否 |
| `edge-daemon` | — | 文件监听、WAL、WebSocket 同步 | 否 |
| `mock-llm` | 8102 | showcase 脚本化 LLM | 否 |
| `toxiproxy` | 8474 / 8666 | 弱网/断网注入 | 否 |
| `web` | 5173 | Vue3 Inspector（可选 profile） | 否 |

### 4.4 依赖方向

```text
api/backend harness ──► OmniHarness workspace/runtime/eval
OmniHarness runtime ──► workspace（通过 Protocol，不直接 import docker）
OmniHarness eval    ──► runtime/workspace（只依赖 Protocol）
OmniHarness workspace ──► docker SDK / git / 文件系统
cmd/edge-daemon     ──► 独立 Go module，不依赖 Python
```

约束：

- `OmniHarness/` **不得 import** 任何 EdgePilot 业务模块；集成只能通过适配层。
- `runtime` 不直接操作 Docker；只调用 `SandboxPort`、`WorkspacePort`、`StateStore`、`LLMProtocol`、`ToolProtocol`。
- `eval` 不修改被测对象；回放通过依赖注入替换 LLM/Tool。
- 所有跨进程调用都带 `trace_id`、`run_id`、`workspace_id`，便于串联。

---

## 5. 全局契约

### 5.1 版本与依赖

**Python（`OmniHarness/pyproject.toml`）**

```toml
[project]
name = "omniharness"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = [
  "pydantic>=2.7,<3",
  "docker>=7.1,<8",
  "fastapi>=0.110",
  "uvicorn[standard]>=0.29",
  "prometheus-client>=0.20",
  "patch-ng>=1.18",
  "filelock>=3.13",
]

[project.optional-dependencies]
postgres = ["asyncpg>=0.29"]
dev = ["pytest>=8", "pytest-asyncio>=0.23", "httpx>=0.27", "rich>=13"]

[tool.pytest.ini_options]
asyncio_mode = "auto"
markers = ["docker: requires a local Docker daemon"]
testpaths = ["tests"]
```

**Go（`cmd/edge-daemon/go.mod`）**

```text
module github.com/edgepilot/omniharness/edge-daemon

go 1.22

require (
    github.com/fsnotify/fsnotify v1.7.0
    github.com/gorilla/websocket v1.5.3
    go.etcd.io/bbolt v1.3.11
)
```

**镜像**

- `workspace/Dockerfile.workspace`：`python:3.11-slim` + `git` + `procps` + `bash` + `util-linux` + `pytest>=8` + `harness-exec`，非 root 用户 `harness`（UID/GID `10001`）；构建阶段执行 `pytest --version` 断言可用；创建 `/data/workspaces` 并 chown 给 `10001:10001`，使命名卷首次挂载继承可写权限。
- `workspace/Dockerfile.engine`：`python:3.11-slim` + `git` + Docker SDK；以非 root 用户（UID/GID `10001`）运行 `uvicorn workspace.engine:app --host 0.0.0.0 --port 8101`；创建 `/data/workspaces` 并 chown 给 `10001:10001`，挂载后执行 Git 操作。
- `cmd/edge-daemon/Dockerfile`：`golang:1.22-alpine` 构建，`alpine` 运行。
- 生产环境镜像按 digest 固定；本地 showcase Compose 允许固定小版本 tag（如 `0.2`、`2.9.0`、`8.10.1`）；沙箱禁止从网络拉取新镜像。

### 5.2 ID、时间与命名

| 对象 | 规则 |
|---|---|
| `workspace_id` | 调用方提供，`[a-zA-Z0-9_-]{1,64}`；共享卷场景必须全局唯一（UUID 或 tenant 前缀）；隔离目录 `/data/workspaces/<workspace_id>` |
| `sandbox_id` | `ws-<workspace_id>-<uuid4 前 8 位>` |
| `run_id` | UUIDv4 字符串 |
| `step_id` | 调用方提供，`[a-zA-Z0-9_.:-]{1,128}`；同一 run 内唯一 |
| `trace_id` | 32 位小写十六进制，兼容 EdgePilot |
| `span_id` | 16 位小写十六进制 |
| `event_id` / `msg_id` | UUIDv4，全局唯一；幂等键 |
| 时间 | 持久化一律 UTC RFC 3339，毫秒精度；耗时用 `time.monotonic()` |
| 路径 | 协议内一律 POSIX 相对路径，禁止 `..`、绝对路径、盘符、NUL |
| 分支 | `main`、`agent/<agent_id>`、`rewind/<run_id>/<n>` |

- 生产默认 `workspaces_root=/data/workspaces`；本地单测可注入临时根（见 §6.2.1、§6.4.3），协议与持久化仍只使用 POSIX 相对路径。

### 5.3 错误模型

所有模块统一抛出或返回结构化错误：

```python
class HarnessError(Exception):
    code: str
    message: str
    retryable: bool
    detail: dict | None
```

| code | 场景 | retryable |
|---|---|---|
| `docker_unavailable` | Docker daemon 不可达 | true |
| `sandbox_not_found` | sandbox_id 不存在 | false |
| `sandbox_create_failed` | 创建容器/卷失败 | true |
| `sandbox_start_failed` | 启动失败 | true |
| `exec_timeout` | 命令超时，已杀进程组 | false |
| `exec_failed` | 非零退出或 Docker exec 异常 | false |
| `sandbox_required` | 需要沙箱但未注入 SandboxManager | false |
| `workspace_busy` | 同一 workspace 有活跃 exec/merge/rollback，租约拒绝操作 | true |
| `quota_exceeded` | CPU/内存/磁盘/并发超限 | false |
| `path_escape` | 路径越界或符号链接逃逸 | false |
| `checkpoint_failed` | Git 快照失败 | true |
| `checkpoint_not_found` | commit/step_id 不存在 | false |
| `merge_conflict` | 合并冲突 | false |
| `verification_failed` | 校验命令失败 | false |
| `sync_conflict` | 双端同时修改 | false |
| `sync_protocol_invalid` | 消息不符合 Schema | false |
| `state_store_corrupt` | 事件流缺失/顺序错误，无法恢复 | false |
| `tool_in_flight` | 同一幂等键的工具仍在执行 | true |
| `trace_recorder_error` | Trace 录制失败（旁路，不阻断主流程） | true |
| `replay_tool_output_missing` | Mock 回放缺少历史工具输出 | false |
| `budget_exceeded` | Token/时间/工具次数超限 | false |
| `loop_detected` | 连续相同工具调用熔断 | false |
| `auth_failed` | 内部 token 无效 | false |

错误不得吞掉；`ToolExecutionError`、`AdapterError` 等既有错误在适配层转换为 `HarnessError`，并保留原始 `code` 到 `detail.cause`。

### 5.4 结构化日志

- Python 用 `structlog` 或标准 `logging` + JSON formatter；Go 用 `log/slog` JSON handler。
- 每条日志至少包含：`ts`、`level`、`service`、`event`、`trace_id`、`run_id`、`workspace_id`、`sandbox_id`、`step_id`、`duration_ms`、`error_code`。
- 文件内容、Prompt 全文、API Key、Token 一律不进日志；只记路径、哈希、字节数、span_id。
- 外部命令日志记录 argv（脱敏后）、cwd、exit_code、duration_ms、stdout/stderr 截断摘要。

### 5.5 指标

| 指标 | 类型 | 说明 |
|---|---|---|
| `harness_sandbox_launch_seconds` | Histogram | 创建到就绪 |
| `harness_sandbox_active` | Gauge | 活跃沙箱数 |
| `harness_exec_timeout_total` | Counter | 进程组超时次数 |
| `harness_pgid_leak_total` | Counter | 超时后仍检测到残余 PGID 的次数（告警） |
| `harness_checkpoint_seconds` | Histogram | 快照耗时 |
| `harness_checkpoint_fail_total` | Counter | 快照失败 |
| `harness_merge_conflict_total` | Counter | 合并冲突 |
| `harness_verify_fail_total` | Counter | 校验失败 |
| `harness_sync_lag_seconds` | Histogram | 本地变更到云端落盘 |
| `harness_sync_conflict_total` | Counter | 同步冲突 |
| `harness_budget_trip_total` | Counter | 预算熔断 |
| `harness_replay_total` | Counter | 回放次数（按模式） |

- `workspace-engine` 与 `harness-control` 各暴露匿名只读 `GET /metrics`（Prometheus 文本格式），只监听内网地址并由部署网络策略限制访问；指标不得包含文件内容、Prompt 全文或 Token。

### 5.6 安全边界

- 沙箱：非 root、`cap_drop: ALL`、`no-new-privileges`、只读 rootfs、`pids_limit`、`mem_limit`、`memswap_limit`、`nano_cpus`、`ulimits`。
- 沙箱禁止挂载任意宿主目录、禁止挂载 docker.sock、禁止共享 PID/IPC/network；默认只挂载专用命名卷 `workspace_data` 到 `/data/workspaces`，`/tmp` 用 tmpfs；仅 Linux 专机部署且显式设置 `HARNESS_ALLOW_HOST_BIND=true` 时，才允许把宿主 `/data/workspaces` 绑定到同名容器路径。
- 引擎 Git 元数据（shadow repo、hooks 覆盖、checkpoint/merge/batch 幂等账本）位于引擎私有根 `HARNESS_META_ROOT`（默认 `/data/harness_meta`），该根不得出现在任何沙箱挂载中；沙箱提交的 `.harness_git`、`.git` 与任何路径均被拒绝写入引擎元数据。
- **单租户假设**：Phase 1 的 engine 与所有沙箱共用 UID/GID `10001` 与共享卷，workspace 目录以 `0700` 创建但同一 UID 下仍可跨 workspace 读写。P1 明确按“单租户、受信 Agent 代码”部署；不可信多租户需 per-workspace UID/独立卷或 gVisor/Kata（见 §2.2）。
- 工作区根在引擎启动时解析并固定；`<ROOT>/<workspace_id>` 必须是真实目录，拒绝 symlink/junction/Windows reparse point；`files/batch` 与删除操作在写入前重新校验路径组件（POSIX 使用 `O_NOFOLLOW`）。
- 网络默认 `none`；需要外网时只允许到 egress proxy，域名白名单由代理执行；永久拒绝 `169.254.169.254`、链路本地、组播、未指定地址。
- 路径必须解析到 workspace 根内；拒绝符号链接逃逸、`..`、绝对路径、Windows UNC。
- 内部服务 Bearer token；外部部署强制 TLS；token 不写入日志。
- 匿名只读端点仅限：`harness-control` 的 `GET /health`（只返回 `{"status":"ok"}`），以及两个服务上的 `GET /metrics`（仅内网监听/内网网段可达）；其余接口（包括 `workspace-engine` 的 `/health`）一律 Bearer 鉴权。
- 同步网关拒绝超过 100 MiB 的单文件、超过 8 MiB 的单消息，超限返回结构化错误。
- Docker socket 只给 `workspace-engine`，且经 docker-socket-proxy 仅开放容器/卷/网络/exec 所需端点。

### 5.7 幂等与并发

- `exec_command` 不承诺幂等；由调用方用 `run_id + step_id` 做业务幂等。
- `create_checkpoint` 按 `(workspace_id, step_id)` 幂等：重复调用返回第一次结果，`noop=true`。
- 同步消息按 `event_id` 幂等；服务端保存已应用 `event_id`，重复消息返回旧 ACK。
- `merge_agent_branch` 按 `(workspace_id, agent_id, head_commit)` 幂等；重复合并返回上次 `MergeResult`。
- 同一 workspace 的快照、回滚、合并、文件应用必须持有 `filelock` 或 DB 租约；禁止并发写 Git 索引。

### 5.8 确定性边界

以下非确定性必须在 Trace 中记录，回放时复用：

- LLM 原始响应与 usage；
- 工具入参、出参、exit_code；
- 时钟时间（仅记录，不参与决策）；
- 随机 ID（由 Trace 记录，回放不复用 ID，只复用顺序）；
- 文件初始状态（workspace commit hash）；
- 网络/同步事件顺序。

决策逻辑不得依赖当前墙钟或随机数；预算的 wall-clock 是唯一例外，且必须记录起止时间。

### 5.9 资源配额

| 配额 | 默认 | 作用点 |
|---|---|---|
| 单 workspace CPU | 2 核 | `cpu_quota=200000`/`cpu_period=100000`，或 `nano_cpus=2_000_000_000` |
| 单 workspace 内存 | 2 GiB | `mem_limit=2g`，`memswap_limit=2g` |
| 单 workspace 进程 | 256 | `pids_limit=256` |
| 单 workspace 磁盘 | 10 GiB | 主工作区 + 对应 worktree 合计；卷所在 FS project quota；超限写失败 |
| 单命令超时 | 60s | `exec_command(timeout_sec=60)` |
| 单命令输出 | 1 MiB | 截断并标记 `truncated=true` |
| 单任务 Token | 60k | `BudgetGuard.max_tokens` |
| 单任务墙钟 | 300s | `BudgetGuard.max_wall_time_sec` |
| 单任务工具次数 | 50 | `BudgetGuard.max_tool_calls` |
| 活跃沙箱/租户 | 8 | workspace-engine 准入控制 |

### 5.10 平台说明

- Linux：完整支持 `setsid`、`kill -PGID`、cgroup、iptables、bbolt、fsnotify。
- Windows/macOS 开发：Docker Desktop 的 Linux 容器可用；进程组语义、网络代理、磁盘配额按 Linux 容器执行；宿主路径只作为 Docker volume 挂载，不直接进沙箱。
- 若 Docker Desktop 不支持某个内核特性，测试必须显式 skip 并记录原因，不得伪造通过。

### 5.11 测试策略（TDD 基线）

本节约束所有 Phase 的测试写法；各 Phase 的测试表只列用例，不重复规则。

#### 5.11.1 只测公开 Seam

测试只允许落在下表列出的公开边界；禁止测试私有方法、内部字段或“实现是否调用了某函数”。

| Seam | 公开接口 | 测试层级 |
|---|---|---|
| 沙箱 | `SandboxManager.create/start/exec_command/stop/get/list_active/reclaim_expired` | 单测（Fake Docker 边界）+ `-m docker` 集成 |
| 快照 | `WorkspaceSnapshotter.create_checkpoint/rollback_to*/get_diff/current_head/list_checkpoints` | 单测（真实临时 Git 仓库） |
| Swarm | `SwarmWorkspaceCoordinator.create_agent_workspace/merge_agent_branch/cleanup_agent_workspace` | 单测 + Docker 校验 |
| 引擎 HTTP | `/internal/v1/*` 的 9 条业务路由与错误信封 | HTTP 集成（TestClient） |
| 同步协议 | `sync_protocol.json` Schema、Go daemon CLI 与 WebSocket 消息 | Schema 单测 + Go 单测 + E2E |
| 同步网关 | `SyncGateway.handle_message/notify_cloud_change` 与 `/ws/sync/{workspace_id}` | WebSocket 集成（Fake Engine 边界） |
| Runtime | `HarnessRuntime.start/pause/resume/cancel/interrupt/status` | 异步单测（Scripted LLM / Fake Tool） |
| 打断 | `DuplexInterruptController.interrupt` | 异步单测（真实沙箱可选） |
| 治理 | `BudgetGuard.check_*`；`ContextCompactor.compact` | 单测（FakeClock） |
| Trace | `TraceRecorder.span/close`、`TrajectoryReplayer.replay`、`RegressionRunner.run` | 单测 + 固定 fixture Trace |
| EdgePilot API | `/api/v1/harness/*` | 后端集成（真实 SQLite/租户） |
| Inspector | 用户可见的 Trace/Diff/回滚/回放流程 | 前端组件测试（HTTP boundary stub） |
| 混沌演示 | `e2e_showcase.py` 的退出码与 PASS/FAIL | Compose E2E |

#### 5.11.2 Mock 只放在系统边界

允许替换：Docker SDK（`FakeDockerClient`）、LLM（`ScriptedLLM`）、工具注册表（`FakeToolRegistry`）、时钟（`FakeClock`）、外部 HTTP（`FakeEngineClient`）、网络故障（Toxiproxy）、前端 `fetch`。

禁止 mock：`SandboxManager`、`WorkspaceSnapshotter`、`HarnessRuntime`、`SyncGateway` 等本仓库自有类；也禁止为了断言“调用过某方法”而 mock 内部协作对象。Git 与文件系统使用真实 `tmp_path` 临时仓库，不 mock。

#### 5.11.3 好测试的硬规则

- **行为命名**：`test_<observable_behavior>`，例如 `test_two_agents_same_file_conflict`，不写 `test_calls_merge`。
- **独立期望值**：期望来自固定 fixture、已知字面量或 spec；不得用与实现相同的算法重算（例如不要用同样的 `sha256(concat(...))` 生成期望值）。
- **一个逻辑断言**：一个用例只验证一个行为；多个断言必须属于同一结果对象。
- **不断言调用顺序**：不校验 mock 调用次数/顺序，用最终状态、返回码、文件内容、Trace 事件等可观察结果。
- **不用 `sleep` 竞态**：等待条件用有界轮询（≤5s），禁止固定 `sleep` 推断完成。
- **隔离**：每个用例独立 `tmp_path`、workspace、`run_id`；不共享可变全局状态。
- **可重复**：同一用例连续运行 3 次结果一致；随机、时钟、端口必须注入或固定。
- **失败可诊断**：断言消息带 `run_id`、`step_id`、路径、命令输出摘要（截断）。
- **覆盖率不是门禁**：不以行覆盖率数字作为通过条件；以 §12 每行至少一个行为测试、且 §11.2 真实命令全绿为准。

#### 5.11.4 反模式（出现即拒绝合入）

- 测试私有函数、内部字段、日志文本、mock 调用序列。
- 通过直接读数据库/文件系统旁路接口验证（该路径本身就是被测 seam 时除外）。
- 把实现生成的同一快照/哈希当作期望值（同义反复）。
- 先写完整套测试再写实现（horizontal slicing）；必须按 §5.11.5 垂直切片。
- 用 mock 结果冒充真实 Docker/E2E 通过；skip 不写 `reason`。

#### 5.11.5 垂直切片（Red → Green）

每个 Phase 按“一个 seam → 一个失败测试 → 最小实现 → 下一个 seam”推进：

1. 先写当前切片唯一的失败测试，确认失败原因是“行为缺失”，不是语法/导入错误；
2. 只写让该测试通过的最小实现，不提前实现后续用例；
3. 测试绿后立即进入下一个切片；重构留到该 Phase 测试全绿后的 review，不在红绿循环中做；
4. 每个 Phase 的首个 tracer bullet 与顺序见各 Phase 的“测试顺序”小节；
5. 每个切片保留“红灯输出 → 绿灯输出”的终端摘要，作为 Phase 证据；没有红灯记录的测试视为未按 TDD 执行。

#### 5.11.6 固定 Fixture 清单

| Fixture | 内容 | 使用方 |
|---|---|---|
| `tests/fixtures/workspace-mini/` | 3 个文件、step-1/step-2 两次提交、期望 unified diff | P1 快照/回滚/合并 |
| `tests/fixtures/sync/` | 合法/非法信封、manifest、冲突消息、`needs_full` ACK | P2 协议/网关 |
| `tests/fixtures/llm/*.json` | ScriptedLLM 的固定响应序列与 usage | P3 状态机/打断；P5 演示 |
| `tests/fixtures/trace-mini/` | 1 个 run、5 步、含需脱敏字段的 Trace 目录 | P4 录制/回放/回归 |
| `tests/fixtures/chaos/` | 4 个场景的输入文件与期望断言 | P5 混沌演示 |

- Fixture 必须提交入库，由人工/独立脚本生成；**禁止用被测实现生成期望值**，否则测试同义反复。
- 涉及时间、端口、随机 ID 的 fixture 必须写死或在用例内注入固定值。

---

## 6. Phase 1：隔离 Workspace 与快照/合并引擎

### 6.1 目标与交付物

| 交付物 | 文件 | 验收 |
|---|---|---|
| 沙箱生命周期 | `workspace/sandbox.py` | 创建、启动、exec、超时杀进程组、TTL 回收 |
| 快照与回滚 | `workspace/snapshot.py` | 多步 checkpoint、幂等空变更、rollback、unified diff |
| Swarm 合并 | `workspace/swarm_merge.py` | worktree 隔离、冲突报告、校验失败回滚 |
| 模型 | `workspace/models.py` | Pydantic v2，`extra="forbid"` |
| 容器执行器 | `workspace/assets/harness-exec` | 容器内 PGID 包装 |
| 测试 | `tests/workspace/` | 单测 + Docker 集成测试 |

### 6.2 `SandboxManager`

#### 6.2.1 数据模型

```python
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ResourceLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 提示词中的 cpu_quota 直接映射 Docker cpu_quota/cpu_period；
    # nano_cpus 作为更粗粒度的等价写法，二者只能生效一个。
    cpu_quota: int | None = Field(default=None, ge=1_000)
    cpu_period: int = Field(default=100_000, ge=1_000)
    nano_cpus: int | None = Field(default=None, ge=100_000_000)
    mem_limit: str = "2g"
    memswap_limit: str = "2g"
    pids_limit: int = Field(default=256, ge=1)
    disk_quota_mb: int | None = Field(default=10_240, ge=1)
    nofile: int = Field(default=4096, ge=64)

    @model_validator(mode="after")
    def _cpu_mode(self) -> "ResourceLimits":
        if self.cpu_quota is None and self.nano_cpus is None:
            self.cpu_quota = 200_000  # 2 核 @ 100ms period
        if self.cpu_quota is not None and self.nano_cpus is not None:
            raise ValueError("cpu_quota 与 nano_cpus 只能设置一个")
        return self


class NetworkPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["none", "allowlist_proxy"] = "none"
    proxy_url: str | None = None
    allowed_domains: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _proxy_required(self) -> "NetworkPolicy":
        if self.mode == "allowlist_proxy" and not self.proxy_url:
            raise ValueError("allowlist_proxy 模式必须提供 proxy_url")
        return self


class SandboxSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    image: str = "omniharness/workspace:local"
    # 空值由 validator 设为 <workspaces_root>/<workspace_id>；调用方可传其子目录。
    workdir: str = ""
    # 工作区根：生产固定 /data/workspaces；本地单测可注入 tmp_path。
    # workspace-engine 收到请求后会强制覆盖为部署配置的 HARNESS_WORKSPACES_ROOT。
    workspaces_root: str = "/data/workspaces"
    # 引擎、控制面、沙箱共享同一命名卷，统一挂载到 /data/workspaces。
    volume_name: str = "workspace_data"
    limits: ResourceLimits = Field(default_factory=ResourceLimits)
    network: NetworkPolicy = Field(default_factory=NetworkPolicy)
    # 提示词兼容字段：true 等价于 network.mode="none"；
    # false 时必须显式给出 allowlist_proxy。
    network_disabled: bool = True
    # 容器创建时的基础环境；单次 exec 覆盖见 ExecHttpRequest.env（受白名单限制）。
    env: dict[str, str] = Field(default_factory=dict)
    ttl_sec: int = Field(default=3600, ge=60)
    labels: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _workspace_paths(self) -> "SandboxSpec":
        base = self.workspaces_root.rstrip("/")
        root = f"{base}/{self.workspace_id}"
        worktrees_root = f"{base}/.harness_worktrees/{self.workspace_id}"
        if not self.workdir:
            self.workdir = root
        if "/../" in f"{self.workdir}/" or self.workdir.startswith("/../"):
            raise ValueError("workdir 不能包含 ..")
        allowed_roots = (root, worktrees_root)
        if not any(
            self.workdir == allowed or self.workdir.startswith(allowed + "/")
            for allowed in allowed_roots
        ):
            raise ValueError(
                "workdir 必须位于 <workspaces_root>/<workspace_id> 或 "
                "<workspaces_root>/.harness_worktrees/<workspace_id> 内"
            )
        if not self.volume_name:
            raise ValueError("volume_name 不能为空")
        return self

    @model_validator(mode="after")
    def _network_mode(self) -> "SandboxSpec":
        if self.network_disabled and self.network.mode != "none":
            raise ValueError("network_disabled=true 时 network.mode 必须为 none")
        if not self.network_disabled and self.network.mode == "none":
            raise ValueError("network_disabled=false 时必须配置 allowlist_proxy")
        return self


class SandboxInfo(BaseModel):
    sandbox_id: str
    container_id: str
    workspace_id: str
    volume_name: str
    workdir: str
    status: Literal["created", "running", "stopped", "removed", "error"]
    created_at: datetime
    last_used_at: datetime


class ExecResult(BaseModel):
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool
    truncated: bool = False


class ReclaimReport(BaseModel):
    scanned: int
    removed: list[str]
    errors: list[dict]
```

> `SandboxSpec.workdir` 的**有效默认值**为 `<workspaces_root>/<workspace_id>`（生产即 `/data/workspaces/<workspace_id>`）。字段声明为空串，是为了让 `model_validator` 在拿到 `workspace_id` 后计算；调用方可显式传以下**两个合法根**之一及其子目录：
> 1. 主工作区：`/data/workspaces/<workspace_id>`；
> 2. 子 Agent 工作区：`/data/workspaces/.harness_worktrees/<workspace_id>/agent-<agent_id>`。
>
> `workspaces_root` 仅供本地单测注入临时根；`workspace-engine` 启动时读取 `HARNESS_WORKSPACES_ROOT`，对每个请求强制覆盖该字段并校验 `workdir`，调用方传入不同根会返回 `invalid_argument`。

#### 6.2.2 方法契约

```python
class SandboxManager:
    def __init__(self, docker_client, *, workspaces_root: Path = Path("/data/workspaces")) -> None: ...
    async def create(self, spec: SandboxSpec) -> SandboxInfo: ...
    async def start(self, sandbox_id: str) -> SandboxInfo: ...
    async def exec_command(
        self,
        sandbox_id: str,
        cmd: str | list[str],
        timeout_sec: float,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        on_output: Callable[[str, str], None] | None = None,
    ) -> ExecResult: ...
    async def stop(self, sandbox_id: str, *, remove_volume: bool = False) -> None: ...
    async def get(self, sandbox_id: str) -> SandboxInfo: ...
    async def list_active(self) -> list[SandboxInfo]: ...
    async def reclaim_expired(self, ttl_sec: int, *, remove_volumes: bool = False) -> ReclaimReport: ...
    @asynccontextmanager
    async def sandbox(self, spec: SandboxSpec) -> AsyncIterator[SandboxInfo]: ...
```

**语义**

- `create`：确保命名卷 `spec.volume_name`（默认 `workspace_data`）存在；该卷必须已挂载到 `workspace-engine` 的 `/data/workspaces`（`workspace-engine` 是 `/data/workspaces` 的唯一写者），否则返回 `sandbox_create_failed`（`detail.reason="volume_not_mounted"`）。创建容器但不启动，容器固定 `volumes={spec.volume_name: {"bind": "/data/workspaces", "mode": "rw"}}`；容器 `working_dir` 使用 `spec.workdir`；创建 `<workspaces_root>/<workspace_id>` 及其父目录；容器标签包含 `omniharness.managed=true`、`omniharness.workspace_id`、`omniharness.created_at`、`omniharness.last_used_at`、`omniharness.ttl_sec`。
- **路径一致性（默认 `workspace_data` 模式）**：`workspace-engine` 与所有沙箱容器以读写方式把同一卷挂到 `/data/workspaces`（`harness-control` 只读挂载用于断言）。worktree 目录仍位于 `/data/workspaces/.harness_worktrees/<workspace_id>/agent-<id>`，但 Git shadow repo（HEAD/config/hooks/worktrees）位于引擎私有根 `/data/harness_meta/<workspace_id>`，绝不挂载进沙箱；worktree 的 `.git` 指针只供引擎容器解析，沙箱内不执行 Git。禁止沙箱直接挂载宿主目录或使用 `/workspace` 作为工作根；仅 `HARNESS_ALLOW_HOST_BIND=true` 的 Linux 专机部署才允许把宿主 `/data/workspaces` 统一绑定到同名路径；Windows/macOS 开发只使用命名卷，不依赖宿主路径。生产路径下所有 Git 命令必须由 `workspace-engine` 容器执行，禁止宿主进程直接操作卷内 Git；单元测试可在临时目录模拟同等布局。若 `spec.volume_name` 不是默认 `workspace_data`，`workspace-engine` 必须把该独立卷也挂到 `/data/workspaces`，否则拒绝创建（`sandbox_create_failed`，`detail.reason="volume_not_mounted"`）。
- **引擎可见卷校验**：`workspace-engine` 启动后从自身容器 `Mounts` 读取挂载到 `/data/workspaces` 的卷名（失败时回退到 `HARNESS_VOLUME_NAME`，默认 `workspace_data`）；`create` 只接受该集合内的卷。
- **容器 hardening**：所有沙箱固定 `cap_drop=["ALL"]`、`security_opt=["no-new-privileges:true"]`、只读 rootfs、`/tmp` tmpfs（`rw,noexec,nosuid,size=64m`）、`nofile` ulimit，并保持 `mem_limit`/`memswap_limit`/`pids_limit`；默认 CPU 为 `cpu_quota=200000` + `cpu_period=100000`（与 `nano_cpus` 互斥）。
- `SandboxManager` 用内存映射 `sandbox_id -> container_id` 加速查找，同时以 `omniharness.sandbox_id` 标签兜底；进程重启后按标签重建映射，不依赖内存状态。
- 每次 `exec_command`/`get` 更新内存 `last_used_at` 并 best-effort 写回容器标签；同时节流写入引擎私有 `sandboxes.json`，进程重启后以“标签 ∪ 状态账本”的较新值为准。标签写失败只记日志，不影响执行。
- `start`：启动容器，执行 `exec true` 就绪探针；超过 2s 未就绪返回 `sandbox_start_failed`。
- `exec_command`：`cmd` 为 `list[str]` 时直接执行；为 `str` 时用 `/bin/sh -lc` 执行，并在 Trace 标记 `shell=true`。`cwd` 缺省为 `spec.workdir`，必须位于 `<workspaces_root>/<workspace_id>` 或 `<workspaces_root>/.harness_worktrees/<workspace_id>` 内；越界返回 `path_escape`。必须流式捕获 stdout/stderr；`on_output(stream, chunk)` 同步回调；输出超过 1 MiB 截断并置 `truncated=true`。
- 磁盘配额按 `<workspaces_root>/<workspace_id>` 与 `<workspaces_root>/.harness_worktrees/<workspace_id>` 的合计占用统计（XFS project quota 或等价的目录配额/用量监控）；共享卷不等于共享配额；超限返回 `quota_exceeded`（单测见 §6.5 `test_quota_exceeded_blocks_exec`）。EdgePilot 适配层必须保证 `workspace_id` 全局唯一（UUID 或 tenant 前缀），避免共享卷下跨租户同名目录碰撞。
- 共享卷权限：engine 与沙箱统一使用 UID/GID `10001`（或部署配置的一致值）；engine 创建 `/data/workspaces/<workspace_id>` 时设置 `0700`，worktree 根设置 `0770`，元数据根设置 `0700`，避免非 root 沙箱无法写入。若卷已存在且属主不是 `10001`，部署时必须执行一次性 `chown -R 10001:10001 /data/workspaces /data/harness_meta`（或等价的 init job），否则 engine 启动自检失败。**残余风险**：同 UID 下沙箱仍可跨 workspace 读写，P1 以单租户/受信代码为前提（§5.6）。
- `stop`：`SIGTERM` → 10s → `SIGKILL`；默认保留卷。`remove_volume=true` 时：若 `volume_name` 是共享卷 `workspace_data`，只删除 `<workspaces_root>/<workspace_id>` 目录，**绝不删除共享卷本身**；仅当该 workspace 没有其他活跃 sandbox 且调用方持有 workspace 租约时才删除，否则返回 `workspace_busy`。仅当使用独立卷时才删除该卷。
- Docker 调用重试：连接失败、429、5xx 最多 3 次指数退避（200ms/600ms/1.8s）；4xx 不重试；最终失败按 §5.3 映射错误码并记录 Docker 原始 `status_code` 到 `detail`。
- `reclaim_expired`：按标签扫描，`last_used_at + ttl_sec < now` 的容器强制删除；共享卷场景只清 workspace 子目录，且同一 workspace 仍有活跃 sandbox 时跳过清理；异常收集到 `errors`，不中断其他回收。
- 上下文管理器 `sandbox()` 在 `finally` 中调用 `stop`，异常退出也执行。

#### 6.2.3 进程组执行协议

镜像内提供 `/usr/local/bin/harness-exec`：

```sh
#!/bin/sh
set -eu
exec_id="${HARNESS_EXEC_ID:?missing HARNESS_EXEC_ID}"
mkdir -p /tmp/harness
setsid "$@" &
child=$!
echo "$child" > "/tmp/harness/${exec_id}.pgid"
wait "$child"
```

- `exec_command` 生成 `exec_id`，通过 Docker exec 环境变量传入；命令为 `["/usr/local/bin/harness-exec", ...]`。
- `setsid` 创建新会话，`child` 即 PGID。
- 超时/取消时，engine 执行 `docker exec <cid> kill -KILL -<pgid>`，杀整个进程组。
- **必须显式关闭底层流**：kill 之后，engine 立即关闭 Docker SDK 返回的 exec stream/socket（`stream.close()`、底层 `exec_socket.close()`，并释放 `exec_start(stream=True, demux=True)` 的生成器）；随后最多等待 1s 让读线程退出。原因：后台子孙进程可能仍持有 stdout/stderr 管道 fd，若不关闭 socket，流读取器会永久阻塞，导致 `exec_command` 无法返回。
- engine 在内存维护 `active_execs: dict[sandbox_id, list[tuple[exec_id, pgid]]]`：`exec_command` 启动后短轮询读取 `/tmp/harness/<exec_id>.pgid` 完成登记，exec 正常/异常结束均注销；进程重启后按沙箱内 PGID 文件重建。
- 只要触发超时，`ExecResult.timed_out` **恒为 `true`**；流关闭后执行 **2s 内 PGID 残留检查**：若 `kill -0 -<pgid>` 仍成功，记 `detail.pgid_leaked=true` 并递增 `harness_pgid_leak_total`，但不改变 `timed_out` 语义、不改判为 `exec_failed`；泄漏按告警处理并交由 `reclaim_expired` 兜底。
- 对 `shell=True` 的命令，PGID 覆盖 shell 及其所有子进程；禁止把 `&` 后台进程留给下一次 exec。

#### 6.2.4 异常退出清理

三层保障：

1. `sandbox()` 上下文 `finally` 清理；
2. `workspace-engine` 启动时和每 60s 调用 `reclaim_expired`；
3. 容器标签 `omniharness.managed=true` + `omniharness.owner_pid`，owner 进程消失且超过 TTL 时回收。

### 6.3 `WorkspaceSnapshotter`

#### 6.3.1 初始化

```bash
META=/data/harness_meta/<workspace_id>   # HARNESS_META_ROOT, never mounted into sandboxes
git --git-dir=$META --work-tree=<workspace> init
git --git-dir=$META config user.email harness@local
git --git-dir=$META config user.name OmniHarness
git --git-dir=$META add -A
git --git-dir=$META commit -m "baseline" --allow-empty
```

- 所有 Git 调用由 engine 加硬化参数：`GIT_CONFIG_NOSYSTEM=1`、`GIT_CONFIG_GLOBAL=/dev/null`、`GIT_CONFIG_SYSTEM=/dev/null`、`GIT_TERMINAL_PROMPT=0`、`-c core.hooksPath=<引擎私有空目录>`、`-c core.fsmonitor=false`、`-c core.attributesFile=/dev/null`。Repo config 由 engine 独占，沙箱不可写。
- `.harness_git/info/exclude` 等价文件位于 `$META/info/exclude`，写入 `.harness_git/`、`.harness_logs/`、`.harness_worktrees/`、以及默认忽略项。
- 不读写用户自己的 `.git`；用户 `.git` 作为普通未跟踪目录被排除。
- 额外忽略：`node_modules/`、`.venv/`、`__pycache__/`、`*.pyc`、`dist/`、`build/`、`.pytest_cache/`、`.mypy_cache/`、`.ruff_cache/`、`*.log`、`.harness_sync.db*`。
- 允许 workspace 根下 `.harnessignore` 追加规则；语法为 gitignore 子集（`#` 注释、`!` 反选、`*`、`**`、结尾 `/`）。

#### 6.3.2 数据模型

```python
class Checkpoint(BaseModel):
    step_id: str
    commit_hash: str
    parent_hash: str | None
    noop: bool
    files_changed: int
    insertions: int
    deletions: int
    created_at: datetime
    metadata: dict = Field(default_factory=dict)
```

#### 6.3.3 方法契约

```python
class WorkspaceSnapshotter:
    def __init__(self, workspace_dir: Path) -> None: ...
    def init(self) -> str: ...
    def create_checkpoint(self, step_id: str, metadata: dict | None = None) -> Checkpoint: ...
    def create_checkpoint_hash(self, step_id: str, metadata: dict | None = None) -> str: ...
    def rollback_to(self, commit_hash: str) -> None: ...
    def rollback_to_step(self, step_id: str) -> None: ...
    def get_diff(self, from_hash: str, to_hash: str) -> str: ...
    def current_head(self) -> str: ...
    def list_checkpoints(self) -> list[Checkpoint]: ...
    def create_branch(self, name: str, from_hash: str) -> str: ...
    def checkout_branch(self, name: str) -> None: ...
```

**语义**

- `create_checkpoint`：
  1. 获取 workspace 文件锁；
  2. `git add -A`；
  3. `git diff --cached --quiet` 判断是否有变更；
  4. 无变更：返回 `Checkpoint(noop=True, commit_hash=HEAD)`，**不创建空提交**，不抛异常；
  5. 有变更：`git commit -m "checkpoint:<step_id>"`，记录 `parent_hash`、`--stat` 解析的 files/insertions/deletions；
  6. 在 `$META/checkpoints.jsonl` 追加元数据；重复 `step_id` 直接返回首次结果。
- `create_checkpoint_hash`：提示词 `create_checkpoint(step_id, metadata) -> commit_hash` 的直接兼容方法；内部调用 `create_checkpoint` 并返回 `Checkpoint.commit_hash`。
- `rollback_to_step`：按 `step_id` 在 `$META/checkpoints.jsonl` 中解析 commit，再调用 `rollback_to`；满足提示词“按 step_id 回滚”的直接入口。
- `rollback_to`：校验 commit 存在；`git reset --hard <hash>`；`git clean -fdx -e .git -e .harness_git -e .harness_logs -e .harness_worktrees -e .harness_sync.db -e '.harness_sync.db-*'`；清理后 `git status --porcelain` 必须为空。显式 `-e .git` 保护用户仓库，不依赖 Git 对嵌套仓库的隐式跳过行为。
- `get_diff`：`git diff --unified=3 --no-color <from> <to>`；`from` 为空时用 `git show --format= --unified=3 <to>`。
- `create_branch` / `checkout_branch`：分支名必须匹配 `[a-zA-Z0-9_./-]+`，拒绝 `..`、`~`、`^`、`:`、空格。
- 所有 Git 调用用 `subprocess.run(..., check=True, capture_output=True)`，禁止 `shell=True`；失败抛 `checkpoint_failed` 并带 stderr 摘要。
- 并发：`filelock.FileLock(<META>/harness.lock)`；同一 workspace 的 Git 操作串行。
- 幂等账本：`<META>/checkpoints.jsonl` 记录首次 `step_id -> commit`；重复 `step_id` 返回首次 commit（含重启后）。`<META>/replay.json` 保存 merge 与批量幂等结果。

### 6.4 `SwarmWorkspaceCoordinator`

#### 6.4.1 Worktree 布局

```text
/data/workspaces/                         # workspace_data 卷，引擎/控制面/沙箱统一挂载点
├── <workspace_id>/                       # 主工作区，分支 main（不含 Git 元数据）
└── .harness_worktrees/
    └── <workspace_id>/
        ├── agent-<agent_id>/             # 子 Agent 工作目录
        └── ...

/data/harness_meta/                       # 引擎私有卷，绝不挂载进沙箱
└── <workspace_id>/                       # shadow Git dir（HEAD/config/hooks/worktrees）
    ├── checkpoints.jsonl
    └── replay.json
```

- 每个子 Agent：`git worktree add -b agent/<agent_id> /data/workspaces/.harness_worktrees/<workspace_id>/agent-<agent_id> <base_hash>`。
- worktree 目录不在主工作区内，避免被快照/监听递归包含；其 `.git` 指针指向 `/data/harness_meta/<workspace_id>/worktrees/...`，只由引擎解析；沙箱只把它当普通工作目录。
- `<workspaces_root>/.harness_worktrees/<workspace_id>` 是沙箱的**第二合法根**：`SandboxSpec.workdir` 与 `exec_command.cwd` 均允许落在该根及其子目录内（见 §6.2.1、§6.2.2）；该目录不参与主工作区快照，也不参与端侧同步。
- 主分支默认 `main`；`base_hash` 默认当前 HEAD。
- 子 Agent 完成后，其分支 HEAD 即交付物；worktree 可保留到合并完成或人工检查结束。

#### 6.4.2 数据模型

```python
class AgentWorkspace(BaseModel):
    agent_id: str
    branch: str
    worktree_path: str
    base_hash: str
    head_hash: str | None


class MergeResult(BaseModel):
    agent_id: str
    status: Literal["merged", "conflict", "verification_failed", "error", "noop"]
    branch: str
    target_branch: str
    pre_merge_hash: str
    merge_commit: str | None
    conflict_files: list[str] = Field(default_factory=list)
    conflict_blocks: dict[str, str] = Field(default_factory=dict)
    verify_exit_code: int | None = None
    verify_stdout: str = ""
    verify_stderr: str = ""
    rolled_back: bool = False
    message: str = ""
```

#### 6.4.3 方法契约

```python
class SwarmWorkspaceCoordinator:
    def __init__(
        self,
        snapshotter: WorkspaceSnapshotter,
        workspace_dir: Path,
        *,
        worktrees_root: Path | None = None,
        target_branch: str = "main",
        sandbox_manager: SandboxManager | None = None,
        sandbox_spec: SandboxSpec | None = None,
        workspaces_root: Path = Path("/data/workspaces"),
    ) -> None: ...

    def create_agent_workspace(self, agent_id: str, base_branch: str | None = None) -> AgentWorkspace: ...
    def list_agent_workspaces(self) -> list[AgentWorkspace]: ...
    def merge_agent_branch(
        self,
        agent_id: str,
        verify_cmd: str | None = None,
        *,
        verify_timeout_sec: float = 120.0,
    ) -> MergeResult: ...
    def cleanup_agent_workspace(self, agent_id: str) -> None: ...
```

- `workspaces_root` 默认 `/data/workspaces`；生产锁定该值，本地单测可注入 `tmp_path`。
- `worktrees_root` 缺省为 `<workspaces_root>/.harness_worktrees/<workspace_id>`；所有 worktree 必须位于 `workspaces_root` 卷内，禁止落到宿主临时目录。
- `workspace_dir` 必须是 `<workspaces_root>/<workspace_id>`；若传入其他路径直接拒绝，避免 `.git` 指针在引擎/沙箱间不一致；单测通过注入临时 `workspaces_root` 模拟同等布局。

**合并流程**

0. 若 `verify_cmd` 非空但未注入 `sandbox_manager`，在合并前直接返回 `status="error"`、`message="sandbox_required"`，不推进目标分支。
1. 校验 agent worktree 与分支存在，取 `head_hash`；若 `head_hash == pre_merge_hash`，返回 `noop`。
2. 对目标分支加锁；`pre_merge_hash = target HEAD`。
3. `git merge --no-ff agent/<agent_id> -m "merge:<agent_id>"`。
4. 冲突：
   - `git diff --name-only --diff-filter=U` 取冲突文件；
   - 读取冲突文件，提取 `<<<<<<<` / `=======` / `>>>>>>>` 块，截断到每文件 16 KiB；
   - `git merge --abort`；
   - `git reset --hard <pre_merge_hash>`；
   - 返回 `status="conflict"`、`rolled_back=True`，不推进目标分支。
5. 无冲突：得到 `merge_commit`。
6. 若 `verify_cmd` 提供：在**新沙箱**中挂载目标分支 worktree，执行校验命令；超时/非零退出：
   - 记录 exit_code/stdout/stderr（截断）；
   - `git reset --hard <pre_merge_hash>`；
   - 保留 agent 分支供排查；
   - 返回 `status="verification_failed"`、`rolled_back=True`。
7. 校验通过：目标分支停留在 `merge_commit`，返回 `status="merged"`、`rolled_back=False`。
8. 任何 Git/沙箱异常：回滚到 `pre_merge_hash`，返回 `status="error"`，`message` 带错误码。

- 校验期间持有目标 workspace 互斥锁属于**预期安全设计**：防止校验过程中并发文件写入污染测试结论；代价是该 workspace 的 exec/files 操作需等待，调用方应按 150s HTTP 超时退避重试。默认 `verify_timeout_sec=120`，超时按 `verification_failed` 回滚。

**校验沙箱**

- 必须使用 `SandboxManager` 创建全新容器，不复用子 Agent 的容器。
- 网络默认 `none`；需要安装依赖时使用 `allowlist_proxy` + 预置缓存。
- 校验命令工作目录为目标 worktree，环境变量只注入 `CI=true`、`HARNESS_VERIFY=1`。
- 校验结果写入 Trace `TOOL_EXEC` / `MERGE_VERIFY` span 与 `MergeResult`。

### 6.5 Phase 1 测试

| 测试文件 | 用例（公开行为） | Given → When | Then（可观察结果） | 层级/边界 |
|---|---|---|---|---|
| `tests/workspace/test_models.py` | `test_rejects_workdir_outside_allowed_roots` | Given `workdir=/tmp/evil` → 构造 `SandboxSpec` | 抛 `ValidationError`，不触达 Docker | 单测 |
| `tests/workspace/test_models.py` | `test_accepts_agent_worktree_root` | Given `workdir=<root>/.harness_worktrees/ws/agent-a` → 构造 | 模型接受，`workdir` 保持原值 | 单测 |
| `tests/workspace/test_sandbox.py` | `test_create_returns_running_sandbox` | Given FakeDocker 与命名卷 → `create` + `start` | `get(sandbox_id).status == "running"`，`workdir` 正确 | 单测（Docker 边界替身） |
| `tests/workspace/test_sandbox.py` | `test_stop_makes_sandbox_unavailable` | Given 运行中的沙箱 → `stop` | `get` 抛 `sandbox_not_found`；共享卷仍存在 | 单测（Docker 边界替身） |
| `tests/workspace/test_sandbox.py` | `test_reclaim_expired_removes_only_idle` | Given 两个沙箱，一个超过 TTL → `reclaim_expired` | `removed` 只含 idle；另一个仍 `running` | 单测（Docker 边界替身） |
| `tests/workspace/test_sandbox.py` | `test_quota_exceeded_blocks_exec` | Given 占用超过 `disk_quota_mb` → `exec_command` | 返回 `quota_exceeded`，命令未产生输出 | 单测（Docker 边界替身） |
| `tests/workspace/test_sandbox_docker.py`（`-m docker`） | `test_exec_timeout_kills_process_group` | Given 真实容器执行 `sh -c 'sleep 60 & wait'` → timeout 1s | `timed_out=True`；容器内无 `sleep 60`；exec stream 已关闭 | 真实 Docker |
| `tests/workspace/test_sandbox_docker.py`（`-m docker`） | `test_container_destroy_and_reclaim` | Given 真实容器与共享卷 → `stop(remove_volume=True)` / `reclaim_expired` | 容器与 workspace 子目录消失；共享卷 `workspace_data` 保留 | 真实 Docker |
| `tests/workspace/test_paths.py` | `test_worktree_gitdir_points_to_engine_private_metadata` / `test_engine_sandbox_shared_volume_path` | Given 引擎与沙箱均挂载同一卷 → 创建 worktree 并读取 `.git` | `gitdir` 指向 `/data/harness_meta/...`（沙箱不可见）；沙箱内 `pwd` 与 workdir 一致 | 单测 + 集成（Docker） |
| `tests/workspace/test_engine_api.py` | `test_engine_requires_bearer` | Given 无 token → `POST /internal/v1/sandboxes` | `401`，`code="auth_failed"`，不泄露 token 是否存在 | HTTP 集成 |
| `tests/workspace/test_engine_api.py` | `test_checkpoint_is_idempotent` | Given 同一 `(workspace_id, step_id)` 调用两次 → 两次 `POST /checkpoints` | 两次返回同一 `commit_hash`，第二次 `noop=True` | HTTP 集成 |
| `tests/workspace/test_snapshot.py` | `test_checkpoint_rollback_multi_step` | Given 文件依次处于 step-1/step-2 → `rollback_to_step("step-1")` | 文件内容与 tree 等于 step-1；`get_diff` 等于固定 fixture diff；用户 `.git` 完好 | 单测（真实临时 Git） |
| `tests/workspace/test_snapshot.py` | `test_checkpoint_without_changes_is_noop` | Given 无文件变化 → 同一 `step_id` 再 checkpoint | `noop=True`，`commit_hash` 不变，不抛空提交异常 | 单测（真实临时 Git） |
| `tests/workspace/test_swarm_merge.py` | `test_two_agents_same_file_conflict` | Given 两个 worktree 修改同一行 → 先合并 A 再合并 B | B `status="conflict"`；冲突文件/块存在；目标 HEAD 仍为 A 的 merge commit | 单测（真实临时 Git） |
| `tests/workspace/test_swarm_merge.py` | `test_verification_failure_rolls_back` | Given 校验命令返回非零 → `merge_agent_branch(verify_cmd=...)` | `status="verification_failed"`、`rolled_back=True`；目标 HEAD 回到 `pre_merge_hash`；agent 分支保留 | 单测 + Docker 校验 |
| `tests/workspace/test_swarm_merge.py` | `test_merge_passes_verification` | Given 校验命令返回 0 → `merge_agent_branch(verify_cmd=...)` | `status="merged"`；目标 HEAD 等于 `merge_commit` | 单测 + Docker 校验 |

**测试顺序（Red → Green Tracer Bullets）**

1. `test_rejects_workdir_outside_allowed_roots` → 实现 `SandboxSpec` 路径校验；
2. `test_accepts_agent_worktree_root` → 加入第二合法根；
3. `test_create_returns_running_sandbox` → 实现 `create/start/get`（Fake Docker 边界）；
4. `test_stop_makes_sandbox_unavailable` → 实现 `stop` 与共享卷保留；
5. `test_reclaim_expired_removes_only_idle` → 实现 TTL 回收；
6. `test_quota_exceeded_blocks_exec` → 实现配额检查；
7. `test_exec_timeout_kills_process_group` → 实现 `harness-exec` + PGID kill（此步起需要真实 Docker）；
8. `test_checkpoint_without_changes_is_noop` → 实现 Git shadow repo 与幂等空变更；
9. `test_checkpoint_rollback_multi_step` → 实现回滚、diff、`.git` 保护；
10. `test_two_agents_same_file_conflict` → 实现 worktree 与冲突报告；
11. `test_verification_failure_rolls_back` / `test_merge_passes_verification` → 实现 Merge Gate 校验与回滚；
12. `test_engine_requires_bearer` / `test_checkpoint_is_idempotent` → 最后接 HTTP 路由，复用已绿的领域实现。

### 6.6 Phase 1 验收命令

```bash
cd OmniHarness
python -m pytest tests/workspace -q
python -m pytest tests/workspace -q -m docker   # 需要本机 Docker
```

**门禁**：上述全部通过；`SandboxManager`、`WorkspaceSnapshotter`、`SwarmWorkspaceCoordinator` 的公开方法均有类型注解与结构化日志；`tests/workspace` 覆盖提示词要求的 3 个场景，函数名固定为 `test_exec_timeout_kills_process_group`、`test_checkpoint_rollback_multi_step`、`test_two_agents_same_file_conflict`。

**性能基线（参考机，Linux + 本地 SSD）**：

- 热路径 `create + start`（镜像/卷/网络已就绪）p95 ≤ 2s；冷路径 ≤ 5s。
- 10k 文件工作区 `create_checkpoint` p95 ≤ 1s；`rollback_to` p95 ≤ 500ms。
- 超过 100k 文件时记录告警，建议拆分 workspace；不得静默超时。

### 6.7 Phase 1 时序图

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

### 6.8 workspace-engine 内部 HTTP API（端口 8101）

`workspace-engine` 只暴露内网 HTTP；控制面、Runtime、Sync Gateway 通过它操作容器与工作区，不直接持有 Docker socket。所有业务路由前缀 `/internal/v1`；健康检查 `GET /health` 同样鉴权。

**通用约束**

- 鉴权：每个请求必须携带 `Authorization: Bearer <HARNESS_ENGINE_TOKEN>`；缺失/错误返回 `401` + `auth_failed`，不泄露 token 是否存在。
- 请求/响应全部使用 Pydantic v2 模型，输入模型 `model_config = ConfigDict(extra="forbid")`；未知字段直接 `422`。
- 成功响应为直接 JSON；失败响应统一：`{"code": "...", "message": "...", "detail": {...}|null, "trace_id": "..."}`。
- 路径参数 `workspace_id` 必须匹配 `^[a-zA-Z0-9_-]{1,64}$`；checkpoint/rollback/diff/files 等业务路径必须解析到 `/data/workspaces/<workspace_id>` 内，exec 的 `cwd` 允许主工作区或对应 `.harness_worktrees/<workspace_id>` 根；越界返回 `path_escape`。
- 所有请求带 `X-Request-Id`（缺省由 engine 生成）；日志与 Trace 记录 `request_id`、`sandbox_id`、`workspace_id`、`step_id`。
- 超时：`exec` 的 HTTP 超时 = `timeout_sec + 5s`；`kill_pgid` 3s；`checkpoint/rollback/diff` 30s；`files/batch` 60s；`swarm/merge` 150s（其中 verify 默认 120s）。
- 幂等：`checkpoints` 按 `(workspace_id, step_id)`；`files/batch` 按 `batch_id`；`swarm/merge` 按 `(workspace_id, agent_id, head_commit)`。重复请求返回首次结果。
- 单 workspace 的 `exec`、`rollback`、`files/batch`、`swarm/merge` 通过 workspace 租约串行化；冲突返回 `409 workspace_busy`，由调用方退避重试。

**请求/响应模型**

```python
class ExecHttpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cmd: str | list[str]
    timeout_sec: float = Field(gt=0, le=3600)
    cwd: str | None = None
    # 单次命令覆盖环境，仅允许白名单键（PATH/LANG/LC_*/CI/HARNESS_*）。
    env: dict[str, str] | None = None


class KillPgidRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pgid: int | None = Field(default=None, ge=1)


class CheckpointRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    step_id: str = Field(min_length=1, max_length=128)
    metadata: dict = Field(default_factory=dict)


class RollbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    step_id: str = Field(min_length=1, max_length=128)


class FileOp(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Literal["UPSERT", "DELETE"]
    path: str
    sha256: str | None = None
    base_sha256: str | None = None
    patch_or_content: dict | None = None


class FileBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    batch_id: str = Field(min_length=1, max_length=128)
    ops: list[FileOp] = Field(min_length=1)


class FileBatchResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    applied: int
    revision: int
    failed: list[dict] = Field(default_factory=list)
    conflicts: list[dict] = Field(default_factory=list)


class MergeHttpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(min_length=1, max_length=64)
    verify_cmd: str | None = None
```

**路由表**

| 方法 | 路径 | 请求 | 成功响应 | 服务端处理函数 |
|---|---|---|---|---|
| POST | `/internal/v1/sandboxes` | `SandboxSpec` | `SandboxInfo` | `SandboxManager.create` + `start` |
| POST | `/internal/v1/sandboxes/{sandbox_id}/exec` | `ExecHttpRequest` | `ExecResult` | `SandboxManager.exec_command` |
| POST | `/internal/v1/sandboxes/{sandbox_id}/kill_pgid` | `KillPgidRequest` | `{"killed": bool, "pgid": int}` | `SandboxPort.kill_process_group` |
| DELETE | `/internal/v1/sandboxes/{sandbox_id}` | query `remove_volume=false` | `{"removed": true}`；sandbox 不存在返回 `204` | `SandboxManager.stop` |
| POST | `/internal/v1/workspaces/{workspace_id}/checkpoints` | `CheckpointRequest` | `Checkpoint` | `WorkspaceSnapshotter.create_checkpoint` |
| POST | `/internal/v1/workspaces/{workspace_id}/rollback` | `RollbackRequest` | `{"rolled_back": true, "commit_hash": "..."}` | `WorkspaceSnapshotter.rollback_to_step` |
| GET | `/internal/v1/workspaces/{workspace_id}/diff` | query `from_hash`, `to_hash` | `{"diff": "...", "truncated": bool}` | `WorkspaceSnapshotter.get_diff` |
| POST | `/internal/v1/workspaces/{workspace_id}/files/batch` | `FileBatchRequest` | `FileBatchResult` | workspace-engine 文件应用服务（`/data/workspaces` 唯一写者） |
| POST | `/internal/v1/workspaces/{workspace_id}/swarm/merge` | `MergeHttpRequest` | `MergeResult` | `SwarmWorkspaceCoordinator.merge_agent_branch` |

**逐路由语义**

- `POST /sandboxes`：先校验 `SandboxSpec`（`workdir` 必须在 `/data/workspaces/<workspace_id>` 内），再 `create` + `start`；返回就绪的 `SandboxInfo`。创建失败不留下半启动容器；异常按 §5.3 映射。
- `POST /sandboxes/{id}/exec`：调用 `exec_command`；`cwd` 缺省 `SandboxInfo.workdir`，允许落在主工作区或 worktree 根内；HTTP 返回聚合后的 `ExecResult`（不提供流式 HTTP 响应）；`timed_out=true` 仍返回 `200`，由调用方决定是否回滚；Docker/路径错误返回 `4xx/5xx`。`ExecHttpRequest.env` 是**单次命令覆盖环境**，只允许白名单键（`PATH/LANG/LC_*/CI/HARNESS_*`），拒绝注入宿主敏感变量；`SandboxSpec.env` 是容器创建时的基础环境，两者作用域不同。
- `POST /sandboxes/{id}/kill_pgid`：`pgid` 缺省时强杀该沙箱 `active_execs` 中登记的全部活跃 PGID；无活跃 exec 返回 `200 {"killed": false}`；sandbox 不存在返回 `404`。该接口用于 Barge-in 的快速止损，幂等。
- `DELETE /sandboxes/{id}`：先获取 workspace 租约并确认该 workspace 没有其他活跃 sandbox，否则 `409 workspace_busy`；停止容器后，`remove_volume=true` 只删除 `<workspaces_root>/<workspace_id>` 目录，**不删除共享卷 `workspace_data`**；sandbox 不存在返回 `204`（幂等）。
- `POST /checkpoints`：按 `step_id` 幂等；空变更返回 `noop=true` 的 `Checkpoint`；Git 失败返回 `checkpoint_failed`。
- `POST /rollback`：按 `step_id` 解析 commit 并回滚；`step_id` 不存在返回 `404 checkpoint_not_found`；存在活跃 exec 时先 kill PGID 再回滚，仍失败返回 `409 workspace_busy`。
- `GET /diff`：`to_hash` 必须为 40/64 位十六进制 commit，`from_hash` 可为空（等价 `git show`）否则同样校验；workspace 不存在返回 `404 workspace_not_found`；非法返回 `400`；diff 使用 unified 3 行上下文，超大 diff 截断到 256 KiB 并置 `truncated=true`。`files/batch` 的路径显式拒绝 `.harness_git/`、`.git/` 与引擎元数据根。
- `POST /files/batch`：workspace-engine 是 `/data/workspaces` 的**唯一写者**；先校验整批路径与 `base_sha256`，再逐文件「临时文件 → fsync → os.replace」；任一文件失败即停止，返回 `FileBatchResult`（已应用数量、失败项、权威 `revision`），不谎报整批成功；`batch_id` 幂等，重复请求返回首次结果且不重复写。
- `POST /swarm/merge`：调用 Merge Gate；冲突/校验失败仍返回 `200` + `MergeResult`，由调用方读取 `status`；基础设施错误返回 `5xx`。
- `GET /health`：返回 `{"status":"ok","docker":"ok|degraded"}`；**同样校验 Bearer token**，不做匿名放行。`GET /metrics` 是 engine 唯一的匿名只读端点（Prometheus 文本），仅内网可达。

**错误码补充**

除 §5.3 外，本 API 增加：

| code | HTTP | 场景 |
|---|---|---|
| `workspace_busy` | 409 | 同一 workspace 有活跃 exec/merge/rollback |
| `workspace_not_found` | 404 | workspace 目录或卷不存在 |
| `sandbox_not_found` | 404 | sandbox_id 不存在 |
| `invalid_argument` | 400 | query/body 字段非法（非 Pydantic 422 的语义错误） |
| `internal_error` | 500 | 未分类异常（只返回 request_id，不泄露堆栈） |

---

## 7. Phase 2：Go 端侧守护进程与端云增量同步对账

### 7.1 同步协议

#### 7.1.1 消息信封

`OmniHarness/proto/sync_protocol.json` 定义 JSON Schema，字段如下：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `msg_id` | string uuid | 是 | 幂等去重键 |
| `event_id` | string uuid | UPSERT/DELETE/CONFLICT 时是 | 变更事件唯一 ID |
| `workspace_id` | string | 是 | 工作区 |
| `device_id` | string | 是 | 端侧设备标识 |
| `revision` | integer ≥0 | 是 | 发送方已知/提交的单调版本 |
| `operation` | enum | 是 | `UPSERT` / `DELETE` / `SYNC_ACK` / `CONFLICT` / `HELLO` / `RECONCILE` / `ERROR` |
| `path` | string | UPSERT/DELETE 时是 | POSIX 相对路径 |
| `sha256` | string 64 hex | UPSERT 时是 | 变更后完整文件哈希 |
| `base_sha256` | string/null | 否 | 变更前哈希；删除时为旧哈希 |
| `patch_or_content` | object/null | UPSERT 时是 | 见 §7.1.2 |
| `manifest_root` | string | HELLO/RECONCILE 时是 | Merkle 根 |
| `manifest` | array | HELLO/RECONCILE 时是 | `{path, sha256, size, mode, deleted}` |
| `ack_msg_id` | string | SYNC_ACK 时是 | 被确认的消息 |
| `applied_revision` | integer | SYNC_ACK 时是 | 服务端应用后的 revision |
| `needs_full` | boolean | 否 | 仅 `SYNC_ACK` 出现；`true` 表示服务端要求重发 `full` 内容，默认 `false` |
| `conflict` | object | CONFLICT 时是 | `{path, local_sha256, remote_sha256, base_sha256, local_conflict_path}` |
| `code` | string | ERROR 时是 | 机器可读错误码（如 `sync_conflict`、`quota_exceeded`） |
| `message` | string | ERROR 时是 | 人类可读说明 |
| `retryable` | boolean | 否 | 仅 `ERROR` 出现；`true` 表示端侧应保留并重试同一事件 |
| `timestamp` | string RFC3339 | 是 | 发送时间 |

`ERROR` 是与其他操作同级的一等信封：必须携带完整相关字段（`msg_id/workspace_id/device_id/revision/timestamp`）以及 `code`、`message`；`ack_msg_id`/`event_id` 用于关联被拒绝的消息，`retryable` 区分永久冲突与可重试故障。两端均通过同一 JSON Schema 校验 `ERROR`，不得发送缺少关联字段的裸错误对象。

#### 7.1.2 `patch_or_content`

```json
{"kind": "full", "sha256": "<hex>", "data_b64": "..."}
```

```json
{"kind": "unified_diff", "base_sha256": "<hex>", "diff": "--- a/...\n+++ b/...\n"}
```

```json
{
  "kind": "chunks",
  "chunk_size": 262144,
  "full_sha256": "<hex>",
  "chunks": [
    {"offset": 0, "sha256": "<hex>", "data_b64": "..."}
  ]
}
```

- 文本（UTF-8 且 < 1 MiB）：优先 `unified_diff`；服务端校验 `base_sha256` 后用 `patch-ng` 应用；失败则回退 `full` 并返回 `SYNC_ACK` 带 `needs_full=true`。
- 二进制或 ≥ 1 MiB：`chunks`，固定 256 KiB 偏移；服务端按 offset 写入临时文件，校验 `full_sha256` 后原子替换。
- 小于 16 KiB：允许 `full`。
- 所有内容写入临时文件 + `fsync` + `os.replace`；禁止原地覆盖。

#### 7.1.3 Revision 与对账

- `revision` 由服务端按 workspace 单调递增；每次成功应用一批消息 +1。
- 客户端保存 `local_revision`（最后 ACK）与每个文件的 `(sha256, size, mode, last_synced_sha256)`；`last_synced_sha256` 只在收到 `SYNC_ACK` 或完成云端下载后更新，是对账时的 `base_sha256` 来源。
- `HELLO`：客户端发送 `workspace_id/device_id/local_revision/manifest_root/manifest`。
- `RECONCILE`：服务端返回 `server_revision/manifest_root/manifest`。
- 双方按 §7.1.4 计算差异；客户端补发本地新增/修改，服务端补发云端新增/修改。
- `manifest_root = sha256(concat(sorted(path + "\0" + sha256 + "\n")))`；空清单为 SHA-256 空串。

#### 7.1.4 冲突判定矩阵

| 本地相对 base | 云端相对 base | 动作 |
|---|---|---|
| 未变 | 未变 | 跳过 |
| 变 | 未变 | 上传 UPSERT |
| 未变 | 变 | 下载并应用 |
| 变 | 变，hash 相同 | 跳过 |
| 变 | 变，hash 不同 | **CONFLICT** |
| 删除 | 未变 | 上传 DELETE |
| 未变 | 删除 | 本地删除 |
| 删除 | 变 | CONFLICT（远程保留） |
| 变 | 删除 | CONFLICT（远程删除不自动应用） |

冲突处理固定规则：

- 服务端/云端版本保留在 `path`；
- 本地版本重命名为 `<path>.local.conflict`；若已存在，追加 `.1`、`.2`，绝不覆盖；
- 发送 `CONFLICT`，包含双方 hash 与 `local_conflict_path`；
- 冲突未解决前，同一 `path` 不再自动同步，直到用户/上层决策。

### 7.2 Go 端侧守护进程

#### 7.2.1 分层

```text
cmd/edge-daemon/
├── main.go              # flag、信号、装配
├── watcher/             # fsnotify、防抖、忽略、SHA-256
├── store/               # bbolt：meta/events/files/acks
├── transport/           # WebSocket、重连、鉴权、消息编解码
└── reconciler/          # manifest、diff、冲突、suppress
```

#### 7.2.2 CLI 与配置

```bash
edge-daemon \
  --workspace-id demo-ws \
  --local-dir ./demo-workspace \
  --cloud-ws-url ws://127.0.0.1:8100/ws/sync/demo-ws \
  --token "$HARNESS_SYNC_TOKEN" \
  --db /data/edge/.harness_sync.db \
  --debounce-ms 200
```

- 支持环境变量 `HARNESS_WORKSPACE_ID`、`HARNESS_LOCAL_DIR`、`HARNESS_CLOUD_WS_URL`、`HARNESS_SYNC_TOKEN`。
- `--db` 必须位于 `--local-dir` 之外；默认 `~/.omniharness/<workspace_id>.db`，容器内固定 `/data/edge/.harness_sync.db`。
- `--debounce-ms` 默认 200，最小 50，最大 2000。
- 收到 `SIGINT/SIGTERM` 时停止监听、flush bbolt、关闭 WebSocket。

#### 7.2.3 Watcher

- `fsnotify` 递归监听；新目录动态 `Add`。
- 200ms 防抖：同一路径在窗口内多次事件合并为一次；批量提交。
- 忽略规则：
  - 内置：`.git/`、`.harness_git/`、`.harness_sync.db*`、`node_modules/`、`__pycache__/`、`.venv/`、`dist/`、`build/`、`*.pyc`、`*.log`、临时文件 `*.swp`、`*~`。
  - `.gitignore` 子集：`#` 注释、空行、`!` 反选、`*`、`**`、结尾 `/`、`?`。
  - 用户 `.harnessignore` 追加。
- 事件：`CREATE`、`WRITE`、`REMOVE`、`RENAME`、`CHMOD`；目录事件展开为文件事件。
- 计算 SHA-256；写事件若 hash 与上次相同则跳过（防抖/元数据变更）。
- suppress：应用云端变更前记录 `(path, sha256, expires=now+2s)`；watcher 命中相同 `(path, sha256)` 时忽略，避免回声。
- 溢出兜底：fsnotify 返回 `ErrEventOverflow` 或发送队列达到高水位（≥80%）时，置 `meta.needs_full_reconcile=true`；当前队列排空后立刻发起全量 `HELLO/RECONCILE`，保证背压下零漏事件。

#### 7.2.4 Store（bbolt）

Bucket：

| bucket | key | value |
|---|---|---|
| `meta` | `local_revision` / `workspace_id` / `last_server_revision` / `needs_full_reconcile` | 字符串/布尔 |
| `events` | 自增 seq（8 字节 BE） | JSON 事件（含 `event_id`、op、path、hash、patch） |
| `files` | path | `{sha256, last_synced_sha256, size, mode, updated_at}` |
| `acks` | `event_id` | `{revision, applied_at}` |
| `conflicts` | `event_id` | 冲突记录 |

- Store 的公开方法固定为 `Append(event)`、`Pending() []Event`、`GetFile(path) FileState`、`MarkAck(eventID, revision, sha256)`、`Snapshot() StoreSnapshot`；reconciler 与测试只使用这些入口，不直接读 bbolt bucket。
- 每个文件变更与事件写入在同一个 bbolt 事务中，保证 WAL 语义。
- 收到 `SYNC_ACK` 后删除对应 `events` 的 pending 标记，并把 `files.last_synced_sha256` 更新为 ACK 的版本；`acks` 保留 7 天用于幂等。
- 启动时 `events` 非空即进入同步模式；断网期间持续追加。
- bbolt 文件权限 0600，必须位于被同步目录之外：默认 `~/.omniharness/<workspace_id>.db`，容器内固定 `/data/edge/.harness_sync.db`；禁止放在 `--local-dir` 内。

#### 7.2.5 Transport

- `gorilla/websocket`；连接 URL + Bearer token。
- 重连：指数退避 500ms → 30s，带 ±20% jitter；连接成功先发 `HELLO`。
- 消息：JSON 文本帧；单帧 > 8 MiB 拒绝；二进制块 base64 放在 JSON 内。
- 发送队列：有界 1024；满时阻塞 watcher 而不是丢弃事件。
- 心跳：30s ping / 60s pong 超时。
- 写超时 10s；读超时 70s。
- 所有发送消息带 `msg_id`，等待 `SYNC_ACK`；超时重发，服务端按 `event_id` 幂等。

#### 7.2.6 Reconciler

`Reconcile` 流程（公开入口固定为 `Reconcile(ctx, local, remote) (Plan, error)` 与 `Apply(ctx, plan) error`；单测只断言 `Plan` 与发出的消息，不调用内部步骤）：

1. 构建本地 manifest（遍历 local-dir，排除忽略项，读 `files` bucket 的 hash 缓存，mtime/size 变化才重算）。
2. 发送 `HELLO`。
3. 收到 `RECONCILE` 后，按 §7.1.4 计算三类：`to_upload`、`to_download`、`conflicts`；`base_sha256` 取 `files.last_synced_sha256`，当前哈希只在 watcher 写入时更新。
4. 先处理 `to_upload`：从 `events` 或重新生成 patch；逐条发送，等待 ACK。
5. 再处理 `to_download`：服务端推送 `UPSERT`，本地原子写入并 suppress。
6. 冲突：本地版本改名 `<path>.local.conflict`；远程版本写入 `path`；发送 `CONFLICT`；不删除任何一方。
7. 更新 `local_revision`，清理 ACK 的事件。
8. 对账失败：保留 WAL，指数退避重试；不进入“假装成功”状态。

### 7.3 Python 云端同步网关

`workspace/sync_server.py`：

```python
class FileBatchResult(BaseModel):
    applied: int
    revision: int
    failed: list[dict] = Field(default_factory=list)
    conflicts: list[dict] = Field(default_factory=list)


class WorkspaceEngineClient(Protocol):
    async def apply_file_batch(
        self, workspace_id: str, batch_id: str, ops: list[dict]
    ) -> FileBatchResult: ...
    async def read_file(self, workspace_id: str, rel_path: str) -> bytes: ...
    async def create_checkpoint(self, workspace_id: str, step_id: str) -> str: ...


class SyncGateway:
    def __init__(self, store: SyncStore, engine: WorkspaceEngineClient) -> None: ...
    async def handle_message(self, workspace_id: str, msg: dict) -> dict: ...
    async def notify_cloud_change(self, workspace_id: str, changed_paths: list[str]) -> None: ...
```

FastAPI 端点：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查 |
| WS | `/ws/sync/{workspace_id}` | 端侧长连接 |
| POST | `/internal/notify_cloud_change` | Runtime/工具通知云端变更，Bearer token |
| GET | `/internal/conflicts/{workspace_id}` | 查询冲突 |
| POST | `/internal/conflicts/{workspace_id}/{event_id}/resolve` | 人工/上层决策 |

- `ConnectionManager`：`workspace_id -> set[Connection]`；每连接有发送队列与背压。
- 应用消息：
  1. 校验 Schema 与鉴权；
  2. 校验 `workspace_id` 绑定；
  3. 路径 containment（复用 §5.6）；
  4. 校验 `base_sha256`；
  5. 生成 `batch_id`（幂等键），调用 `WorkspaceEngineClient.apply_file_batch`；由 workspace-engine 作为唯一写者执行「临时文件 → fsync → os.replace」，并返回权威 `revision`；
  6. 若配置了 `checkpoint_on_sync`，经 engine 的 `/checkpoints` 路由打点；
  7. 将 engine 返回的 revision 写入 `SyncStore` 并返回 `SYNC_ACK`。
- 网关**不直接写** `/data/workspaces`，也不自行维护权威 revision；`SyncStore.revision` 只是 engine revision 的镜像。
- 反向推送：`notify_cloud_change` 通过 `engine.read_file` 读取当前哈希，向端侧发送 `UPSERT/DELETE`；端侧 ACK 后记录 revision。超过单帧 8 MiB 的内容按共享 `event_id` + `total_size` + chunk 偏移拆成多帧，端侧累积校验 `full_sha256` 后只应用一次。
- `HELLO/RECONCILE`：网关校验端侧 manifest 与 `manifest_root`，用 `file_index` + `tombstones` 生成云端 manifest，按 §7.1.4 回 `RECONCILE`，再把 `to_download` 与冲突路径的云端内容推送回端侧；冲突推送带 `conflict` 元数据，端侧先保留 `.local.conflict` 再写云端版本。网关接受端侧 `CONFLICT`（落 SQLite）与 `SYNC_ACK`（镜像 revision）。
- `SyncStore`：SQLite WAL，表 `workspaces(workspace_id, revision)`、`applied_events(event_id, revision)`、`conflicts(event_id, path, ...)`、`file_index(path, sha256, size, mode)`、`tombstones(path, sha256)`。
- 单文件 100 MiB、单消息 8 MiB、单 workspace 10 GiB 配额；超限返回 `quota_exceeded`。
- 网关不直接信任端侧路径；所有落盘路径由 `resolve_workspace_path(workspace_id, rel_path)` 校验。

### 7.4 Phase 2 测试

| 测试文件 | 用例（公开行为） | Given → When | Then（可观察结果） | 层级/边界 |
|---|---|---|---|---|
| `tests/sync/test_protocol.py` | `test_rejects_invalid_envelope` | Given 缺少 `msg_id`/`workspace_id` 的消息 → Schema 校验 | 拒绝并返回字段错误 | 单测 |
| `tests/sync/test_protocol.py` | `test_accepts_ack_with_needs_full` | Given `SYNC_ACK` 带 `needs_full=true` → Schema 校验 | 通过，字段保留 | 单测 |
| `cmd/edge-daemon/watcher/watcher_test.go` | `test_debounces_rapid_writes` | Given 200ms 内同一路径写 5 次 → 等待窗口结束 | 仅产生 1 条待发送事件，内容为最终版本 | Go 单测（真实 fsnotify） |
| `cmd/edge-daemon/watcher/watcher_test.go` | `test_ignores_internal_and_build_files` | Given 命中 `.git/`、`.harness_git/`、`.harness_sync.db`、`node_modules/` 与 `.harnessignore` 反选 → 写入 | 仅允许的文件产生事件 | Go 单测 |
| `cmd/edge-daemon/watcher/watcher_test.go` | `test_overflow_requests_full_reconcile` | Given 注入 `ErrEventOverflow` → 下一个同步周期 | `needs_full_reconcile=true`，重连后发送 `HELLO` 全量清单 | Go 单测 |
| `cmd/edge-daemon/store/store_test.go` | `test_reopen_replays_pending_events` | Given 追加 3 条事件后关闭 bbolt → 重新打开 | 3 条事件按原顺序可读，WAL 不丢 | Go 单测（真实 bbolt） |
| `cmd/edge-daemon/store/store_test.go` | `test_ack_updates_last_synced_hash` | Given 收到 `SYNC_ACK` → 查询文件状态 | `last_synced_sha256` 等于 ACK 版本，pending 清除 | Go 单测 |
| `cmd/edge-daemon/store/store_test.go` | `test_duplicate_event_is_idempotent` | Given 同一 `event_id` 应用两次 → 查询 revision/事件 | 只应用一次，revision 不重复递增 | Go 单测 |
| `cmd/edge-daemon/reconciler/reconciler_test.go` | `test_local_only_change_uploads` | Given 本地哈希变化、云端未变 → `Reconcile` | 计划中出现该 path 的 `UPSERT` | Go 单测（Fake transport 边界） |
| `cmd/edge-daemon/reconciler/reconciler_test.go` | `test_remote_only_change_downloads` | Given 云端哈希变化、本地未变 → `Reconcile` | 本地写入云端内容并 suppress 回声 | Go 单测 |
| `cmd/edge-daemon/reconciler/reconciler_test.go` | `test_both_changed_creates_conflict` | Given 双端相对 `last_synced_sha256` 都变化 → `Reconcile` | 本地版本改名为 `<path>.local.conflict`；`path` 保留云端版本；发出 `CONFLICT` | Go 单测 |
| `tests/sync/test_gateway.py` | `test_gateway_delegates_write_to_engine` | Given FakeEngine 边界 → 收到一条 `UPSERT`，随后重发同一 `batch_id` | ACK revision 等于 engine 返回值；workspace 中文件内容只应用一次 | WebSocket 集成 |
| `tests/sync/test_gateway.py` | `test_gateway_rejects_path_escape` | Given `path="../../etc/passwd"` → 处理消息 | 返回结构化错误；workspace 中不存在越界文件 | WebSocket 集成 |
| `tests/sync/test_gateway.py` | `test_base_hash_mismatch_falls_back_to_full` | Given `base_sha256` 不匹配 → 处理 diff | 回退 `full`，ACK `needs_full=true` | WebSocket 集成 |
| `tests/sync/test_gateway.py` | `test_notify_cloud_change_pushes_upsert` | Given 云端文件变更 → `notify_cloud_change` | 端侧收到 `UPSERT`，内容哈希一致 | WebSocket 集成 |
| `tests/sync_e2e.py` | `test_disconnect_conflict_is_preserved` | Given 断网、双端改同一文件 → 恢复网络 | `a.py` 为云端版本；`a.py.local.conflict` 为本地版本；冲突可查；进程存活 | E2E（网关 + Go daemon + TCP 代理） |

**测试顺序（Red → Green Tracer Bullets）**

1. `test_rejects_invalid_envelope` → 落地 `sync_protocol.json` 与校验器；
2. `test_accepts_ack_with_needs_full` → 补 `needs_full`；
3. `test_debounces_rapid_writes` → 实现 watcher 防抖；
4. `test_ignores_internal_and_build_files` → 补忽略规则与 `.harnessignore`；
5. `test_overflow_requests_full_reconcile` → 补溢出标记；
6. `test_reopen_replays_pending_events` → 实现 bbolt WAL；
7. `test_ack_updates_last_synced_hash` / `test_duplicate_event_is_idempotent` → 实现 ACK 与幂等；
8. `test_local_only_change_uploads` → 实现 Reconciler 单端上传；
9. `test_both_changed_creates_conflict` → 实现三方对账与 `.local.conflict`；
10. `test_gateway_delegates_write_to_engine` → 实现单一写者网关与 ACK；
11. `test_disconnect_conflict_is_preserved` → 串起 E2E。

`tests/sync_e2e.py` 必须：

1. 启动 `uvicorn workspace.sync_server:app --port 8100`；
2. 启动 Go daemon 指向临时目录；
3. 写本地文件，轮询云端文件出现；
4. 通过 TCP 代理/停 daemon 模拟断网；
5. 本地改 `a.py`，云端改同一 `a.py`；
6. 恢复网络；
7. 断言：`a.py` 为云端版本，`a.py.local.conflict` 为本地版本，冲突记录可查，进程不崩。

### 7.5 Phase 2 验收命令

```bash
cd OmniHarness/cmd/edge-daemon && go test ./...
cd OmniHarness && python -m pytest tests/sync -q
cd OmniHarness && python tests/sync_e2e.py
```

**门禁**：Go/Python 测试全绿；E2E 冲突场景通过；协议 Schema 与实现字段一致；断网期间事件不丢。

### 7.6 Phase 2 对账时序图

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

---

## 8. Phase 3：核心 Runtime 状态机、双工打断与预算熔断

### 8.1 事件溯源状态机

#### 8.1.1 状态

```python
class RunState(str, Enum):
    INIT = "INIT"
    PLANNING = "PLANNING"
    EXECUTING_TOOL = "EXECUTING_TOOL"
    OBSERVING = "OBSERVING"
    INTERRUPTED = "INTERRUPTED"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
```

- 提示词中的 `EXECUTING` 在本 spec 中细分为 `EXECUTING_TOOL` + `OBSERVING`；`WAITING_HUMAN` 是 `WAITING_APPROVAL` 的语义别名，不单独持久化。
- 对外 API 的 `status` 在 `EXECUTING_TOOL` / `OBSERVING` 期间统一映射为 `EXECUTING`，内部事件保留细分，保证与提示词状态名兼容。
- `pause` 进入 `INTERRUPTED(reason="paused")`，PAUSE 事件载荷记录 `previous_state`；`resume` 精确恢复到该状态。
- `cancel` 从任意活动态（`INIT`/`PLANNING`/`EXECUTING_TOOL`/`OBSERVING`/`INTERRUPTED`/`WAITING_APPROVAL`）直接进入 `FAILED(error_code="cancelled")`；不新增 `CANCELLED` 状态，避免与提示词状态表冲突。
- 合法迁移：

```text
INIT → PLANNING
PLANNING → EXECUTING_TOOL | WAITING_APPROVAL | COMPLETED | FAILED
EXECUTING_TOOL → OBSERVING | INTERRUPTED | FAILED
OBSERVING → PLANNING | COMPLETED | FAILED
INTERRUPTED → PLANNING | EXECUTING_TOOL | OBSERVING | WAITING_APPROVAL | FAILED
WAITING_APPROVAL → PLANNING | EXECUTING_TOOL | FAILED
```

- 任意活动态（`INIT`/`PLANNING`/`EXECUTING_TOOL`/`OBSERVING`/`INTERRUPTED`/`WAITING_APPROVAL`）都可直接 `--cancel--> FAILED`；`INTERRUPTED → OBSERVING | WAITING_APPROVAL` 用于恢复暂停前的状态。

#### 8.1.2 事件与表

事件类型：

```text
RUN_CREATED, STATE_CHANGED, LLM_REQUEST, LLM_RESPONSE,
TOOL_REQUEST, TOOL_RESULT, CHECKPOINT_CREATED,
INTERRUPT_REQUESTED, INTERRUPT_APPLIED, INTERRUPT_REJECTED, REWIND,
INSTRUCTION_APPENDED, PAUSE, RESUME, CANCEL,
BUDGET_RESERVED, BUDGET_EXCEEDED, CONTEXT_COMPACTED, RUN_FINISHED
```

SQLite DDL（Postgres 适配保持同名表/列）：

```sql
CREATE TABLE runs (
  run_id TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  config_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE run_events (
  event_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  type TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(run_id, seq)
);

CREATE TABLE run_snapshots (
  run_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  state_json TEXT NOT NULL,
  workspace_commit TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY(run_id, seq)
);

CREATE TABLE idempotency_keys (
  key TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  step_id TEXT NOT NULL,
  status TEXT NOT NULL,
  result_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
```

- 每 N 个事件（默认 20）或每次状态迁移写一条 snapshot；事件本身永不更新/删除。
- 崩溃恢复：加载最近 snapshot，重放 `seq > snapshot.seq` 的事件；漏事件视为 `state_store_corrupt`，拒绝猜测。

#### 8.1.3 `StateStore` 协议

```python
class StateStore(Protocol):
    def append_event(self, run_id: str, event_type: str, payload: dict) -> int: ...
    def load_events(self, run_id: str, after_seq: int = 0) -> list[dict]: ...
    def save_snapshot(self, run_id: str, seq: int, state: dict, workspace_commit: str | None) -> None: ...
    def load_latest_snapshot(self, run_id: str) -> dict | None: ...
    def get_idempotent(self, key: str) -> dict | None: ...
    def put_idempotent(self, key: str, run_id: str, step_id: str, status: str, result: dict | None) -> None: ...
    def list_runs(self, status: str | None = None) -> list[dict]: ...
```

实现：

- `SQLiteStateStore`：默认，WAL 模式，`check_same_thread=False`，所有写操作在 `asyncio.to_thread` 中串行。
- SQLite 是单写者模型：单连接 + 进程内 `RLock` 串行所有写；同一 DB 不允许跨进程/跨连接并发写，需要多实例时使用 `PostgresStateStore`。
- `PostgresStateStore`：`asyncpg`，与 EdgePilot 共用实例；表名加 `harness_` 前缀避免冲突。

### 8.2 `HarnessRuntime`

```python
class HarnessRuntime:
    def __init__(
        self,
        store: StateStore,
        llm: LLMProtocol,
        tools: ToolRegistryProtocol,
        workspace: WorkspacePort,
        sandbox: SandboxPort,
        *,
        budget: BudgetConfig | None = None,
        compactor: ContextCompactor | None = None,
        tracer: TracePort | None = None,
    ) -> None: ...

    async def start(self, task: dict, config: RuntimeConfig | None = None) -> RunResult: ...
    async def pause(self, run_id: str) -> None: ...
    async def resume(self, run_id: str, human_input: str | None = None) -> RunResult: ...
    async def cancel(self, run_id: str, reason: str = "cancelled") -> None: ...
    async def interrupt(self, run_id: str, request: InterruptRequest) -> dict[str, Any]: ...
    async def status(self, run_id: str) -> RunState: ...
```

```python
class RunResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    trace_id: str
    status: RunState
    final_output: str | None = None
    error_code: str | None = None
    tool_calls: int = 0
    total_tokens: int = 0
    started_at: datetime
    finished_at: datetime | None = None


class RuntimeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_steps: int = 100
    approval_required: bool = False
    budget: dict | None = None
```

`RunResult.finished_at` 只在终态（`COMPLETED`/`FAILED`）写入；`INTERRUPTED`、`WAITING_APPROVAL` 等挂起结果保持 `None`。

执行循环：

```text
INIT → 恢复/创建 run
  → PLANNING：BudgetGuard.check_llm(); LLM.complete()
  → 若返回 tool_calls：
      对每个 tool call：
        BudgetGuard.check_tool()
        step_id = tool_call_id or f"{run_id}:{seq}"  # 适配层可注入 tool_call_id
        if tool.side_effect or tool.mutating:
            WorkspaceSnapshotter.create_checkpoint(step_id)   # 副作用工具前
        IdempotentToolWrapper.execute(...)
        → OBSERVING：记录 ToolResult，可能压缩上下文
  → 若无 tool_calls：COMPLETED
  → 任何异常：按错误码转 FAILED / WAITING_APPROVAL
```

### 8.3 幂等工具调用包装器

```python
class IdempotentToolWrapper:
    def __init__(self, registry: ToolRegistryProtocol, store: StateStore) -> None: ...
    async def execute(
        self,
        *,
        run_id: str,
        step_id: str,
        tool_name: str,
        args: dict,
        idempotent: bool,
        force: bool = False,
    ) -> ToolResult: ...
```

规则：

- `idempotent=True`：直接执行。
- `idempotent=False`：
  - key = `sha256(run_id + step_id + tool_name + canonical_json(args))`；
  - 已有 `status="succeeded"`：返回缓存结果，不重复副作用；
  - 已有 `status="running"`：等待最多 30s；超时返回 `tool_in_flight`；
  - 已有 `status="failed"`：默认不自动重试，返回失败；人工 `force=True` 时才允许新 attempt，并在事件中标记 `forced=true`；
  - 执行成功立即 `put_idempotent(succeeded)`，失败写 `failed`。
- 幂等键与工具调用 Trace span 关联；`ToolResult` 中带 `idempotent_reused=true/false`。

### 8.4 双工打断（Barge-in）

```python
class InterruptMode(str, Enum):
    APPEND_CONSTRAINT = "APPEND_CONSTRAINT"
    REWIND_AND_BRANCH = "REWIND_AND_BRANCH"


class InterruptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instruction: str = Field(min_length=1)
    source: Literal["text", "voice_barge_in"] = "text"
    mode: InterruptMode | None = None
    target_step_id: str | None = None
    transcript_confidence: float | None = Field(default=None, ge=0.0, le=1.0)


class DuplexInterruptController:
    def __init__(self, runtime: HarnessRuntime, queue_size: int = 64) -> None: ...
    async def interrupt(self, run_id: str, request: InterruptRequest) -> dict[str, Any]: ...
    async def _apply(self, run_id: str, request: InterruptRequest) -> dict[str, Any]: ...
```

`InterruptRequest` 与 `POST /api/v1/harness/runs/{run_id}/interrupt` 的请求体**严格一致**：字段名、类型、默认值、约束完全相同；多模态语音入口只负责把 ASR 转写填入 `instruction`、把置信度填入 `transcript_confidence`，不允许另造字段。

`interrupt`/`_apply` 返回结构化结果（`status=applied|rejected`、`reason`、`appended` 等），终态 run 也返回 `rejected(run_terminal)` 而不抛异常；`HarnessRuntime.interrupt` 原样返回该结果。

机制：

- 每个 run 一个高优先级 `asyncio.Queue(maxsize=64)`；控制消息优先于普通工具结果。
- `interrupt(run_id, request)` 立即入队；运行循环在每个 await 点检查。
- 收到后：
  1. 持久化 `INTERRUPT_REQUESTED`，载荷包含 `instruction/source/mode/target_step_id/transcript_confidence`；
  2. `task.cancel()` 取消当前 LLM/Tool `asyncio.Task`；
  3. `await asyncio.wait_for(task, timeout=5)`；超时则强制放弃；
  4. 调用 `SandboxPort.kill_process_group(sandbox_id)` 终止容器内命令；
  5. **清理半成品**：若当前正在执行工具，回滚到该工具的 pre-call checkpoint（`rollback_to_step(step_id)`），确保被杀的写入不残留；若当前在 LLM/规划阶段则跳过；
  6. 记录 `INTERRUPT_APPLIED` 与 `INTERRUPT` span。
- 意图路由：
  - 显式 `request.mode` 优先；
  - 否则轻量分类器：正则/关键词命中“重来/回滚/撤销/从第 N 步” → `REWIND_AND_BRANCH`；其余 → `APPEND_CONSTRAINT`；
  - 分类器结果与置信度写入事件，不确定时默认 `APPEND_CONSTRAINT`（保守，不丢已有工作）。
- `APPEND_CONSTRAINT`：
  - 已完成步骤保留；当前被中断工具的副作用已被步骤 5 清理；
  - `target_step_id` 仅用于 `REWIND_AND_BRANCH`；APPEND 时忽略并在事件中记 `ignored_target_step_id=true`；
  - 将新指令作为 user message 注入；
  - 从 `PLANNING` 继续。
- `REWIND_AND_BRANCH`：
  - 取目标 `step_id`：优先 `request.target_step_id`，缺省为当前步骤前一步；
  - 校验目标 checkpoint 存在；不存在返回事件 `INTERRUPT_REJECTED` + `checkpoint_not_found`，不猜；
  - `WorkspaceSnapshotter.create_branch(f"rewind/{run_id}/{n}", checkpoint.commit_hash)`；
  - `rollback_to(checkpoint.commit_hash)`（若与步骤 5 目标相同则幂等）；
  - 状态恢复到该 checkpoint 对应的 snapshot；
  - 从 `PLANNING` 重新规划；旧分支保留供对比。
- 打断期间的新工具结果丢弃并记 `stale=true`，不得写入状态。
- `source="voice_barge_in"` 且 `transcript_confidence` 非空且 `< 0.6` 时，仍执行打断以防危险操作继续，但在 `INTERRUPT_APPLIED` 中标记 `low_confidence=true`，并优先转 `WAITING_APPROVAL` 而不是自动重规划。

### 8.5 预算与死循环熔断

```python
class BudgetConfig(BaseModel):
    max_tokens: int = 60_000
    max_wall_time_sec: float = 300.0
    max_tool_calls: int = 50
    max_consecutive_same_tool: int = 3
    similarity_threshold: float = 0.90
    reserve_tokens_per_llm: int = 4_096


class BudgetGuard:
    def __init__(
        self,
        config: BudgetConfig,
        clock: Callable[[], float] = time.monotonic,
    ) -> None: ...
    def check_llm(self, run_id: str, estimated_tokens: int) -> None: ...
    def check_tool(self, run_id: str, tool_name: str, args: dict) -> None: ...
    def record_llm_usage(self, run_id: str, usage: dict) -> None: ...
    def snapshot(self, run_id: str) -> dict: ...
```

- LLM 前原子扣减 `reserve_tokens_per_llm`；响应后按实际 usage 校正，多退少补。
- 预算为 opt-in：构造参数与 `RuntimeConfig.budget` 都为空时没有 `BudgetGuard`；显式启用时使用上述默认值（60k tokens / 300s / 50 次工具 / 3 次相似循环）。
- 工具前 `+1`；超过 `max_tool_calls` 抛 `budget_exceeded`。
- 墙钟从 `started_at` 起算；每次循环检查；超限抛 `budget_exceeded`。
- Loop Guard：
  - 取最近连续工具名相同的调用；
  - 参数规范化 JSON 后计算 `SequenceMatcher.ratio`；
  - 连续 3 次同工具且 ratio ≥ 0.90 → `loop_detected`；
  - 熔断后转 `WAITING_APPROVAL(reason="loop_detected")`，保存现场，不继续调用。
- `budget_exceeded` / `loop_detected` 均**优雅挂起**，不直接删工作区；等待人工接管/降级。

### 8.6 上下文压缩

```python
class ContextCompactor:
    def __init__(
        self,
        *,
        context_window_tokens: int = 32_000,
        watermark: float = 0.75,
        keep_last_turns: int = 6,
        log_dir: Path,
        summarizer: LLMProtocol | None = None,
    ) -> None: ...

    async def compact(self, run_id: str, messages: list[Message]) -> CompactResult: ...
```

- 超过 `context_window_tokens * watermark` 触发。
- 保留：system prompt + 最近 `keep_last_turns` 轮 + 当前 tool call 相关消息。
- 中间冗长工具输出：优先 LLM 摘要；无 summarizer 时确定性截断（头 2 KiB + 尾 2 KiB + `...[truncated N bytes]`）。
- 原始输出写入 `<workspace>/.harness_logs/<run_id>/<step_id>-<span_id>.log`；摘要中保留文件路径与行号，供按需检索。
- `CompactResult` 记录 `tokens_before`、`tokens_after`、`dropped_span_ids`、`summary_span_ids`，写入 `CONTEXT_COMPACTED` 事件与 Trace。
- 摘要不得编造工具结果；只压缩已存在内容。

```python
class CompactResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tokens_before: int
    tokens_after: int
    dropped_span_ids: list[str] = Field(default_factory=list)
    summary_span_ids: list[str] = Field(default_factory=list)
```

### 8.7 LLM / Tool Protocol

```python
class LLMProtocol(Protocol):
    async def complete(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        *,
        run_id: str,
        step_id: str,
    ) -> LLMResponse: ...


class ToolRegistryProtocol(Protocol):
    async def list_tools(self, agent_tools: set[str] | None = None) -> list[ToolSpec]: ...
    async def execute(self, name: str, args: dict, ctx: ToolContext) -> ToolResult: ...


class WorkspacePort(Protocol):
    def current_head(self) -> str: ...
    def create_checkpoint(self, step_id: str, metadata: dict | None = None) -> Checkpoint: ...
    def rollback_to_step(self, step_id: str) -> None: ...
    def get_diff(self, from_hash: str, to_hash: str) -> str: ...


class SandboxPort(Protocol):
    async def exec_command(self, sandbox_id: str, cmd: str | list[str], timeout_sec: float, **kwargs) -> ExecResult: ...
    async def kill_process_group(self, sandbox_id: str, pgid: int | None = None) -> None: ...


class TracePort(Protocol):
    def span(
        self, trace_id: str, type: str, name: str, **kwargs
    ) -> AsyncContextManager[SpanHandle]: ...
    async def record_event(self, trace_id: str, event_type: str, payload: dict) -> None: ...
```

```python
class Message(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str | list[dict]
    tool_call_id: str | None = None


class ToolSpec(BaseModel):
    name: str
    description: str = ""
    input_schema: dict = Field(default_factory=dict)
    idempotent: bool = False
    side_effect: bool = False
    mutating: bool = False


class ToolContext(BaseModel):
    run_id: str
    step_id: str
    workspace_id: str
    branch_id: str | None = None
    trace_id: str | None = None


class LLMResponse(BaseModel):
    content: str | None = None
    tool_calls: list[dict] = Field(default_factory=list)
    usage: dict = Field(default_factory=dict)
    raw: dict | None = None
    model: str = ""


class ToolResult(BaseModel):
    ok: bool
    data: Any = None
    error_code: str | None = None
    error: dict | None = None
    attempts: int = 1
```

- `LLMResponse`：`content`、`tool_calls[]`、`usage{input_tokens,output_tokens,total_tokens}`、`raw`、`model`。
- `ToolResult`：`ok`、`data`、`error_code`、`error`、`attempts`。
- MCP 工具通过 `ToolRegistryProtocol` 适配，不改变 Runtime。
- 所有模型调用与工具调用都必须经过 `BudgetGuard` 和 Trace。

### 8.8 Phase 3 测试

| 测试文件 | 用例（公开行为） | Given → When | Then（可观察结果） | 层级/边界 |
|---|---|---|---|---|
| `tests/runtime/test_state_machine.py` | `test_completes_five_step_task` | Given ScriptedLLM 返回 5 步工具调用 → `start` 到结束 | `status == COMPLETED`；事件序列含 5 次 `TOOL_RESULT` 与 `RUN_FINISHED` | 异步单测（LLM/Tool 边界替身） |
| `tests/runtime/test_crash_resume.py` | `test_resume_does_not_repeat_side_effect` | Given 完成 step-2 后销毁 Runtime → 用同一 StateStore 重建并 `resume` | FakeTool 副作用计数仍为 1；最终 `COMPLETED` | 异步单测 |
| `tests/runtime/test_pause_resume_cancel.py` | `test_resume_restores_previous_state` | Given 在 `OBSERVING` 暂停 → `resume` | 状态回到暂停前状态并继续到 `COMPLETED` | 异步单测 |
| `tests/runtime/test_pause_resume_cancel.py` | `test_cancel_marks_failed_and_releases_sandbox` | Given 运行中 → `cancel` | `status == FAILED`、`error_code == "cancelled"`；Sandbox 边界替身 `alive=False`（或后续 `SandboxManager.get` 抛 `sandbox_not_found`） | 异步单测（Sandbox 边界替身） |
| `tests/runtime/test_idempotency.py` | `test_non_idempotent_tool_runs_once` | Given 同一 `run_id+step_id+args` 调用两次非幂等工具 → 包装器执行 | FakeTool 只执行 1 次；第二次 `idempotent_reused=True` | 异步单测（Tool 边界替身） |
| `tests/runtime/test_barge_in.py` | `test_barge_in_rewind` | Given 第 3 步工具阻塞 → 注入 `REWIND_AND_BRANCH(target_step_id="step-2")` | 当前工具被取消；workspace HEAD 等于 step-2 checkpoint；存在 `rewind/...` 分支；最终 `COMPLETED` | 异步单测 + 真实 Docker（进程检查） |
| `tests/runtime/test_barge_in.py` | `test_barge_in_append_keeps_completed_steps` | Given 已完成 step-1 → 注入 `APPEND_CONSTRAINT` | step-1 结果保留；新 instruction 出现在下一次 LLM messages；最终 `COMPLETED` | 异步单测（ScriptedLLM 记录入参） |
| `tests/runtime/test_interrupt_contract.py` | `test_rejects_unknown_interrupt_field` | Given 请求体含额外字段 → 构造 `InterruptRequest` / 调 API | Pydantic 抛 `ValidationError`；API 返回 `422` | 单测 + HTTP 契约 |
| `tests/runtime/test_interrupt_contract.py` | `test_api_matches_interrupt_request_schema` | Given `POST /api/v1/harness/runs/{id}/interrupt` 的 OpenAPI schema → 对比 `InterruptRequest` | 字段名/类型/默认值/约束完全一致 | 契约单测 |
| `tests/runtime/test_governance.py` | `test_loop_detected_after_three_similar_calls` | Given 连续 3 次同工具、参数相似度 ≥0.90 → 第 4 次前检查 | `loop_detected`；`status == WAITING_APPROVAL`；第 4 次未执行 | 异步单测 |
| `tests/runtime/test_governance.py` | `test_token_budget_suspends_gracefully` | Given `max_tokens` 耗尽 → 下一次 LLM 前 | `budget_exceeded`；`status == WAITING_APPROVAL`；workspace 未删除 | 异步单测 |
| `tests/runtime/test_governance.py` | `test_wall_clock_budget_uses_injected_clock` | Given `FakeClock` 超过 `max_wall_time_sec` → 循环检查 | `budget_exceeded`，退出码可诊断；不依赖真实等待 | 异步单测（FakeClock） |
| `tests/runtime/test_governance.py` | `test_tool_call_budget_blocks_51st_call` | Given 已调用 50 次工具 → 第 51 次 | `budget_exceeded`，工具未执行 | 异步单测 |
| `tests/runtime/test_compaction.py` | `test_compaction_keeps_system_and_recent_turns` | Given 上下文超过水位线 → `compact` | `tokens_after < tokens_before`；system + 最近 K 轮保留；原始日志文件存在 | 异步单测（FakeClock/固定消息） |

**测试顺序（Red → Green Tracer Bullets）**

1. `test_completes_five_step_task` → 落地状态机与事件表；
2. `test_resume_does_not_repeat_side_effect` → 落地 snapshot + event 重放；
3. `test_resume_restores_previous_state` → 落地 pause/resume 的 `previous_state`；
4. `test_cancel_marks_failed_and_releases_sandbox` → 落地 cancel 直达 `FAILED` 与沙箱清理；
5. `test_non_idempotent_tool_runs_once` → 落地幂等包装器；
6. `test_loop_detected_after_three_similar_calls` → 落地 Loop Guard；
7. `test_token_budget_suspends_gracefully` / `test_wall_clock_budget_uses_injected_clock` / `test_tool_call_budget_blocks_51st_call` → 落地三路预算；
8. `test_compaction_keeps_system_and_recent_turns` → 落地上下文压缩；
9. `test_barge_in_rewind` / `test_barge_in_append_keeps_completed_steps` → 最后实现打断与重规划；
10. `test_rejects_unknown_interrupt_field` / `test_api_matches_interrupt_request_schema` → 接 HTTP 契约。

### 8.9 Phase 3 验收命令

```bash
cd OmniHarness
python -m pytest tests/runtime -q
```

**门禁**：上述测试全绿；状态迁移全部持久化；任意时刻 kill -9 后可从最近 snapshot 恢复；打断不留下运行中的子进程。

### 8.10 Phase 3 状态图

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

---

## 9. Phase 4：全链路轨迹录制与离线确定性回放

### 9.1 Trace 数据模型

目录布局：

```text
<trace_root>/<trace_id>/
├── manifest.json          # trace 元信息、run_id、workspace_id、初始/最终 commit
├── spans.jsonl            # 每行一个 Span
└── artifacts/
    └── <span_id>-<field>-<index>.log   # field: input|output|attributes；index 按字段从 0 递增
```

Span 字段：

```python
class SpanRecord(BaseModel):
    trace_id: str
    span_id: str
    parent_span_id: str | None
    type: Literal[
        "LLM_CALL", "TOOL_EXEC", "STATE_TRANSITION",
        "SYNC_EVENT", "INTERRUPT", "MERGE_VERIFY",
    ]
    name: str
    start_time: datetime
    end_time: datetime
    duration_ms: int
    status: Literal["ok", "error", "cancelled"]
    input: dict | None
    output: dict | None
    token_usage: dict | None
    context_tokens_before: int | None
    context_tokens_after: int | None
    workspace_commit_before: str | None
    workspace_commit_after: str | None
    attributes: dict = {}
```

`manifest.json`：

```json
{
  "trace_id": "...",
  "run_id": "...",
  "workspace_id": "...",
  "initial_commit": "...",
  "final_commit": "...",
  "start_time": "...",
  "end_time": "...",
  "status": "COMPLETED",
  "omni_version": "0.1.0",
  "redaction": "default"
}
```

### 9.2 `TraceRecorder`

```python
class TraceRecorder:
    def __init__(self, root: Path, *, batch_size: int = 100, flush_interval_ms: int = 1000) -> None: ...
    async def start_trace(self, run_id: str, workspace_id: str, initial_commit: str) -> str: ...
    @asynccontextmanager
    async def span(self, trace_id: str, type: str, name: str, *, parent_span_id: str | None = None, input: dict | None = None) -> AsyncIterator[SpanHandle]: ...
    async def record_event(self, trace_id: str, event_type: str, payload: dict) -> None: ...
    async def flush(self) -> None: ...
    async def close(self, trace_id: str, status: str, final_commit: str | None) -> None: ...
```

- 异步批量写：队列满时丢弃 `attributes` 中的大字段并记录 `trace_backpressure=true`，绝不阻塞 Runtime。
- 每个 Span 结束写一行 JSONL；`artifacts/` 写大输出。
- 脱敏：递归处理 dict/list，键名命中 `api_key|authorization|token|secret|password|cookie` 时替换 `[REDACTED]`；值命中 `sk-...`、Bearer token 也替换。
- 录制器自身异常只记 `trace_recorder_error`，不影响主流程。
- `workspace_commit_before/after` 由 Runtime 在工具前后调用 `workspace.current_head()` 注入。
- `LLM_CALL` span 的 `output.raw` 保存模型原始响应；`input.messages` 保存压缩前消息摘要，`context_tokens_before/after` 记录压缩前后 Token；原始长文本落 `artifacts/`，不在 JSONL 内重复。

### 9.3 `TrajectoryReplayer`

```python
class ReplayMode(str, Enum):
    DETERMINISTIC_MOCK = "DETERMINISTIC_MOCK"
    SANDBOX_LIVE = "SANDBOX_LIVE"


class TrajectoryReplayer:
    def __init__(
        self,
        *,
        trace_root: Path,
        runtime_factory: Callable[..., HarnessRuntime],
        tool_registry: ToolRegistryProtocol,
        sandbox_manager: SandboxManager,
        snapshotter_factory: Callable[[str], WorkspaceSnapshotter],
        llm_factory: Callable[..., LLMProtocol],
        worktree_root: Path | None = None,
        live_tool_registry_factory: Callable[[Path], ToolRegistryProtocol] | None = None,
    ) -> None: ...

    async def replay(
        self,
        trace_id: str,
        mode: ReplayMode,
        *,
        llm_mode: Literal["live", "recorded"] = "live",
        llm_label: str | None = None,
    ) -> ReplayResult: ...
```

- `llm_factory` 可接受一个 label 参数（位置参数或关键字 `label=`）；`replay` 传入
  `llm_label` 区分 baseline/candidate，未提供时沿用 factory 自身默认值。
- `worktree_root` 可选：提供时 Live 回放 worktree 固定落在
  `<worktree_root>/<trace_id>`，否则使用唯一临时目录；该路径不得位于源工作区内。
- `live_tool_registry_factory` 可选：提供时以实际 worktree 路径构造真实工具注册表。

**DETERMINISTIC_MOCK**

- 加载 `spans.jsonl`，按当前 Trace 内工具调用顺序建立 `(tool_call_seq, tool_name, args_hash) -> output` 索引；`tool_call_seq` 是该 trace 内第 N 次 `TOOL_EXEC`，不含 `run_id`，对齐 §5.8“复用顺序、不复用 ID”。
- 用代理 ToolRegistry 拦截工具调用：命中则返回历史输出；未命中抛 `replay_tool_output_missing`，**不得伪造**。
- LLM 可 live（验证新模型/新 Prompt）或 recorded（完全确定性）。
- 初始 workspace 恢复到 `manifest.initial_commit`。
- 比较：状态序列、工具调用序列、最终输出、Token 成本；不比较时间戳。

**SANDBOX_LIVE**

- 从 `manifest.initial_commit` 创建 detached Git worktree（默认在唯一临时目录，可用
  `worktree_root` 指定）；不 checkout 或回滚源工作区，也不创建新的 Docker 沙箱。
- 真实执行所有工具；LLM 可 live 或 recorded。
- 验证端到端结果：最终 workspace tree hash、任务状态、产物文件、工具错误率。
- 必须清理临时 worktree；源工作区保持不变。

**ReplayResult**

```python
class ReplayResult(BaseModel):
    trace_id: str
    mode: ReplayMode
    status: Literal["ok", "mismatch", "error"]
    final_state: str
    final_workspace_commit: str | None
    tool_calls: int
    tool_errors: int
    total_tokens: int
    total_cost: float | None
    duration_ms: int
    recovery_ms: int
    mismatches: list[dict]
```

### 9.4 `RegressionRunner`

```python
class RegressionRunner:
    def __init__(self, replayer: TrajectoryReplayer) -> None: ...
    async def run(
        self,
        dataset: list[str],
        *,
        baseline: str,
        candidate: str,
        mode: ReplayMode = ReplayMode.DETERMINISTIC_MOCK,
        output_md: Path,
    ) -> RegressionReport: ...
```

```python
class RegressionReport(BaseModel):
    baseline: str
    candidate: str
    total_cases: int
    metrics: dict[str, float | None]
    cases: list[dict]
    markdown: str
```

- `baseline` / `candidate` 为模型名、Prompt 版本或配置标签；由 `llm_factory` 解析。
- 指标：
  - 任务完成率 = `COMPLETED / total`；
  - 工具报错率 = `tool_errors / tool_calls`；
  - 平均延迟 = `sum(duration_ms) / total`；
  - 平均恢复耗时 = `sum(recovery_ms) / total`，`recovery_ms` 为回放准备耗时：Mock 模式为 snapshot restore，Live 模式为 detached Git worktree 的创建（含清理陈旧 worktree）；不含任务执行本身，也不以此测量首次进入 `PLANNING` 的时间；
  - 总 Token 成本 = `sum(total_tokens)` 与 `sum(total_cost)`。
- 输出 Markdown 表格：每个 trace 一行，加汇总行；差异列标记 `+/-`。
- 成本缺失时写 `null`，不估算。
- 报告写入 `output_md`，同时返回结构化 `RegressionReport`。

### 9.5 Phase 4 测试

| 测试文件 | 用例（公开行为） | Given → When | Then（可观察结果） | 层级/边界 |
|---|---|---|---|---|
| `tests/eval/test_recorder.py` | `test_records_span_tree_with_commits` | Given 固定 fixture 运行 → `TraceRecorder.span` 记录 LLM/Tool/State | `spans.jsonl` 父子关系正确；每个 Tool Span 有 `workspace_commit_before/after` | 单测（真实 trace 目录） |
| `tests/eval/test_recorder.py` | `test_redacts_secrets_in_span_input` | Given input 含 `api_key`/`Bearer ...` → 记录 Span | JSONL 中为 `[REDACTED]`；artifacts 不含明文 | 单测 |
| `tests/eval/test_recorder.py` | `test_recorder_failure_does_not_block_runtime` | Given 注入失败的 trace sink → 运行 1 步任务 | 任务仍 `COMPLETED`；仅记录 `trace_recorder_error` | 异步单测（sink 边界替身） |
| `tests/eval/test_replayer_mock.py` | `test_mock_replay_reuses_recorded_tool_outputs` | Given 固定 Trace → `replay(DETERMINISTIC_MOCK)` 两次 | 两次工具序列/输出一致；`ReplayResult.status == "ok"`；无真实副作用 | 单测（fixture Trace） |
| `tests/eval/test_replayer_mock.py` | `test_missing_recorded_output_fails_loudly` | Given Trace 中不存在对应 `(tool_call_seq, tool_name, args_hash)` → 回放 | 抛 `replay_tool_output_missing`，不伪造输出 | 单测 |
| `tests/eval/test_replayer_live.py` | `test_live_replay_restores_initial_commit` | Given Trace 的 `initial_commit` → `replay(SANDBOX_LIVE)` | workspace 从该 commit 检出；最终 tree hash 等于录制值；临时 worktree 清理 | 集成（真实临时 Git 仓库/worktree，非 Docker 标记） |
| `tests/eval/test_regression.py` | `test_regression_report_metrics_and_markdown` | Given baseline/candidate 两组 fixture Trace → `RegressionRunner.run` | 完成率/工具报错率/平均延迟/Token 成本与固定期望一致；Markdown 每 trace 一行 | 单测 |

**测试顺序（Red → Green Tracer Bullets）**

1. `test_records_span_tree_with_commits` → 落地 Span 模型与 JSONL 落盘；
2. `test_redacts_secrets_in_span_input` → 落地脱敏；
3. `test_recorder_failure_does_not_block_runtime` → 落地旁路故障隔离；
4. `test_mock_replay_reuses_recorded_tool_outputs` → 落地 Mock 索引与代理 ToolRegistry；
5. `test_missing_recorded_output_fails_loudly` → 落地未命中失败；
6. `test_live_replay_restores_initial_commit` → 落地 Live 回放与清理；
7. `test_regression_report_metrics_and_markdown` → 最后生成对比报告。

### 9.6 Phase 4 验收命令

```bash
cd OmniHarness
python -m pytest tests/eval -q
```

**门禁**：同一 Trace 在 Mock 模式可重复得到相同工具序列；Live 模式可恢复到初始 commit 并产出对比报告；敏感字段已脱敏。

### 9.7 Phase 4 回放流程

```mermaid
flowchart LR
    T[Trace JSONL] --> R[TrajectoryReplayer]
    R --> M{Mode}
    M -->|DETERMINISTIC_MOCK| P[Proxy ToolRegistry\n返回历史输出]
    M -->|SANDBOX_LIVE| S[恢复 initial_commit\n创建 detached Git worktree]
    P --> E[Runtime 重跑]
    S --> E
    E --> C[对比状态/工具/Token/产物]
    C --> G[RegressionRunner]
    G --> MD[Markdown 报告]
```

---

## 10. Phase 5：接入 EdgePilot 与混沌测试验收

### 10.1 集成策略

- 新增 `HARNESS_ENABLED`（默认 `false`）。关闭时，EdgePilot 现有链路完全不变。
- 开启时，**Harness 工作流节点替代该节点原先的“简单命令下发 + 局部状态管理”路径**：
  - 新增工作流节点 `harness_task`，由 `HarnessRuntime` 执行长任务；
  - 新增工具 `harness.exec`、`harness.write_file`、`harness.read_file`、`harness.checkpoint`、`harness.rollback`；
  - Agent 可绑定上述工具；`side_effect=true` 的工具在调用前自动 checkpoint；
  - 现有 MQTT 设备命令链路保留，面向非 Harness 设备；Harness 任务的命令下发走 `SandboxManager.exec_command`。
- 适配层负责：
  - 租户/权限/审计映射；
  - EdgePilot `trace_id` / `span_id` 与 OmniHarness Trace 的字段映射；
  - 错误信封 `{code, message, data, trace_id}` 转换；
  - 工作流节点状态与 `run.status` 映射。
- 接入后的执行链路固定为 `harness_task → HarnessRuntime → SandboxManager`，端侧目录同步走 Go `edge-daemon`；工作流不再直接拼接 shell 命令或维护局部文件状态。
- `approval` 节点：进入审批前对 workspace 打 checkpoint；人工拒绝时先 `rollback_to` 该 checkpoint，再写审批结果，保证“拒绝即未发生”。

### 10.2 后端接口与模型

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/harness/runs` | 创建 Harness 运行（task、workspace_id、tools） |
| GET | `/api/v1/harness/runs/{run_id}` | 状态、当前 step、预算 |
| POST | `/api/v1/harness/runs/{run_id}/pause` | 暂停 |
| POST | `/api/v1/harness/runs/{run_id}/resume` | 恢复，可带 human_input |
| POST | `/api/v1/harness/runs/{run_id}/cancel` | 取消 |
| POST | `/api/v1/harness/runs/{run_id}/interrupt` | 双工打断，请求体严格使用 `InterruptRequest`（`instruction/source/mode/target_step_id/transcript_confidence`） |
| GET | `/api/v1/harness/runs/{run_id}/trace` | Trace 树 |
| GET | `/api/v1/harness/runs/{run_id}/workspace/diff` | checkpoint 间 diff |
| POST | `/api/v1/harness/runs/{run_id}/replay` | 触发回放 |
| GET | `/api/v1/harness/workspaces/{workspace_id}/checkpoints` | checkpoint 列表 |
| POST | `/api/v1/harness/workspaces/{workspace_id}/rollback` | 一键回滚 |
| GET | `/health` | 控制面健康检查（Compose `healthcheck` 与 `toxiproxy-init` 使用） |

模型 `harness_runs`：

```text
id, tenant_id, workflow_run_id, harness_run_id, workspace_id,
trace_id, status, current_step_id, budget_json, created_by,
created_at, updated_at
```

- 所有查询按 `tenant_id` 过滤；跨租户 404。
- 审计动作：`harness.run.create`、`harness.pause`、`harness.resume`、`harness.cancel`、`harness.interrupt`、`harness.rollback`、`harness.replay`；只记 ID/路径/统计，不记内容。

**请求/响应模型（Pydantic v2，`extra="forbid"`）**

```python
class CreateRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: dict
    workspace_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    tools: list[str] = Field(default_factory=list)
    config: dict | None = None
    workflow_run_id: str | None = None


class RunStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    workspace_id: str
    trace_id: str
    status: RunState
    current_step_id: str | None = None
    budget: dict = Field(default_factory=dict)
    workspace_commit: str | None = None
    updated_at: datetime


class ResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    human_input: str | None = None


class RollbackWorkspaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_id: str = Field(min_length=1, max_length=128)
```

- `RunResult`、`RunState` 复用 `runtime.models`（见 §8.1、§8.2），此处不重复定义。
- `RunStatusResponse.workspace_id` 是 EdgePilot 租户内的 workspace id；后端调用控制面前统一经 `control_workspace_id(tenant_id, workspace_id)` 哈希成控制面全局键，响应只回显调用方传入的租户内 id，不暴露控制面键。
- `POST /interrupt` 的请求体严格为 `InterruptRequest`（§8.4）。
- `GET /health` 是 `harness-control` 唯一匿名端点，只返回 `{"status":"ok"}`；其余 `/api/v1/harness/*` 走 EdgePilot 鉴权与租户过滤。

#### 10.2.1 工具执行门禁

对 `side_effect=true` 或 `permission_scope in {write, approval_required}` 的工具，`backend/app/harness/tools.py` 固定执行顺序：

```text
enabled → agent 绑定 → permission_scope → input_schema
  → workspace 租约
  → create_checkpoint(step_id=tool_call_id)
  → 执行工具（SandboxManager.exec_command）
  → output_schema
  → 成功：保留 checkpoint；失败/拒绝：按策略 rollback_to_step(tool_call_id)
  → trace tool_calls + audit
```

- checkpoint 失败 → `checkpoint_failed`，**禁止执行工具**（fail closed）。
- `workspace_id` / `branch_id` 由适配层从 `ToolContext` 与 run 绑定注入，Agent 入参不得自选；越权返回 `permission_denied`。
- 工具重试复用同一个 pre-call checkpoint，不重复打点。
- 人工拒绝审批时，回滚到审批节点自己的 checkpoint，而不是最近一次工具 checkpoint。
- 回滚本身写审计与 Trace `STATE_TRANSITION`，不触发新的 Agent 规划。

### 10.3 前端 Inspector

- 新增 `web/src/views/HarnessInspector.vue`，路由 `/harness/runs/:id`。
- 复用现有 Trace Detail 的时间线/树形布局，新增：
  - Span 类型筛选（LLM/TOOL/STATE/SYNC/INTERRUPT/MERGE）；
  - 每个工具 Span 的 `workspace_commit_before/after`；
  - Workspace Diff 面板：选择两个 checkpoint，渲染 unified diff；
  - checkpoint 列表与“一键回滚”按钮（二次确认）；
  - 回放按钮：选择 Mock/Live，显示对比报告。
- 前端不直接访问 `workspace-engine`；只走 backend `/api/v1/harness/*`。
- 保留现有 Vue3 + Element Plus 风格；不重写其他页面。

### 10.4 `docker-compose.showcase.yml`

```yaml
name: omniharness-showcase

services:
  workspace-engine:
    build:
      context: ../..
      dockerfile: workspace/Dockerfile.engine
    environment:
      HARNESS_WORKSPACES_ROOT: /data/workspaces
      HARNESS_META_ROOT: /data/harness_meta
      HARNESS_WORKSPACE_ROOT: /data/workspaces
      HARNESS_ENGINE_TOKEN: ${HARNESS_ENGINE_TOKEN:-dev-token}
      DOCKER_HOST: tcp://docker-proxy:2375
    volumes:
      - workspace_data:/data/workspaces
      - harness_meta:/data/harness_meta
    ports: ["8101:8101"]
    depends_on: [docker-proxy]

  docker-proxy:
    image: tecnativa/docker-socket-proxy:0.2
    environment:
      CONTAINERS: "1"
      EXEC: "1"
      IMAGES: "1"
      INFO: "1"
      NETWORKS: "1"
      VERSION: "1"
      VOLUMES: "1"
      POST: "1"
      DELETE: "1"
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    ports: ["2375:2375"]

  harness-control:
    build:
      context: ../..
      dockerfile: tests/chaos/Dockerfile.control
    environment:
      HARNESS_ENGINE_URL: http://workspace-engine:8101
      HARNESS_ENGINE_TOKEN: ${HARNESS_ENGINE_TOKEN:-dev-token}
      HARNESS_LLM_URL: http://mock-llm:8102
      HARNESS_STATE_DB: /data/state/harness.db
      HARNESS_TRACE_ROOT: /data/artifacts/traces
    volumes:
      - state_data:/data/state
      - workspace_data:/data/workspaces:ro
      - ./artifacts:/data/artifacts
    ports: ["8100:8100"]
    depends_on: [workspace-engine, mock-llm]
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request;urllib.request.urlopen('http://localhost:8100/health')"]
      interval: 2s
      timeout: 2s
      retries: 30

  edge-daemon:
    build:
      context: ../..
      dockerfile: cmd/edge-daemon/Dockerfile
    command:
      - --workspace-id=demo-ws
      - --local-dir=/data/local
      - --cloud-ws-url=ws://toxiproxy:8666/ws/sync/demo-ws
      - --db=/data/edge/.harness_sync.db
      - --debounce-ms=200
    volumes:
      - local_data:/data/local
      - edge_db:/data/edge
    depends_on:
      toxiproxy-init:
        condition: service_completed_successfully

  toxiproxy:
    image: ghcr.io/shopify/toxiproxy:2.9.0
    ports: ["8474:8474", "8666:8666"]

  toxiproxy-init:
    image: curlimages/curl:8.10.1
    depends_on:
      toxiproxy:
        condition: service_started
      harness-control:
        condition: service_healthy
    volumes:
      - ./toxiproxy-init.sh:/init.sh:ro
    entrypoint: ["/bin/sh", "/init.sh"]
    restart: "no"

  mock-llm:
    build:
      context: ../..
      dockerfile: tests/chaos/Dockerfile.mockllm
    ports: ["8102:8102"]

  egress-proxy:
    profiles: ["egress"]
    image: vimagick/tinyproxy:1.11.2
    volumes:
      - ./tinyproxy.conf:/etc/tinyproxy/tinyproxy.conf:ro
    ports: ["8888:8888"]

  web:
    profiles: ["web"]
    build:
      context: ../../..
      dockerfile: web/Dockerfile
    ports: ["5173:5173"]
    environment:
      VITE_API_BASE: http://127.0.0.1:8100

volumes:
  # 固定物理卷名，workspace-engine 通过 Docker SDK 创建沙箱时直接引用 workspace_data。
  workspace_data:
    name: workspace_data
  # 引擎私有 Git 元数据；不挂载进任何沙箱。
  harness_meta:
  state_data:
  local_data:
  edge_db:
```

`tests/chaos/toxiproxy-init.sh`：

```sh
#!/bin/sh
set -eu

TOXIPROXY_URL="${TOXIPROXY_URL:-http://toxiproxy:8474}"
CONTROL_URL="${CONTROL_URL:-http://harness-control:8100}"

wait_url() {
  url="$1"
  i=0
  until curl -fsS "$url" >/dev/null 2>&1; do
    i=$((i + 1))
    if [ "$i" -ge 150 ]; then
      echo "timeout waiting for $url" >&2
      exit 1
    fi
    sleep 0.2
  done
}

wait_url "$TOXIPROXY_URL/version"
wait_url "$CONTROL_URL/health"

code=$(curl -sS -o /tmp/proxy.json -w '%{http_code}' \
  -X POST "$TOXIPROXY_URL/proxies" \
  -H 'Content-Type: application/json' \
  -d '{"name":"sync","listen":"0.0.0.0:8666","upstream":"harness-control:8100","enabled":true}')

case "$code" in
  200|201|409) ;;
  *)
    echo "toxiproxy proxy create failed: HTTP $code" >&2
    cat /tmp/proxy.json >&2
    exit 1
    ;;
esac

# 409 表示代理已存在；显式确保 enabled=true。
curl -fsS -X POST "$TOXIPROXY_URL/proxies/sync" \
  -H 'Content-Type: application/json' \
  -d '{"enabled":true}' >/dev/null
```

- `toxiproxy-init` 是一次性服务：等待 Toxiproxy API 与 `harness-control /health` 就绪，创建/复用 `sync` 代理（`0.0.0.0:8666` → `harness-control:8100`），成功后退出。
- `edge-daemon` 通过 `condition: service_completed_successfully` 依赖它，确保启动时 8666 已在监听，避免冷启动连接失败。
- 代理创建是幂等的：已存在时 Toxiproxy 返回 `409`，脚本继续 ensure `enabled=true`。
- `docker-proxy` 只开放所需端点；`workspace-engine` 不直接挂宿主 socket。
- `workspace-engine` 与所有沙箱容器以读写方式共享 `workspace_data`；`harness-control` 以只读方式挂载同一卷，仅供 e2e 断言读取，**唯一写者是 workspace-engine**；沙箱 `workdir` 为 `/data/workspaces/<workspace_id>` 或其 worktree 根，保证 Git worktree 绝对路径一致。
- `harness-control` 在同一个 FastAPI 进程内挂载 Runtime API 与 `workspace.sync_server` 的 `/ws/sync/{workspace_id}` 路由；toxiproxy 的 8666 转发到该 8100 端口。
- `toxiproxy` 用于场景二的断网注入：`POST /proxies/sync/toxics` 添加 `timeout`/`reset_peer`，恢复时删除 toxic。
- `mock-llm` 按脚本返回固定 `tool_calls` 与 usage，供 3 分钟演示确定性运行。
- `egress-proxy` 仅在 `--profile egress` 时启动，`tests/chaos/tinyproxy.conf` 只允许预置域名白名单；默认演示不启用。它当前只是为未来 `allowlist_proxy` 预留的规划入口，不能用于验证已交付的 allowlist 隔离（P1-R2 已降为 `PARTIAL`，MVP 只支持 `network=none`）。

### 10.5 四个混沌场景

`tests/chaos/e2e_showcase.py` 用 `rich` 输出面板，全自动、无人工命令、顺序执行、总预算 180s。

| 场景 | 步骤 | 断言 |
|---|---|---|
| 1. 端云实时同步 | 经 §10.5 通道写 `local_data/app/main.py`；等待 daemon 防抖 + 上传；经只读通道轮询云端文件 | 500ms 内云端出现且内容一致；span `SYNC_EVENT` 存在 |
| 2. 断网对账 | toxiproxy 断开；经通道本地改 `app/main.py` 为 `LOCAL`；经 engine `files/batch` 改云端同一文件为 `CLOUD`；恢复网络 | 原文件为 `CLOUD`；`app/main.py.local.conflict` 为 `LOCAL`；冲突记录存在；daemon 未崩 |
| 3. Swarm 合并门禁 | 两个 agent worktree 修改同一模块；A 的校验通过，B 的校验失败；第三个 agent 改同一行制造冲突 | A `status=merged`；B `status=verification_failed` 且目标分支未推进；冲突 agent `status=conflict` 且有冲突块；目标 HEAD 只含 A |
| 4. 双工打断 + 回放 | 启动 5 步任务；第 3 步执行 `sleep` 工具时注入 `REWIND_AND_BRANCH`；等待重规划完成；调用 replayer | 被打断的旧进程按 PID+starttime 确认消失；rewind 可合法重跑第 3 步，故允许出现新的 `sleep` 进程、不采用 `pgrep sleep` 为空；workspace commit 等于 step-2 checkpoint；存在 `rewind/...` 分支；最终 `COMPLETED`；Mock 回放输出报告 |

**确定性测试通道（锁定）**

- 写端侧 `local_data`：`docker compose -f tests/chaos/docker-compose.showcase.yml exec -T edge-daemon sh -c 'mkdir -p /data/local/app && cat > /data/local/app/main.py' < fixture`。
- 写云端 `workspace_data`：只经 workspace-engine 的 `POST /internal/v1/workspaces/demo-ws/files/batch`（`/data/workspaces` 唯一写者）；读取断言可用 `docker compose ... exec -T harness-control cat /data/workspaces/demo-ws/app/main.py`（只读挂载），不得直接写卷。
- 禁止宿主机按命名卷物理路径读写，禁止依赖容器内临时路径推断；所有写入必须走上两条通道之一。

**时序要求**

- 场景 1 的 500ms 从写入完成计时到云端可读；在本地 Compose 上必须满足；若 CI 机器过慢，允许 `HARNESS_SYNC_BUDGET_MS` 覆盖，但默认 500。
- 场景 2 断网至少保持 1s，确保双端写入都发生在断网窗口。
- 场景 3 校验命令使用 `python -m pytest -q tests/fixture`，失败分支故意引入断言错误。
- 场景 4 的 `sleep` 工具必须真实运行在沙箱中；打断后按 PID+starttime 断言旧进程身份消失，不断言“系统中不再存在 `sleep 5`”，因为 rewind 会合法地重新执行被回滚的第 3 步。

**输出**

- 每个场景一个 Rich Panel，显示步骤、耗时、断言结果、关键 ID。
- 最终汇总表：`SCENARIO | RESULT | DURATION`；全部 PASS 退出码 0，否则 1。
- 产物写入 `tests/chaos/artifacts/<timestamp>/`：Trace 目录、workspace diff、冲突文件、回放报告、容器日志摘要。
- 全流程 180s 超时；任一场景超时立即失败并打印诊断命令。

### 10.6 Phase 5 测试与验收

| 测试文件 | 用例（公开行为） | Given → When | Then（可观察结果） | 层级/边界 |
|---|---|---|---|---|
| `backend/tests/integration/test_harness_api.py` | `test_run_lifecycle_over_http` | Given `HARNESS_ENABLED=true`，创建 run → pause → resume → cancel | 各响应 `status` 与 `RunState` 映射正确；`GET /health` 匿名可用 | 后端集成（真实 SQLite） |
| `backend/tests/integration/test_harness_api.py` | `test_tenant_cannot_read_other_run` | Given 租户 B 访问租户 A 的 `run_id` → `GET` | `404`，不泄露存在性 | 后端集成 |
| `backend/tests/integration/test_harness_tools.py` | `test_checkpoint_failure_blocks_tool` | Given Snapshotter 返回 `checkpoint_failed` → 调 `side_effect` 工具 | 工具未执行（Fake Sandbox 无命令）；审计含失败；`checkpoint_failed` 返回 | 后端集成（Sandbox 边界替身） |
| `backend/tests/integration/test_harness_tools.py` | `test_failed_tool_rolls_back_to_pre_call_checkpoint` | Given 工具执行失败 → 调用结束 | `rollback_to_step(tool_call_id)` 生效；workspace HEAD 等于 pre-call | 后端集成 |
| `backend/tests/integration/test_harness_workflow.py` | `test_approval_reject_rolls_back` | Given 进入 approval 前有 checkpoint → 人工拒绝 | 回滚到审批 checkpoint；审批结果写入；工具未执行 | 后端集成 |
| `web/tests/test_harness_inspector.spec.ts` | `test_inspector_renders_trace_and_diff` | Given 固定 Trace JSON → 打开 `/harness/runs/:id` | Span 树/类型筛选/commit 前后可见；Diff 面板渲染 unified diff | 前端组件（HTTP stub） |
| `web/tests/test_harness_inspector.spec.ts` | `test_rollback_requires_confirmation` | Given 点击“一键回滚” → 取消/确认 | 取消不发请求；确认后调用 API 并刷新 checkpoint 列表 | 前端组件（HTTP stub） |
| `tests/chaos/e2e_showcase.py` | `test_four_scenarios_pass` | Given Compose 环境 → 运行 4 场景 | 全部 PASS，退出码 0；`artifacts/<ts>/` 含 Trace/Diff/冲突/回放报告 | E2E（真实 Compose） |

**测试顺序（Red → Green Tracer Bullets）**

1. `test_run_lifecycle_over_http` → 落地后端路由与 `RunState` 映射；
2. `test_tenant_cannot_read_other_run` → 落地租户过滤；
3. `test_checkpoint_failure_blocks_tool` → 落地工具门禁 fail-closed；
4. `test_failed_tool_rolls_back_to_pre_call_checkpoint` → 落地失败回滚；
5. `test_approval_reject_rolls_back` → 落地审批节点联动；
6. `test_inspector_renders_trace_and_diff` → 落地 Inspector 只读视图；
7. `test_rollback_requires_confirmation` → 落地写操作确认；
8. `test_four_scenarios_pass` → 最后串 Compose 全链路。

```bash
# 1. 静态检查（默认 addopts 已排除 -m docker；Docker 用例单独跑）
cd OmniHarness && python -m pytest tests -q
cd OmniHarness/cmd/edge-daemon && go test ./...

# 2. EdgePilot 后端
cd backend && python -m pytest tests/integration/test_harness_api.py tests/integration/test_harness_tools.py -q

# 3. 前端
cd web && npm run test -- --run tests/test_harness_inspector.spec.ts

# 4. EdgePilot 既有回归（HARNESS_ENABLED=false）
cd backend && HARNESS_ENABLED=false python -m pytest -q
cd web && npm run test -- --run

# 5. 混沌演示
docker compose -f tests/chaos/docker-compose.showcase.yml up -d --build
python tests/chaos/e2e_showcase.py
docker compose -f tests/chaos/docker-compose.showcase.yml down -v
```

**门禁**：4 场景全 PASS；EdgePilot 既有后端/前端全量测试不回归；`HARNESS_ENABLED=false` 时启动无额外依赖。

### 10.7 Phase 5 集成图

```mermaid
flowchart TB
    UI[Vue3 HarnessInspector] --> API[FastAPI /api/v1/harness]
    API --> HB[HarnessRuntimeBridge]
    HB --> RT[OmniHarness Runtime]
    RT --> WS[Workspace Sandbox]
    RT --> TR[Trace Recorder]
    RT --> SY[Sync Gateway]
    SY <--> GD[Go edge-daemon]
    API --> DB[(harness_runs / audit)]
    RT --> ST[(StateStore)]
```

---

## 11. 执行顺序与阶段门禁

### 11.1 严格顺序

```text
Phase 1 → Phase 2 → Phase 3 → Phase 4 → Phase 5
```

- 不允许跳阶段；不允许“先接 UI 再补引擎”。
- 每个 Phase 完成后：
  1. 跑该 Phase 全部测试；
  2. 跑上一 Phase 的回归测试；
  3. 把该 Phase 的 Mermaid 图补进 `docs/architecture.md`；
  4. 更新 §12 追溯矩阵状态；
  5. 才能进入下一 Phase。

### 11.2 每阶段命令

下表命令用于**最终验收**；实现过程必须按 §5.11.5 的垂直切片红→绿推进，不得先把整张测试表写完后一次性跑。

| Phase | 命令 | 必须全绿 |
|---|---|---|
| P1 | `cd OmniHarness && python -m pytest tests/workspace -q`；`python -m pytest tests/workspace -q -m docker` | 是 |
| P2 | `cd OmniHarness/cmd/edge-daemon && go test ./...`；`cd OmniHarness && python -m pytest tests/sync -q`；`python tests/sync_e2e.py` | 是 |
| P3 | `cd OmniHarness && python -m pytest tests/runtime -q` | 是 |
| P4 | `cd OmniHarness && python -m pytest tests/eval -q` | 是 |
| P5 | 见 §10.6；`docker compose ... config -q`；`python tests/chaos/e2e_showcase.py` | 是 |

> **默认 pytest 范围**：`OmniHarness/pyproject.toml` 设置 `addopts = "-m 'not docker'"`，因此 `cd OmniHarness && python -m pytest -q` 默认排除所有 `@pytest.mark.docker` 用例；Docker 集成测试是**独立门禁** `python -m pytest -m docker tests/workspace/test_sandbox_docker.py -q`，不能用默认套件全绿替代。

### 11.3 Phase Definition of Done

所有 Phase 的 DoD 都包含 §5.11：只测公开 Seam、按 §5.11.5 垂直切片红→绿推进、无 §5.11.4 反模式；否则测试全绿也不算完成。

| Phase | DoD |
|---|---|
| P1 | 沙箱超时杀进程组；checkpoint/rollback/diff 可用；worktree 合入门禁可用；Docker 集成测试通过 |
| P2 | 协议 Schema 落地；Go daemon 可断网 WAL + 重连对账；网关原子写 + 反向推送；E2E 冲突保留 |
| P3 | 状态机事件溯源；pause/resume/cancel；双工打断两种策略；预算/死循环/压缩全部有测试 |
| P4 | Trace 录制完整；Mock/Live 回放；回归报告；脱敏与故障隔离 |
| P5 | EdgePilot 接入可开关；Inspector 可看 Trace/Diff；4 场景 3 分钟 PASS |

### 11.4 Mermaid 文档沉淀

每阶段完成后，将该阶段图（§6.7、§7.6、§8.10、§9.7、§10.7）复制到 `docs/architecture.md` 对应章节，并补一段 3–5 句的数据流说明。图与正文不一致时，以 spec 为准并修正文档。

### 11.5 实施计划拆分

本 spec 是总纲。`writing-plans` 必须按 Phase 拆成 5 个独立实施计划（P1–P5），每个计划只引用本 spec 对应章节与全局契约；禁止把所有 Phase 混成一个巨型计划。每个计划的第一项任务必须是“跑通该 Phase 的测试入口”，最后一项必须是“更新 §12 矩阵状态 + 补 Mermaid”。

> 附录 A 保留提示词原始文件名（`tests/test_workspace.py`、`tests/test_runtime.py`、`tests/test_eval.py`）；为避免 pytest 重复收集，本 spec 已将同一批用例落到 `tests/workspace`、`tests/runtime`、`tests/eval`，能力要求不变，只是入口目录化。

### 11.6 AI 编程助手分阶段执行规范

实施 Phase N 时，AI 编程助手必须遵守以下四条铁律；违反任一条视为该 Phase 未完成：

1. **上下文精确切片**：只注入 `§3（锁定决策）+ §5（全局契约）+ 对应 Phase 章节 + §12 对应矩阵行`；禁止把全量 spec 灌入上下文，避免长上下文退化、遗漏锁定决策或改错相邻 Phase。
2. **契约先行（Contract-First）**：每个 Phase 先落地 `models.py`、`protocols.py` 与全部函数签名，逐项确认字段、类型、默认值、错误码与 §5/§6.8 对齐后，再写业务逻辑；禁止先写实现再补契约。
3. **测试驱动验收**：按 §5.11.5 垂直切片推进——先让当前切片的唯一测试失败，再写最小实现转绿；禁止先写全部测试再写实现。必须运行 §11.2 的真实命令（含 `-m docker` 与 `sync_e2e.py`），把真实终端报错贴回并修复；严禁跳过 Docker/集成/E2E 测试，严禁用 mock 结果冒充真实通过。
4. **文档与矩阵同步**：每阶段全绿后，同步更新 `docs/architecture.md` 的 Mermaid 图与 §12 矩阵状态（`P/T` → `T/A`）；未更新文档视为该 Phase 未收口。

---

## 12. 需求追溯矩阵

> **规格状态**：`P` = 已规划（spec 已定义），`T` = 有测试落点（测试文件/函数名已指定），`A` = 有验收命令。**实施状态**：`TODO` = 未开工，`PARTIAL` = 已完成主要路径但仍有明确缺口（缺口写在表后说明），`DONE` = 已实现且测试全绿。实施完成后规格状态应为 `T/A`、实施状态应为 `DONE`（或 `PARTIAL` 并注明原因）。

| 需求编号 | 提示词要求 | Spec 落点 | 测试/验收 | 规格状态 | 实施状态 |
|---|---|---|---|---|---|
| P1-R1 | Docker SDK 动态创建隔离容器、独立卷/共享卷隔离目录、CPU/内存限制 | §6.2.1–6.2.2 | `test_sandbox.py::test_create_uses_required_hardening_and_cpu_quota`、`test_sandbox_docker.py::test_container_hardening_allows_only_workspace_and_tmp_writes` | T/A | DONE |
| P1-R2 | 网络 `none` 或白名单代理 | §5.6、§6.2.1 | `test_sandbox.py::test_allowlist_proxy_is_not_implemented`、`test_allowlist_proxy_requires_proxy_url` | T/A | PARTIAL |
| P1-R3 | 进程组级超时，SIGKILL 整组，无孤儿 | §6.2.3 | `test_sandbox_docker.py` | T/A | DONE |
| P1-R4 | TTL 过期 + 异常退出回收 | §6.2.4 | `test_sandbox.py::test_labeled_orphan_is_reclaimed_by_a_new_manager`、`test_engine_api.py::test_lifespan_schedules_and_cancels_reclaim_task` | T/A | DONE |
| P1-R5 | 隐藏 `.harness_git`，不污染用户 `.git` | §6.3.1 | `test_snapshot.py` | T/A | DONE |
| P1-R6 | 副作用工具前自动 commit checkpoint | §6.3.3 | `test_snapshot.py` | T/A | DONE |
| P1-R7 | 按 step_id 回滚，输出 unified diff | §6.3.3 | `test_checkpoint_rollback_multi_step` | T/A | DONE |
| P1-R8 | 空变更幂等、不抛空提交异常 | §6.3.3 | `test_snapshot.py` | T/A | DONE |
| P1-R9 | git worktree 为每个子 Agent 隔离目录/分支 | §6.4.1 | `test_swarm_merge.py` | T/A | DONE |
| P1-R10 | Merge Gate 自动合并 + 校验；失败回滚 | §6.4.3 | `test_swarm_merge.py` | T/A | DONE |
| P1-R11 | 冲突结构化报告，交协调 Agent/人工 | §6.4.2–6.4.3 | `test_two_agents_same_file_conflict` | T/A | DONE |
| P1-R12 | Pydantic v2、类型注解、结构化日志 | §5.4、§6.2.1 | `test_logging.py::test_json_formatter_emits_required_fields` | T/A | DONE |
| P1-R13 | 外部命令/Docker 调用异常处理与重试 | §5.3、§6.2.2 | `test_sandbox.py::test_docker_create_retries_flaky_api_errors`、`test_snapshot.py::test_git_failure_is_mapped_to_checkpoint_failed` | T/A | DONE |
| P1-R14 | `tests/workspace` 覆盖提示词要求的 3 个场景 | §6.5 | `pytest tests/workspace`（固定函数名见 §6.5） | P/T/A | DONE |
| P1-R15 | 引擎/控制面/沙箱统一 `/data/workspaces`，worktree 绝对路径一致 | §3 D3/D4、§6.2.1–6.2.2、§6.4.1 | `test_paths.py::test_engine_sandbox_shared_volume_path`、`test_worktree_gitdir_points_to_engine_private_metadata` | T/A | DONE |
| P1-R16 | 超时 kill 后显式关闭 Docker exec stream/socket | §6.2.3 | `test_sandbox_docker.py` | T/A | DONE |
| P1-R17 | `workspace-engine` 9 条内部 HTTP 契约 + Bearer 鉴权 | §6.8 | `test_engine_api.py`（9 条路由 + 幂等/错误封套） | T/A | DONE |
| P2-R1 | 协议信封字段完整 | §7.1.1 | `test_protocol.py` | T/A | DONE |
| P2-R2 | fsnotify 监听 + 200ms 防抖 + 忽略规则 | §7.2.3 | `watcher_test.go` | T/A | DONE |
| P2-R3 | SHA-256、增量 Diff/二进制块、WebSocket | §7.1.2、§7.2.5 | `transport_test.go`、`test_gateway.py` | T/A | PARTIAL |
| P2-R4 | 断网 WAL、bbolt/SQLite | §7.2.4 | `store_test.go`、`test_sync_store.py` | T/A | DONE |
| P2-R5 | 重连交换 Merkle/清单/revision | §7.1.3、§7.2.6 | `reconciler_test.go`、`syncloop/loop_test.go` | T/A | DONE |
| P2-R6 | 单端补发、双端冲突 `.local.conflict` | §7.1.4、§7.2.6 | `reconciler_test.go`、`syncloop/loop_test.go`、`tests/sync_e2e.py` | T/A | DONE |
| P2-R7 | Python FastAPI WebSocket 网关 | §7.3 | `test_gateway.py`、`test_gateway_reconcile.py` | T/A | DONE |
| P2-R8 | 云端 Agent 变更反向推送 | §7.3 | `test_gateway.py`、`tests/sync_e2e.py` | T/A | DONE |
| P2-R9 | Go 分层 watcher/store/transport/reconciler | §7.2.1 | `go test ./...`、`go vet ./...` | T/A | DONE |
| P2-R10 | event_id 幂等 | §5.7、§7.2.4 | `store_test.go`、`test_gateway_reconcile.py` | T/A | DONE |
| P3-R1 | 事件溯源状态机，崩溃恢复 | §8.1 | `test_crash_resume.py::test_crash_mid_tool_parks_unknown_instead_of_reissuing` | P/T | PARTIAL |
| P3-R2 | pause/resume/cancel 持久化 | §8.2 | `test_pause_resume_cancel.py` | P/T | DONE |
| P3-R3 | 非幂等工具 `run_id+step_id` 幂等键 | §8.3 | `test_idempotency.py` | P/T | DONE |
| P3-R4 | 高优先级异步控制总线 | §8.4 | `test_barge_in.py` | P/T | DONE |
| P3-R5 | 打断取消 asyncio.Task + 杀沙箱进程组 | §8.4 | `test_barge_in.py` | P/T | PARTIAL |
| P3-R6 | APPEND_CONSTRAINT / REWIND_AND_BRANCH | §8.4 | `test_barge_in.py` | P/T | DONE |
| P3-R7 | 回滚 step_k 并开新分支重规划 | §8.4 | `test_barge_in_rewind`、`test_live_rewind_after_resume_reexecutes_target` | P/T | DONE |
| P3-R8 | Token/墙钟/工具次数硬预算 | §8.5 | `test_governance.py` | P/T | DONE |
| P3-R9 | 连续 3 次相同工具相似参数熔断 | §8.5 | `test_governance.py` | P/T | DONE |
| P3-R10 | 上下文压缩、摘要、原始日志落盘 | §8.6 | `test_compaction.py` | P/T | PARTIAL |
| P3-R11 | LLM/Tool Protocol，可接 MCP | §8.7 | 代码评审 + 单测 | P/T | PARTIAL |
| P3-R12 | `tests/runtime` 覆盖打断/熔断 | §8.8 | `pytest tests/runtime` | P/T/A | DONE |
| P3-R13 | `InterruptRequest` 多模态字段与 API 严格一致 | §8.4、§10.2 | `test_interrupt_contract.py` | P/T | DONE |
| P4-R1 | Trace→Span 因果树，6 类 Span | §9.1 | `test_records_span_tree_with_commits`、`test_nested_spans_preserve_parent_ids`、`test_record_event_appears_as_typed_span`、`test_unknown_span_type_rejects_span`、`test_tool_span_parent_is_the_tool_call_llm_span` | T/A | DONE |
| P4-R2 | 记录 commit before/after、token、I/O | §9.1、§9.2 | `test_records_span_tree_with_commits`、`test_runtime_annotates_tool_and_llm_spans`、`test_empty_llm_usage_records_none_token_usage`、`test_total_cost_is_summed_only_when_every_usage_has_cost`、`test_llm_span_records_context_size_and_pre_compaction_messages`、`test_llm_span_uses_compactor_reported_token_counts` | T/A | DONE |
| P4-R3 | 异步批量落盘、脱敏、故障隔离 | §9.2 | `test_batch_size_triggers_flush`、`test_flush_interval_triggers_flush`、`test_redacts_secrets_in_span_input`、`test_recorder_failure_does_not_block_runtime`、`test_backpressure_strips_large_attributes`、`test_write_failure_surfaces_typed_error_without_hanging` | T/A | DONE |
| P4-R4 | DETERMINISTIC_MOCK 回放 | §9.3 | `test_mock_replay_reuses_recorded_tool_outputs`、`test_missing_recorded_output_fails_loudly`、`test_replay_uses_sanitized_tool_args_hash` | T/A | DONE |
| P4-R5 | SANDBOX_LIVE 恢复 commit 真实重跑 | §9.3 | `test_live_replay_restores_initial_commit`、`test_live_resolves_final_commit_tree`、`test_live_failure_cleans_up_temp_worktree` | T/A | PARTIAL |
| P4-R6 | RegressionRunner 六项指标 + Markdown | §9.4 | `test_regression_report_metrics_and_markdown`、`test_regression_cost_is_null_when_either_arm_missing`、`test_regression_exception_becomes_error_case`（`avg_recovery_ms` 为回放准备耗时） | T/A | DONE |
| P4-R7 | `tests/eval` 覆盖录制 + 双模式回放 | §9.5 | `pytest tests/eval -q`（103 passed） | T/A | DONE |
| P5-R1 | EdgePilot 接入 Sandbox/Daemon/Runtime | §10.1–10.2 | `backend/tests/integration/test_harness_api.py`、`test_harness_tools.py`、`test_harness_workflow.py`（52 passed）；`OmniHarness/tests/harness_control` | P/T | PARTIAL |
| P5-R2 | 保留 Vue3 前端，Inspector 看 Trace/Diff | §10.3 | `web/tests/test_harness_inspector.spec.ts`、`web/tests/test_harness_api.spec.ts` | P/T | PARTIAL |
| P5-R3 | 4 场景混沌演示 | §10.5 | `OmniHarness/tests/chaos/e2e_showcase.py`（真实栈 4/4 PASS；artifact `tests/chaos/artifacts/20261207-022905`；sync 218ms、断网冲突、swarm 门禁、rewind+replay；脱敏汇总 `artifacts/summary.json`） | P/T/A | DONE |
| P5-R4 | 3 分钟内全自动、PASS/FAIL | §10.5 | 总耗时 22.98s / 180s 预算；退出码 0 仅当 4/4 PASS | P/A | DONE |
| P5-R5 | Compose 含 Control Plane/Sync/Toxiproxy/Daemon | §10.4 | `OmniHarness/tests/chaos/test_compose_contract.py`（17 passed）、`docker compose config -q` | P/A | DONE |
| P5-R6 | 每阶段 Mermaid 进 architecture.md | §11.4 | `docs/architecture.md` §7–§11 Mermaid（时序/状态/流程/集成图） | P/A | DONE |
| P5-R7 | `toxiproxy-init` 自动创建 `sync` 代理，消除 8666 冷启动竞态 | §10.4 | `test_toxiproxy_init_is_idempotent_and_waits_for_health`、`test_edge_daemon_waits_for_toxiproxy_init_and_uses_proxy_url` | P/A | DONE |
| P5-R8 | AI 助手按 §11.6 四条铁律分阶段执行 | §11.6 | `docs/plans/2026-12-05-omniharness-p5-integration-plan.md` Task 1–9 + 分阶段提交 | P/A | DONE |

> **P1 实施状态说明（v1.9）**：
> - P1-R2：MVP 只支持 `network=none`；`allowlist_proxy` 在沙箱创建时返回 typed `not_implemented`（`allowlist_proxy is not implemented; use network=none`），不再注入代理环境。真正的网络白名单隔离未实现，故记 `PARTIAL`。

> **P3 实施状态说明（v1.6）**：
> - P3-R1：崩溃时未完成的 `TOOL_REQUEST` 记录为 `unresolved_tool_ids`，写入 `stale=true` 的 synthetic `TOOL_RESULT` 并令调用 blocked；runtime 停在 `WAITING_APPROVAL`。`skip`/`retry`（`retry` 只放行一次）仅是**进程内运行时**的 `resume(..., approval=...)` 出口；控制面 `POST /runs/{id}/resume` 当前只转发 `human_input`，不暴露 `approval`，外部恢复只能 `cancel`，把审批出口接入 API 是后续工作。不会自动改 step_id 重发非幂等工具。这是可控停泊，不是全自动恢复，故记 `PARTIAL`。
> - P3-R5：Task 8 的异步单测验证了 `asyncio.Task` 取消、`task.cancel()` 后最多 5s 等待以及 `SandboxPort.kill_process_group` 边界调用；真实 Docker 容器内进程组检查（§8.8 的 S7 真实 Docker 部分）未在本次门禁运行，故记 `PARTIAL`。
> - P3-R7：checkpoint 回滚、`rewind/<run_id>/<n>` 分支、checkpoint 缺失拒绝与 REWIND 事件重放均有测试；`CHECKPOINT_CREATED` 现在持久化 pre-call messages，进程重启后实时 resume 再 REWIND 可恢复旧对话内容（`test_live_rewind_after_resume_reexecutes_target` 断言消息截断与再次执行目标工具）。
> - P3-R10：确定性截断、system + 最近 K 轮保留、原始日志落盘及可选 summarizer 路径均有测试；summarizer 的 LLM 用量尚未接入 `BudgetGuard`/Trace（`ContextCompactor` 无预算依赖），故记 `PARTIAL`。
> - P3-R11：LLM/Tool/Workspace/Sandbox 均按 Protocol 形状鸭子类型注入并有边界替身测试；仓库内尚未提供独立的 `LLMProtocol`/`ToolRegistryProtocol` 声明或 MCP 适配器，故记 `PARTIAL`。

> **P4 实施状态说明（v1.7）**：
> - P4-R5：`TrajectoryReplayer` 仍保留从 `manifest.initial_commit` 创建 detached worktree、真实工具重跑与最终 tree hash 对比的实现，并由 `test_replayer_live.py` 覆盖；但控制面 `harness_control/service.py::replay` 对 `SANDBOX_LIVE` 返回 typed `not_implemented`，前端 Inspector 已移除 Live 选项。该路径不再是可交付/演示路径，故记 `PARTIAL`。

> **P5 实施状态说明（v1.8）**：
> - P5-R1：`register_harness_tools` 与 5 个 `harness.*` 工具的门禁有单测/集成测试，但该函数当前没有生产调用者，默认工具注册表也不包含任何 `harness.*`；生产接线仍是缺口，故记 `PARTIAL`。
> - P5-R2：Inspector 的只读 Trace/Diff 视图仍在，但 Live 回放选项已移除；`GET /api/v1/harness/runs` 列表只返回本地已存的最后已知 `workspace_commit`（允许为空），当前示例数据故意为空，等待后续 schema 工作，故记 `PARTIAL`。
> - P5-R3/R4：在干净栈（删除沙箱后 `down -v`、重建全部镜像）执行 `python tests/chaos/e2e_showcase.py`，4/4 PASS、退出码 0、总耗时 22.98s（预算 180s），artifact 为 `OmniHarness/tests/chaos/artifacts/20261207-022905`，脱敏汇总为 `artifacts/summary.json`。四场景分别验证：sync 218ms + 运行期 `SYNC_EVENT`；Toxiproxy 断网后云端 `CLOUD`/本地 `CLOUD`/`app/main.py.local.conflict=LOCAL` 且冲突记录未解决；swarm A `merged`、B `verification_failed`、C `conflict` 且 HEAD 不变；第 3 步 `sleep 5` 在途时 `REWIND_AND_BRANCH`，旧进程组按 PID+starttime 确认退出，`rewind/<run_id>/1` 分支存在且指向 checkpoint，run `COMPLETED`，`DETERMINISTIC_MOCK` replay `status=ok/final_state=COMPLETED`。真实引擎 run 的最终 commit 为 `b475467`；Mock replay 使用只读适配器、head 为录制初始 commit `49b9285`，不修改 EngineWorkspace，故不把 `49b9285` 当作回放后的引擎 HEAD。场景 4 不断言“系统中不再存在任何 sleep 5”，因为 rewind 会合法地重新执行被回滚的第 3 步；断言的是被打断的旧进程身份消失。
> - 真实链路暴露并修复的产品缺陷：`workspace/Dockerfile.workspace` 的 `harness-exec` CRLF 导致沙箱 exec 全部 255（`sed` 归一化 + 契约测试）；HTTP docker-socket-proxy 重新分块被 hijack 的 exec 流导致 stdout 丢失/每次 10s（`Dockerfile.dockerproxy` + `docker_proxy.go` 透明转发）；engine workspace 租约全互斥使同步在长工具期间 409（改为 exec/files-batch 共享、checkpoint/rollback/merge 独占，`test_files_batch_is_allowed_while_exec_holds_shared_lease`）；rewind 复用幂等记录导致回滚后的工具不再执行（`e1708bc`，按 `(run, step)` 删除并强制重执行 + tini 回收）；回放把 rewind 前后两次尝试当成一条轨迹导致 `replay_tool_output_missing`（`250683c`/`9b010b7`，按目标 checkpoint 收敛到最终分支、使用 rewind 后的 plan 并重编号工具序号）。
> - 复审修复（`9b010b7`）：files/batch 在共享租约内增加每工作区批处理互斥，保证 `base_sha256` 检查与写入原子；branch 在同一 commit 上重试幂等，崩溃恢复不再 `branch_exists`；`CHECKPOINT_CREATED` 持久化 pre-call messages，重启后 REWIND 可恢复对话（`test_live_rewind_after_resume_reexecutes_target` 断言截断）；checkpoint 在旧分支被回滚后生成新代际（`test_recheckpoint_after_rewind_captures_new_tree`）。
> - 门禁（复审后）：OmniHarness full 613 passed / 4 skipped / 4 deselected；`tests/chaos` 24 passed；web 220 passed；Go edge-daemon 全包通过；backend harness 52 passed；backend full `HARNESS_ENABLED=false` 933 passed / 2 skipped（2 个 Redis 依赖用例在无 Redis 环境下失败，提供 Redis 后均通过）。

> **P2-R3 说明**：网关已实现并测试 `unified_diff` 应用、失败回退 `full`、256 KiB 二进制 chunks 与 WebSocket 传输；Go daemon 因 bbolt 只保存哈希、不保存 base 内容，上传时只发送 `full`（<5 MiB）或 `chunks`（≥5 MiB），不生成 `unified_diff`；daemon 入站也只接受 `full`/`chunks`，不接受 `unified_diff`（网关反向推送始终发送 full/chunks）。因此该行记为 `PARTIAL`，缺口为“端侧生成/应用 diff”，不影响内容正确性。

> **P2 收口补充（v1.5）**：
> - **base 语义**：缺失 `base_sha256` 不等于“无条件覆盖”。网关对 UPSERT 先读云端现状，存在且哈希不同即 `sync_conflict`（仅不存在时允许创建）；对 DELETE 仅在目标不存在时幂等成功，存在即冲突。daemon 入站以可信 `last_synced_sha256` 代替缺失 base，无可信 base 且本地有内容时保留为新的 `.local.conflict` 再应用云端版本；出站仅在已知时发送 base。
> - **永久冲突与 ACK**：永久 `sync_conflict` 必须保留可信 base 并持久化 `needs_full_reconcile`，随后发送 HELLO 触发对账；可重试 `ERROR` 保留（分块）帧并按既有退避重试，网关的 chunk 缓冲仅在 apply 成功后释放。ACK 携带 revision，`last_synced_sha256` 只在 `revision >= 已记录 AckRevision` 时前移，重放旧 ACK 不会回退。
> - **watcher 溢出**：fsnotify overflow 经公开 Source seam 调用 `RequestReconcile`，持久化 `needs_full_reconcile=true`，在队列排空后 HELLO；只有成功 RECONCILE 才清除该标志。
> - **持久化与引导**：生产网关必须显式提供 `HARNESS_SYNC_DB`（`sync.db`），`:memory:` 仅用于测试；首次 HELLO 通过引擎新增的 `GET /internal/v1/workspaces/{id}/files` 列表引导 `file_index`/tombstones，避免丢失 DB 后把云端误判为空并产生无 base 上传。
> - **配额与鉴权**：网关按 `file_index` 聚合工作区大小，默认 10 GiB，超出在 apply 前以 `quota_exceeded` 拒绝（上限可注入用于测试）。缺失/空 `HARNESS_SYNC_TOKEN` 在启动时失败关闭；只有显式 `HARNESS_ALLOW_INSECURE=1` 才允许无鉴权开发模式，WS 与 internal 路由均 401。
> - **ERROR 一等化**：`ERROR` 已进入 schema operation 枚举，强制 `code`/`message`，可选 `ack_msg_id`/`event_id`/`retryable`；网关与测试使用同一 schema 校验真实错误信封。
> - **忽略规则**：`.git/`、`.harness_git/`、`.harness_sync.db*`、`.harness-sync-*`、`*.local.conflict*` 与元数据路径始终按硬拒绝规则生效，`.gitignore`/`.harnessignore` 中的 `!` 反选不能重新包含它们。

---

## 13. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| Docker 不是强多租户隔离 | 不可信代码逃逸 | 明确边界；非 root/只读 rootfs/cap drop；不可信代码另上 gVisor/Kata |
| 进程组 kill 受容器/驱动差异影响 | 孤儿进程 | 统一 `harness-exec` + PGID 文件；超时后二次校验；Docker 集成测试必须真跑 |
| Git 大仓库 checkpoint 慢 | 工具链卡顿 | 默认忽略缓存/依赖；验收以 10k 文件为基线；超过阈值告警并建议拆 workspace |
| 同步回声/死循环 | 双端互相覆盖 | suppress map + 内容哈希 + event_id 幂等；应用前校验 base hash |
| 双端冲突误判 | 用户代码丢失 | 永不静默覆盖；`.local.conflict` + 冲突记录；冲突未解决不自动同步 |
| 打断竞态 | 旧工具结果写入新分支 | 取消后丢弃 stale 结果；每步校验 `run_id+step_id+attempt` |
| 回放不确定 | 回归结果不可信 | Mock 模式固定工具输出；未命中直接失败；记录所有非确定性输入 |
| 3 分钟演示 flaky | 面试演示失败 | 固定 Mock LLM、固定 fixture、Toxiproxy 精确断网、每场景独立超时与诊断日志 |
| Windows 开发差异 | 进程组/网络行为不同 | Linux 容器为参考；Windows 只做开发入口；关键验收在 Linux 跑 |
| EdgePilot 回归 | 现有业务被破坏 | `HARNESS_ENABLED=false` 默认；适配层隔离；每阶段跑既有测试 |

---

## 14. 变更控制

- 本 spec 的 5 个 Phase、附录 A 的提示词要求、§3 的锁定决策，均为**验收基线**。
- 任何删除、降级、替换（例如把 Git 换成 OverlayFS、把 bbolt 换成 SQLite、把 4 场景减为 3 场景）都必须：
  1. 在本文新增决策记录；
  2. 更新 §12 追溯矩阵；
  3. 说明对 JD 映射的影响；
  4. 经用户确认。
- 如果实施中发现提示词内部矛盾，以“不丢失能力、可执行、可测试”为原则解决，并在 §3 追加决策，不得静默选择更简单的实现。
- “绝对符合”以 §12 矩阵全部 `T/A` + 5 个 Phase 门禁全绿为准。
- v1.2 的 37 项订正在不删减能力的前提下完成：附录 A 的测试文件入口改为目录收集、同步网关改为单一写者、worktree 增加第二合法根；正文、测试表与 §12 已同步，未降低任何提示词要求。

---

## 附录 A：5 段 Execution Prompts（原文保留）

> 以下为需求基准原文，实施时可直接复制到 AI 编程助手。正文与附录冲突时，以正文的锁定决策为准；附录中的能力要求不得删减。

### A.1 Phase 1

```text
你现在是一名资深的 AI Infrastructure 架构师。请帮我在 `workspace/` 目录下用 Python 3.11+ 实现一个生产级的隔离 Agent Workspace 与快照引擎，核心包含三个模块：

1. `workspace/sandbox.py` (`SandboxManager`):
   - 基于 `docker` Python SDK 管理隔离执行容器，支持配置 `cpu_quota`、`mem_limit`、`network_disabled` 和持久化工作卷挂载。
   - 实现 `exec_command(sandbox_id, cmd, timeout_sec)`：支持流式捕获 stdout/stderr，并在超时或取消时通过进程组 (`setsid` / `kill -9 -pgid`) 彻底清理容器内派生子进程，返回结构化的 `ExecResult(exit_code, stdout, stderr, duration_ms, timed_out)`。
   - 实现容器池回收机制 `reclaim_expired(ttl_sec)`，防止僵尸容器泄漏。

2. `workspace/snapshot.py` (`WorkspaceSnapshotter`):
   - 在工作区目录内初始化独立的 git 元数据目录（使用 `--git-dir=.harness_git --work-tree=.`，不干扰业务自身的 `.git`）。
   - 提供 `create_checkpoint(step_id, metadata) -> commit_hash`、`rollback_to(commit_hash)` 和 `get_diff(from_hash, to_hash) -> str` 方法。
   - 确保空变更时也能安全生成幂等标记，不抛出 git commit 空提交异常。

3. `workspace/swarm_merge.py` (`SwarmWorkspaceCoordinator`):
   - 基于 `git worktree` 为并行运行的多个子 Agent (`agent_id`) 分配独立的子目录与分支。
   - 实现 `merge_agent_branch(agent_id, verify_cmd: Optional[str]) -> MergeResult`：尝试将子 Agent 分支合并回主分支；若发生合并冲突，提取冲突文件路径与冲突块内容并回滚合并现场；若提供了 `verify_cmd`，合并后自动在沙箱内执行校验，校验失败则自动回滚。

要求：
- 严格使用类型注解（Type Hints）和 Pydantic v2 定义所有输入输出模型。
- 所有外部命令与 Docker 调用均需包含完善的异常处理和结构化日志。
- 在 `tests/test_workspace.py` 中编写完整的 pytest 测试用例，覆盖：命令超时强杀、多步 Checkpoint 回滚、以及两个子 Agent 修改同一文件触发合并冲突检测的场景。
```

### A.2 Phase 2

```text
请帮我构建端云协同 Workspace 同步子系统，采用 Go 实现端侧守护进程，Python (FastAPI) 实现云端同步网关，解决跨端文件实时同步与断网重连状态对账问题：

1. Go 端侧守护进程 (`cmd/edge-daemon/`):
   - 使用标准库 + `fsnotify` + `gorilla/websocket` 实现轻量级 CLI 守护进程，启动参数支持 `--workspace-id`、`--local-dir`、`--cloud-ws-url`。
   - 实现目录监听器（内置 `.gitignore` 规则过滤与 200ms 变更防抖合并），计算文件 SHA-256 哈希，避免循环触发（忽略由云端刚同步到本地的写入事件）。
   - 实现断网本地持久化缓冲队列（使用纯 Go 的 `modernc.org/sqlite` 或 `bbolt`），网络断开时记录有序变更事件；指数退避重连成功后，先执行 `Reconcile` 握手协议：比对双端文件哈希清单与单调递增 `revision`，自动补发缺失变更；若发现双端在断网期间修改了同一文件，保留本地版本为 `<filename>.local.conflict` 并上报冲突事件，绝不静默覆盖用户代码。
   - 具备幂等去重能力，每条同步消息携带全局唯一 `event_id`。

2. Python 云端同步网关 (`workspace/sync_server.py`):
   - 基于 FastAPI WebSocket 实现服务端连接管理，维护 `workspace_id` 到云端沙箱挂载目录的映射。
   - 接收端侧增量变更并原子写入云端目录；同时提供 `notify_cloud_change(workspace_id, changed_paths)` 接口，供云端 Agent 修改文件后实时反向推送到端侧。

要求：
- Go 代码遵循清晰的分层（`watcher/`、`store/`、`transport/`、`reconciler/`），包含完整的 `go.mod`。
- 提供一个端到端测试脚本：启动云端网关和 Go Daemon，模拟断网后同时修改本地文件和云端文件，恢复网络后验证自动对账与冲突保留逻辑。
```

### A.3 Phase 3

```text
请在 `runtime/` 目录下用 Python 实现一个高可靠、支持实时双工打断与资源治理的 Agent Harness 执行内核：

1. `runtime/engine.py` (`HarnessRuntime`):
   - 实现基于事件溯源（Event Sourcing）的异步状态机执行循环，状态包括 `INIT`, `PLANNING`, `EXECUTING`, `INTERRUPTED`, `WAITING_APPROVAL`, `COMPLETED`, `FAILED`。
   - 支持优雅的 `pause(run_id)`、`resume(run_id, human_input)` 和 `cancel(run_id)`，所有状态转换及工具调用参数均持久化（抽象 `StateStore` 接口并提供 SQLite/PostgreSQL 实现）。
   - 内置幂等工具调用包装器：对标记为非幂等的工具（如发送通知、写入外部数据库），结合 `run_id + step_id` 生成幂等键，防止重试时产生重复副作用。

2. `runtime/barge_in.py` (`DuplexInterruptController`):
   - 实现任务运行中的实时打断（Barge-in）机制：允许外部随时向正在运行的 `run_id` 注入高优先级用户干预指令。
   - 收到干预信号后，立即取消当前正在挂起等待的 LLM 或 Tool 异步任务，调用 `WorkspaceSnapshotter` 清理半成品脏状态，并根据干预类型支持两种恢复策略：(a) 追加上下文继续当前分支；(b) 回滚 Workspace 到指定历史 `step_id` 并开启新分支重规划。

3. `runtime/governance.py` (`BudgetGuard` & `ContextCompactor`):
   - `BudgetGuard`: 实时追踪并硬限制单次任务的累计 Token 消耗、总执行耗时（Wall-clock）和工具调用次数；内置死循环检测（连续 3 次调用相同工具且参数高度相似时自动熔断）。
   - `ContextCompactor`: 当上下文 Token 超过设定水位线时，自动保留系统提示词与最近 $K$ 轮交互，将中间冗长的工具输出摘要压缩，并将完整原始日志转储至 Workspace 的 `.harness_logs/` 目录。

要求：
- LLM 调用与工具接口使用抽象 Protocol 定义，方便接入任意模型和 MCP 工具。
- 编写完整的异步单元测试 `tests/test_runtime.py`，模拟：任务执行到第 3 步时被用户语音/文本指令打断并回滚工作区重跑、以及触发死循环熔断的场景。
```

### A.4 Phase 4

```text
请在 `eval/` 目录下实现 Agent 执行轨迹录制与离线确定性回放（Replay）评测框架，满足长链路 Agent 的故障定位与版本回归需求：

1. `eval/recorder.py` (`TraceRecorder`):
   - 记录完整的因果追踪树（`Trace -> Span`），每个 Span 记录类型（`LLM_CALL`, `TOOL_EXEC`, `STATE_TRANSITION`, `SYNC_EVENT`, `INTERRUPT`）、起止时间戳、耗时、Token 消耗、输入输出快照，以及该步骤前后的 `workspace_commit_hash`。
   - 支持异步批量落盘与敏感信息（API Key、Token）自动脱敏，确保追踪组件自身异常不会阻塞主 Runtime 执行。

2. `eval/replayer.py` (`TrajectoryReplayer`):
   - 支持加载历史 Trace 文件并执行两种模式的回放：
     - `DETERMINISTIC_MOCK`: 拦截工具调用，直接返回历史 Trace 中记录的工具输出，仅重新执行 LLM 规划与状态机流转，用于低成本、快速验证新 Prompt 或新模型在长链路中的决策回归。
     - `SANDBOX_LIVE`: 自动将隔离 Workspace 检出（Checkout）到该 Trace 初始的 `commit_hash`，在真实沙箱中重新执行所有工具调用，验证端到端执行结果与文件产出。
   - 实现 `RegressionRunner`：批量运行评测集，自动对比基线版本（Baseline）与候选版本（Candidate）在**任务完成率、工具报错率、平均延迟和总 Token 成本**上的差异，生成清晰的 Markdown 评测报告。

要求：
- 在 `tests/test_eval.py` 中提供完整的录制与双模式回放测试用例。
```

### A.5 Phase 5

```text
请帮我编写一个端到端的混沌工程演示与验收脚本 `tests/chaos/e2e_showcase.py` 以及对应的 `docker-compose.showcase.yml`，将 `OmniHarness` 的所有核心能力串联成一个可一键运行、终端日志可视化极强的完整演示：

1. 一键环境编排 (`docker-compose.showcase.yml`):
   - 启动云端 Python Control Plane + Sync Gateway、模拟弱网代理（如 Toxiproxy 或内置延迟/断网开关）、以及端侧 Go `edge-daemon`。

2. 端到端故障注入演示脚本 (`tests/chaos/e2e_showcase.py`，使用 `rich` 库输出彩色实时面板):
   - **场景一（端云实时同步）**: 在本地目录写入一个 Python 项目文件，验证端侧 Go Daemon 捕获变更并在 500ms 内同步至云端隔离沙箱。
   - **场景二（断网重连与状态对账）**: 触发网络断开，分别修改本地和云端沙箱内的同一文件；恢复网络后，展示自动状态对账与 `.local.conflict` 冲突保护机制。
   - **场景三（Swarm 多 Agent 并发与合并门禁）**: 启动两个并行子 Agent 在独立 `git worktree` 中修改代码，展示 Merge Gate 拦截未通过单元测试的分支并自动回滚，合并通过测试的分支。
   - **场景四（实时双工打断与离线回放）**: 启动一个 5 步长任务，在第 3 步执行期间注入高优先级打断指令，展示进程组强杀、Checkpoint 回滚重规划；最后调用 `TrajectoryReplayer` 生成本次运行的 Trace 摘要与成本报告。

要求：
- 所有演示步骤无需人工手动敲命令干预，全自动顺序执行并打印清晰的断言验证结果（PASS/FAIL），确保可直接用于录制无剪辑技术演示视频。
```

---

## 附录 B：文件清单与责任边界

| 路径 | 责任 | 不做什么 |
|---|---|---|
| `workspace/models.py` | Pydantic 模型、枚举、错误码 | 不访问 Docker/Git |
| `workspace/sandbox.py` | Docker 生命周期、exec、回收 | 不做 Git/合并 |
| `workspace/snapshot.py` | Git shadow repo、checkpoint、rollback、diff | 不创建容器 |
| `workspace/swarm_merge.py` | worktree、merge、冲突、校验回滚 | 不实现 Runtime 循环 |
| `workspace/sync_server.py` | WebSocket、原子写、反向推送 | 不执行 Agent |
| `workspace/engine.py` | workspace-engine HTTP API、准入/配额 | 不承载 LLM |
| `runtime/engine.py` | 状态机、执行循环、恢复 | 不直接操作 Docker |
| `runtime/state_store.py` | 事件/快照/幂等持久化 | 不含业务判断 |
| `runtime/barge_in.py` | 打断队列、意图路由、取消/回滚 | 不实现规划 |
| `runtime/governance.py` | 预算、熔断、上下文压缩 | 不调用工具 |
| `eval/recorder.py` | Trace 落盘、脱敏 | 不阻塞主流程 |
| `eval/replayer.py` | Mock/Live 回放 | 不修改历史 Trace |
| `eval/regression.py` | 基线与候选对比、报告 | 不训练模型 |
| `cmd/edge-daemon/*` | 监听、WAL、同步、对账 | 不执行 Agent 工具 |
| `tests/chaos/*` | 一键演示、断言、产物 | 不替代单元测试 |
| `tests/chaos/toxiproxy-init.sh` | 等待依赖并幂等创建 `sync` 代理 | 不参与业务断言 |

---

## 附录 C：关键验收证据清单

Phase 5 完成后，仓库必须能提供以下证据（用于演示/面试）：

1. `tests/chaos/artifacts/<ts>/` 下 4 个场景的 PASS 日志与 Rich 截图。
2. 一段完整 Trace：包含 LLM、Tool、State、Sync、Interrupt、Merge 六类 Span。
3. 一份 Workspace Diff：两个 checkpoint 之间的 unified diff。
4. 一份冲突证据：`<file>.local.conflict` 与冲突记录 JSON。
5. 一份回归报告：baseline vs candidate 的 Markdown 表格。
6. `docs/architecture.md` 中 5 张 Mermaid 图与实际数据流一致。
7. `HARNESS_ENABLED=false` 时 EdgePilot 原有测试全绿的记录；`true` 时 Harness 集成测试全绿。
8. 每个 Phase 的红→绿终端摘要，以及 `pytest`/`go test` 连续运行 3 次结果一致的记录。
