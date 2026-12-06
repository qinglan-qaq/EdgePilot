# OmniHarness Phase 5 混沌验收（四场景）

本目录承载 spec §10.4–§10.5 的真实集成演示：`docker-compose.showcase.yml` 拉起
control plane、workspace-engine、mock-LLM、Toxiproxy 与 Go edge-daemon，
`e2e_showcase.py` 在 180 秒内跑完四个场景并以退出码表达结论。

> 结论只来自真实链路。任何场景不满足断言即 FAIL，禁止把环境缺失写成 PASS；
> 无法运行 Docker 时报告 BLOCKED 并附诊断输出。

## 前置条件

- Docker Desktop / Docker Engine + Compose v2，能构建本地镜像。
- Python 3.11（仓库开发环境 `F:/Anaconda_env/edgepilot/python.exe`）。
  `rich` 可选；缺失时自动退化为纯文本 Panel/表格。
- 端口空闲：`8100`（control）、`8101`（engine）、`8102`（mock-LLM）、
  `8474`/`8666`（Toxiproxy）、可选 `5173`（web profile）、`8888`（egress profile）。
- 仅使用本机回环地址；不访问公网。

所有命令都在 `OmniHarness` 目录执行。

## 命令

```bash
# 1) 契约测试（不需要 Docker）
python -m pytest tests/chaos -q

# 2) 启动展示栈（先清掉仍在挂载 workspace_data 的旧沙箱，再 down -v + 构建）
docker ps -aq --filter label=omniharness.workspace_id | xargs -r docker rm -f
docker compose -f tests/chaos/docker-compose.showcase.yml down -v
docker compose -f tests/chaos/docker-compose.showcase.yml up -d --build --wait

# 3) 四场景验收（成功条件：4/4 PASS、退出码 0、总耗时 ≤ 180s）
python tests/chaos/e2e_showcase.py

# 4) 清理（-v 会删除 workspace_data/local_data/state/edge/harness_meta）
docker ps -aq --filter label=omniharness.workspace_id | xargs -r docker rm -f
docker compose -f tests/chaos/docker-compose.showcase.yml down -v
```

`workspace_data` 是固定命名卷，引擎创建的沙箱不归 Compose 管理；只要还有沙箱
容器挂载它，`down -v` 就不会真正删除该卷，下一次运行会看到旧的
`.harness_worktrees`/agent 分支。因此清理时必须先删除带
`omniharness.workspace_id` 标签的沙箱容器，再执行 `down -v`。

`down -v` 是破坏性操作：删除 `workspace_data` 命名卷、边缘本地数据、同步
SQLite 索引、控制面状态与引擎私有 Git 元数据。需要保留现场时用
`down`（不带 `-v`）；但下一次跑四场景前仍应完成上面的沙箱清理 + `down -v`，
避免 `demo-ws` 的旧 agent 分支/工作树与 checkpoint 序号影响断言。

## 场景

| # | 场景 | 真实通道 | 关键断言 | 产物（`artifacts/<ts>/`） |
|---|---|---|---|---|
| 1 | `sync` | edge-daemon → WebSocket → Toxiproxy → control sync gateway → engine `files/batch` | 写入本地 `app/main.py` 到云端可见 ≤ `HARNESS_SYNC_BUDGET_MS`（默认 500ms）；运行期 control trace 树出现 `SYNC_EVENT`，且 span input 的 path 匹配 | `sync/latency.json`、`sync/trace-*.json`、`sync/spans-*.jsonl` |
| 2 | `offline_conflict` | 禁用 Toxiproxy 1s 以上，双端改同一文件后重连并 `notify_cloud_change` | 云端 `CLOUD`、边缘 `app/main.py=CLOUD`、`app/main.py.local.conflict=LOCAL`；`/internal/conflicts/demo-ws` 有未解决记录；edge-daemon 容器仍运行 | `offline_conflict/cloud-app-main.py`、`local-app-main.py`、`.local.conflict`、`conflicts.json` |
| 3 | `swarm_gate` | engine swarm agents + 每 agent 沙箱工作树 + merge gate（沙箱内 `python -m pytest`） | A `merged`；B `verification_failed` 且目标 HEAD 不变；C `conflict` 且 `conflict_blocks` 非空、HEAD 不变 | `swarm_gate/merges.json`、`module-after-merge.py` |
| 4 | `interrupt_replay` | control interrupt（`REWIND_AND_BRANCH`）→ engine 回滚/建 `rewind/<run_id>/1` 分支 → replay `DETERMINISTIC_MOCK` | 第 3 步 `sleep 5` 在途时打断；响应 `applied/rewind_and_branch`；`sleep 5` 进程消失；INTERRUPT span 的 `workspace_commit` 等于 `call-mock-step-2` checkpoint；run `COMPLETED`；replay `status=ok/final_state=COMPLETED` | `interrupt_replay/interrupt.json`、`trace-*.json`、`spans-*.jsonl` |

场景 3 会写入 `module.py` 与 `tests/fixture/test_module.py`，创建 `swarm-base`
checkpoint，并在 `agent-a/b/c` 工作树中写不同实现；场景 4 复用 mock LLM 的
确定性五步脚本（第 3 步 `sleep 5` 是打断窗口）。

