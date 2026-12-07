# OmniHarness P1–P5 Critical 修复规格（发布止血）

- 日期：2026-12-07
- 分支：`fix/p1-p5-critical`
- 基线：`main` @ `df796ac`（P1–P5 已合并）
- 目标：按发布止血标准修复合并前 Critical 与演示失真项，让系统可运行、可解释、可证明。

## 1. 背景

P1–P5 已合并并推送，但复审发现 14 项 Critical，集中在：

- Mock 回放会重置真实租户工作区；
- `SANDBOX_LIVE` 在生产控制面不可用；
- P1 沙箱存在代理绕过、cwd 逃逸、默认 token；
- P2 同步存在 shutdown 死锁、pending base 循环、读失败/入站失败误删云端；
- P3 存在 crash-mid-tool 重复副作用、cancel 不取消 child、LLM 预留泄漏；
- `files/batch` 与 exec 同路径 last-writer-wins 未声明；
- P5 工具门禁跨租户共享状态。

本次只做止血与诚实降级，不堆新功能。

## 2. 目标与非目标

### 目标

1. 消除数据丢失/安全 Critical（Batch 1、Batch 2）。
2. 让 runtime 的取消、预算、崩溃恢复可控（Batch 3）。
3. 把未实现能力从 DONE 降为 PARTIAL，并隐藏未接线入口（Batch 4）。
4. 每批有失败复现测试、完整门禁输出、独立提交与推送。

### 非目标

- 不实现 engine workspace clone/临时副本。
- 不实现真正的网络 allowlist 隔离；MVP 只允许 `network=none`。
- 不修复 `SANDBOX_LIVE` 回放；只隐藏入口并标 PARTIAL。
- 不实现 PostgresStateStore、Go unified diff。
- 不新增前端页面、Tab、图表或动画。
- 不重构无关模块或清理历史债务。

## 3. 关键决策

| # | 决策 |
|---|---|
| D1 | Mock 回放使用只读 `_ReadOnlyReplayWorkspace`，不触碰真实 `EngineWorkspace`；不新增 clone API |
| D2 | `allowlist_proxy` 在 sandbox 创建时返回 `not_implemented`；P1-R2 降 PARTIAL |
| D3 | `SANDBOX_LIVE` 前端隐藏、控制面返回 typed `not_implemented`；P4-R5/P5-R1/P5-R2 标 PARTIAL |
| D4 | Go `Transport.Send`/`OnMessage` 改为 context-aware；唯一额外接线是 `main.go:109` |
| D5 | 崩溃中未完成 `TOOL_REQUEST` 进入 `WAITING_APPROVAL`/`interrupted_unknown`，禁止自动改 step_id 重发非幂等工具 |
| D6 | `GET /api/v1/harness/runs` 列表只返回本地已存的最后已知 `workspace_commit`（允许为空），不查控制面；仅单条 `GET /api/v1/harness/runs/{id}` 现查控制面 RunView。`limit` 默认 20、上限 100 |
| D7 | `files/batch` 不实现跨进程 per-path CAS；文档声明 exec 同路径 last-writer-wins |
| D8 | 网络解析参数放开发者本地 git config，不写死进 spec 或仓库脚本；不修改系统 hosts |

## 4. 分批实施

### Batch 1：数据安全与多租户隔离

**提交**：`fix(p1): isolate mock replay and harden engine boundary`

#### 1.1 Mock 回放只读隔离

- `OmniHarness/eval/replayer.py`
  - 新增 `_ReadOnlyReplayWorkspace`：`current_head() -> initial_commit`；`create_checkpoint()` 返回 no-op；`rollback_to_step(step_id)` 不执行写操作。
  - `_replay_mock` 不再调用 `snapshotter_factory` 获取真实 workspace；使用只读适配器。
  - 下游（runtime、replayer）不得读取真实 snapshotter 属性；只读适配器只暴露 `current_head/create_checkpoint/rollback_to_step/rollback_to/create_branch/has_checkpoint/init` 这些 no-op 协议方法。
  - `rollback_to(target)` 在 Mock 模式仅允许 `target == manifest.initial_commit`；任何其他 target 直接抛 `HarnessError("replay_workspace_not_isolated")`，禁止静默吞掉。
  - 如显式 mock factory 返回 `mutates_workspace=True`，同样抛 `HarnessError("replay_workspace_not_isolated")`。
- `OmniHarness/harness_control/production.py`
  - Mock 路径不注入真实 snapshotter；Live 路径保持现状但由 Batch 4 禁用。

**测试**：`tests/eval/test_replayer_mock.py::test_mock_replay_does_not_mutate_live_workspace`
- 用真实临时 `WorkspaceSnapshotter` 建 HEAD，写入未提交文件；执行 Mock 回放；断言 HEAD 与文件字节不变。
- 另断言 `_ReadOnlyReplayWorkspace.rollback_to("other-commit")` 抛 `replay_workspace_not_isolated`。

#### 1.2 cwd 路径逃逸

- `OmniHarness/workspace/sandbox.py::_validate_exec_cwd`
  - 先拒绝含 `..` 的路径段；
  - root 与 raw_cwd 都调用 `resolve(strict=False)`（避免 macOS/Linux 临时目录别名误判）；
  - 用 `Path.is_relative_to()` 校验 workspace root/worktree root；
  - 禁止字符串前缀匹配（防 ws1 匹配 ws10）。

**测试**：`tests/workspace/test_sandbox.py::test_rejects_dotdot_and_prefix_sibling_cwd`

#### 1.3 引擎 token fail-closed

- `OmniHarness/workspace/engine.py`
  - 删除 `dev-token` 默认回退；
  - 未设置 `HARNESS_ENGINE_TOKEN` 时启动失败，除非 `HARNESS_DEV_MODE=1`；
  - `require_token` 使用 `hmac.compare_digest`。

**测试**：`tests/workspace/test_engine_api.py::test_engine_requires_token_and_uses_constant_time_compare`

#### 1.4 工具门禁 tenant key

- `backend/app/harness/tools.py`
  - 从 `ctx.tenant_id` 或 `current_tenant_id_or_none()` 解析 tenant；
  - 缺失 tenant 时 fail closed（`permission_denied`）；
  - lock/checkpoint cache key 改为 `(tenant_key, workspace_id, step_id)`。

**测试**：`backend/tests/integration/test_harness_tools.py::test_gate_state_is_tenant_scoped`

### Batch 2：端云同步止血（Go）

**提交**：`fix(sync): cancellable transport and safe reconciliation`

#### 2.1 Transport context

- `cmd/edge-daemon/transport/transport.go`
  - `Send(ctx, msg)`、`OnMessage func(context.Context, map[string]any)`；
  - 队列满时 select `ctx.Done()`/`done`；
  - `readPump(ctx, conn)` 传递 ctx。
- `cmd/edge-daemon/syncloop/loop.go`
  - `Loop` 保存 `ctx`；`Run(ctx)` 设置；`HandleMessage(ctx,msg)`、`Send(ctx,msg)`；
  - `main.go:109` 同步调整 OnMessage 接线。

**测试**：`go test -race ./transport ./syncloop`；新增队列满 + cancel 1s 退出测试。

#### 2.2 读失败/入站失败禁止删除

- `BuildManifest`：区分 `os.IsNotExist` 与其他读错误；其他错误保留 last synced hash，不生成 tombstone。
- 入站冲突改名后写入失败：恢复 backup，并把 `blockedTombstones[path]` 写入 bbolt（不允许只放内存）；manifest 跳过这些 path。
- `blockedTombstones` 仅在恢复成功或人工确认后清除。

**测试**：`TestReadErrorDoesNotDelete`、`TestInboundWriteFailureDoesNotDelete`、`TestBlockedTombstoneSurvivesRestart`
- 入站写失败 → 关闭并重建 Loop → `BuildManifest`；断言重启后仍不向云端发 DELETE。

#### 2.3 base 仅用已确认版本 + 同路径待发合并

- `sendPath` 删除 pending predecessor 启发，只用 `LastSyncedSHA256`。
- 同一路径在本地队列只保留最新未发版本；发出前合并同路径待发事件，避免 H1 上传后 H2 仍带 `base=H0` 自撞冲突。
- 永久冲突后 `DropEvent` 清理同 path 的旧 pending。