## 端点、端口与开发令牌

| 服务 | 地址 | 令牌（默认） | 用途 |
|---|---|---|---|
| harness-control | `http://127.0.0.1:8100` | `HARNESS_CONTROL_TOKEN=dev-control-token` | runs/trace/checkpoint/interrupt/replay |
| workspace-engine | `http://127.0.0.1:8101` | `HARNESS_ENGINE_TOKEN=dev-token` | head/checkpoints/files/swarm/sandboxes |
| sync internal API | 同 control，`/internal/*` | `HARNESS_SYNC_TOKEN=dev-sync-token` | `notify_cloud_change`、`conflicts` |
| mock-LLM | `http://127.0.0.1:8102` | 无 | `/health`、确定性 OpenAI 兼容脚本 |
| Toxiproxy API | `http://127.0.0.1:8474` | 无 | `POST /proxies/sync {"enabled":...}` |

这些默认值只用于本地展示栈；生产部署必须覆盖。

## 产物布局

```
OmniHarness/tests/chaos/artifacts/          # .gitignore 忽略
├── traces/<trace_id>/                     # control 挂载的 Trace 根
└── <timestamp>/
    ├── results.json                       # 四场景汇总
    ├── sync/…
    ├── offline_conflict/…
    ├── swarm_gate/…
    └── interrupt_replay/…
```

`artifacts/traces` 是 compose 里 `./artifacts:/data/artifacts` 的挂载点，
`HARNESS_TRACE_ROOT=/data/artifacts/traces`。e2e 场景 1/4 会复制当时的
`trace-<run_id>.json` 与 `spans-*.jsonl` 到对应场景目录。

## 故障排查

- **`docker-proxy` 容器名冲突**：上一次异常退出可能留下同名容器。
  `docker compose -f tests/chaos/docker-compose.showcase.yml down --remove-orphans`
  后仍冲突时 `docker rm -f omniharness-showcase-docker-proxy-1`，再 `up`。
- **沙箱命令 exit 255 / 每次 exec 约 10–20s**：Windows 检出可能把
  `workspace/assets/harness-exec` 落成 CRLF；`Dockerfile.workspace` 已用
  `sed` 归一化。若仍是旧镜像，重建 `sandbox-image` 与 `workspace-engine`。
- **`stdout`/`stderr` 丢失、exec 极慢**：展示栈的 `docker-proxy` 是透明
  TCP→unix-socket 转发器。HAProxy 类 HTTP 代理会重新分块被 hijack 的
  `exec_start` 流，使 docker-py 读到 HTTP chunk 而不是 Docker frame。该修复由
  `test_compose_contract.py` 守护；不要换回 HTTP 代理而不改引擎读取方式。
- **`SYNC_EVENT` 不出现**：该 span 只在同步 apply 时该 workspace 有“打开”的 run
  才记录。确认 run 仍处于 `EXECUTING_TOOL`（第 3 步 `sleep 5` 窗口），并确认
  control 的 `/data/artifacts` 挂载存在。
- **同步时延超标**：默认预算 500ms；冷启动或机器负载高时可用
  `HARNESS_SYNC_BUDGET_MS=800` 覆盖，但报告需注明实际预算，不能静默放宽。
  若在长工具（如 `sleep 5`）期间出现 `workspace_busy`，说明 engine 的 workspace
  租约退化成了全互斥；`exec` 与 `files/batch` 必须是共享读者，checkpoint/
  rollback/merge 才是独占写者。
- **Toxiproxy 残留 disabled**：场景 2 的 `finally` 会重新启用；若进程被强杀，
  手动 `curl -X POST -H 'Content-Type: application/json' -d '{"enabled":true}' http://127.0.0.1:8474/proxies/sync`。
- **`branch_exists` / `worktree_exists`（swarm）**：说明未 `down -v`，残留了
  `agent/a|b|c` 分支或工作树；销毁卷后重跑。
- **场景 4 找不到 `call-mock-step-2` checkpoint**：checkpoint 记录在引擎私有
  元数据 `/data/harness_meta/demo-ws/checkpoints.jsonl`（容器内只读查看），
  不在公开 `/data/workspaces` 的 `.git` 中。
- **Windows 上 `git -C /data/workspaces/demo-ws branch` 失败**：工作区本身不是
  Git 仓库；引擎使用私有 shadow repo。只读断言应使用
  `git --git-dir=/data/harness_meta/demo-ws --work-tree=/data/workspaces/demo-ws branch`。

## 边界

- 场景 1/2 的边缘写只通过 `docker compose exec -T edge-daemon` 写
  `/data/local`；云端写只通过 engine `files/batch`；断言侧只读。
- 场景 3 的 agent 工作树写入使用 engine 调度的沙箱；不在宿主机直接写命名卷。
- 场景 4 的 replay 会按 Trace 的 `initial_commit` 回滚真实 `demo-ws`，结束后
  `down -v` 清理。不要在需要保留的工作区上运行。