**测试**：`TestPendingPredecessorNeverUsedAsBase`、`TestPermanentConflictDropsSupersededPending`、`TestSamePathPendingEventsMergeBeforeSend`
- 同一路径连续 H1/H2：断言上传前只剩最新版本，且 H2 的 base 不是 H1。

### Batch 3：Runtime 可控性

**提交**：`fix(runtime): cancellable child tasks and durable reservations`

#### 3.1 cancel 取消 child（防自锁顺序）

- `runtime/engine.py::cancel` 固定顺序：
  1. 标记取消（`control.cancel=True`）；
  2. 调用 `child.cancel()`；
  3. **立即发送沙箱进程组强杀**；
  4. 带短超时 `await child`；
  5. 落终态（FAILED/RUN_FINISHED）。
- 禁止“先 await child 再强杀”，避免 child 阻塞在 exec 上导致 cancel 自锁。
- `_call_tracked` 外部取消路径也按“标记 → cancel → 杀 → 短超时 await”处理。

**测试**：`tests/runtime/test_pause_resume_cancel.py::test_cancel_awaits_active_child_before_terminal`
- child 阻塞在假沙箱 `exec_command` 上；
- 断言 `cancel()` 在 1 秒内返回；
- 断言进程组强杀发生在 `await child` 完成之前。

#### 3.2 LLM 预留计数（唯一 reservation_id）

- 弃用整数加减；每次 `_check_llm` 分配唯一 `reservation_id`，存入集合。
- 释放按 `reservation_id` 从集合删除，禁止减到负数。
- 打断先释放；延迟返回的 `_record_llm_response` 再释放同一 id 时必须幂等无副作用。
- 复用 `BudgetGuard.release_llm` 与 reservations list，不改公共 API。

**测试**：`tests/runtime/test_barge_in.py::test_five_llm_interrupts_do_not_leak_reservations`
- 连续 5 次打断；断言 `reserved_tokens` 回到 0、集合为空。
- 模拟延迟返回的 `_record_llm_response` 对已释放 id 再释放，断言不产生负数/额外扣除。

#### 3.3 崩溃中未完成工具 + WAITING_APPROVAL 出口

- `_replay_state` 记录无 TOOL_RESULT 的 TOOL_REQUEST 到 `unresolved_tool_ids`；
- 写 synthetic `TOOL_RESULT`（stale=true, error_code=interrupted_unknown）；
- `_normalise_tool_calls` 对 unresolved id 标记 blocked，不改写 `#1`；
- runtime 遇到 blocked 调用转 `WAITING_APPROVAL`，不执行工具。
- 明确 `WAITING_APPROVAL` 的两条 resume 分支：
  - **retry**：人工显式放行一次，只允许该 step_id 执行一次；
  - **skip**：保留 `stale=true` 的 synthetic `TOOL_RESULT`，继续规划，不执行原工具。

**测试**：`tests/runtime/test_crash_resume.py::test_crash_mid_tool_parks_unknown_instead_of_reissuing`
- 崩溃 mid-tool → resume 停在 WAITING_APPROVAL，工具未执行；
- 紧跟 `resume(skip)`，断言能走出 WAITING_APPROVAL，原工具执行计数仍为 0。
- 另测 `resume(retry)` 只放行一次，第二次不得自动重试。

#### 3.4 同路径语义声明

- `workspace/engine.py`/README 明确 exec 对同步路径 last-writer-wins；
- 不做跨进程 per-path CAS，不伪造 `.local.conflict` 保证。

**测试**：文档断言/README 更新，保留 Batch 1 的 sync-sync 互斥。

### Batch 4：降级诚实化与演示收口

**提交**：`fix(p5): honest projection, pagination and partial status`

#### 4.1 网络白名单降级

- `workspace/sandbox.py`：`allowlist_proxy` 返回 `not_implemented`；默认 `network=none`。
- P1-R2 改 PARTIAL。

#### 4.2 Live 回放隐藏 + P5-R1 降级

- `web/src/views/HarnessInspector.vue` 删除 Live option；
- `harness_control/service.py::replay` 对 `SANDBOX_LIVE` 返回 typed `not_implemented`；
- `register_harness_tools` 仍无生产调用者、默认 registry 不含 `harness.*`；P5-R1、P4-R5、P5-R2 一并标 PARTIAL，并写明缺口。

#### 4.3 RunView 真实投影（列表/详情口径分离）

- `runtime/engine.py` 增加只读 `view(run_id)`，返回 `current_step_id`、`budget`、`workspace_commit`；
- 在 LLM/tool 边界维护 `run["current_step_id"]`；
- `harness_control/service.py::_view` 使用该投影。
- 口径写死：
  - `GET /api/v1/harness/runs` 列表只返回本地已存的最后已知 `workspace_commit`（允许为空），不查控制面；
  - 仅 `GET /api/v1/harness/runs/{id}` 单条详情现查控制面 RunView。

**测试**：`tests/harness_control/test_run_api.py::test_run_view_projects_step_budget_and_commit`

#### 4.4 rollback ledger

- `workspace/snapshot.py::rollback_to_step` 使用 `_ledger_last()`。

**测试**：`tests/workspace/test_snapshot.py::test_second_rewind_uses_latest_generation`

#### 4.5 列表分页

- `HarnessRepo.list(limit)`、`HarnessService.list(limit)`；
- `GET /api/v1/harness/runs?limit=20`，默认 20，上限 100；
- 列表只读本地投影，不逐行 GET/commit。

**测试**：`backend/tests/integration/test_harness_api.py::test_list_runs_is_paginated_without_control_n_plus_one`

#### 4.6 文档/矩阵对齐

- P1-R2、P2-R3、P3-R1、P4-R5、P5-R1、P5-R2 标 PARTIAL，写明缺口；
- 更新 P1–P5 计划勾选与实际命令；
- 记录默认 `-m 'not docker'` 门禁范围；
- §10.5 场景 4 改为旧进程身份断言。
- 原始 E2E 日志继续 gitignore；新增脱敏后的 `summary.json` 纳入版本管理，记录场景名、耗时、校验断言、回放前后 HEAD。

## 5. 验证纪律

每批必须：

1. 先提交失败复现测试并给出 red 输出；
2. 实现最小修复；
3. 运行完整门禁（不只单测片段）；
4. 输出 `git diff --stat`、关键 `file:line`、完整命令输出；
5. 独立 commit，并立即推送该批次。网络解析参数由开发者本地 git config 提供，不在 spec 或仓库脚本中写死 IP：
   ```bash
   git push origin fix/p1-p5-critical
   ```

### 门禁命令

```bash
# Batch 1
cd OmniHarness && pytest tests/eval/test_replayer_mock.py tests/workspace/test_sandbox.py tests/workspace/test_engine_api.py -q
cd backend && pytest tests/integration/test_harness_tools.py -q

# Batch 2
MSYS_NO_PATHCONV=1 docker run --rm -v "$(pwd)/cmd/edge-daemon:/app" -w /app golang:1.22-alpine go test -race ./...

# Batch 3
cd OmniHarness && pytest tests/runtime -q

# Batch 4
cd OmniHarness && pytest tests/workspace tests/harness_control -q
cd backend && pytest tests/integration/test_harness_api.py -q
cd web && npm test -- --run
```

最终全量：

```bash
cd OmniHarness && pytest -q
cd backend && HARNESS_ENABLED=false pytest -q
cd backend && HARNESS_ENABLED=true pytest tests/integration/test_harness_tools.py tests/integration/test_harness_api.py -q
cd OmniHarness && pytest -m docker tests/workspace/test_sandbox_docker.py -q
cd web && npm test -- --run
docker compose -f OmniHarness/tests/chaos/docker-compose.showcase.yml config -q
```

## 6. 退出标准

- Batch 1–4 全部提交并推送。
- 每批新增失败复现测试在修复前 red、修复后 green。
- 不新增前端页面/Tab/图表。
- 未实现能力均标 PARTIAL，不出现新的 DONE 虚报。
- 脱敏后的 `summary.json` 纳入版本管理（场景名、耗时、校验断言、回放前后 HEAD）；原始 E2E 日志继续 gitignore。
- `main` 仍保留已知风险的 Critical 文档；修复分支合并前需再次 review。
