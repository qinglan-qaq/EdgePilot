# OmniHarness P1–P5 Critical 修复实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 按已冻结的止血 spec 修复 P1–P5 的 Critical 与演示失真项，使系统可运行、可解释、可证明。

**Architecture:** 按 spec 的 Batch 1–4 顺序执行。每批一个小任务集：先写失败复现测试，再最小实现，跑该批门禁与全量相关测试，独立提交并推送。子代理只改任务列出的文件；若真实签名与 spec 不符，按仓库符号实现并在 commit body 记一行偏差。

**Tech Stack:** Python 3.11、FastAPI、Pydantic v2、pytest、Go 1.22、bbolt、Vue 3、Vitest、Docker Compose。

**Spec:** `docs/specs/2026-12-07-omniharness-p1-p5-critical-repair-spec.md`

## Global Constraints

- 分支：`fix/p1-p5-critical`；基线 `main` @ `df796ac`。
- 禁止新增前端页面、Tab、图表或动画。
- 禁止删掉既有失败复现测试与提交边界；只修正会返工的契约与顺序。
- 禁止把未实现能力写成 DONE；PostgresStateStore、Go 端 unified diff、SANDBOX_LIVE 统一 PARTIAL。
- 只改任务列出的文件与直接相关测试/文档。
- 每批先 red 后 green，跑完整命令并贴输出。
- 每批独立 commit，并推送；网络解析参数由开发者本地 git config 提供，不写死 IP。
- 默认 pytest 排除 `-m docker`，Docker 门禁单独跑。
- 不修改系统 hosts。

## 文件结构

| 文件/目录 | 责任 |
|---|---|
| `OmniHarness/eval/replayer.py` | Mock 只读 replay workspace 与硬保护 |
| `OmniHarness/harness_control/production.py` | Mock/Live replayer 装配边界 |
| `OmniHarness/workspace/sandbox.py` | cwd 校验、allowlist 降级、cancel 强杀协同 |
| `OmniHarness/workspace/engine.py` | token fail-closed、workspace 语义声明 |
| `OmniHarness/workspace/snapshot.py` | rollback ledger 一致性 |
| `OmniHarness/runtime/engine.py` | cancel、reservation、crash unresolved、RunView |
| `OmniHarness/runtime/governance.py` | reservation 集合单一真相源 |
| `OmniHarness/cmd/edge-daemon/transport/transport.go` | context-aware Send/OnMessage |
| `OmniHarness/cmd/edge-daemon/syncloop/loop.go` | 读失败/入站失败 tombstone、pending 合并 |
| `OmniHarness/cmd/edge-daemon/store/store.go` | blockedTombstones 持久化（如 store 接口需要） |
| `OmniHarness/cmd/edge-daemon/main.go` | OnMessage ctx 接线 |
| `OmniHarness/harness_control/service.py` | Replay 拒绝 Live、RunView 投影 |
| `backend/app/harness/tools.py` | tenant-scoped gate key |
| `backend/app/services/harness_service.py` | 列表分页/去掉 N+1 |
| `backend/app/repositories/harness_repo.py` | list limit |
| `backend/app/api/v1/harness.py` | `limit` query |
| `web/src/views/HarnessInspector.vue` | 隐藏 Live option |
| `docs/specs/...critical-repair-spec.md` | 状态/矩阵/证据更新 |
| `docs/plans/2026-12-0*-omniharness-*.md` | 勾选与实跑记录 |

---

## Task 1: Batch 1A — Mock 回放只读隔离 + cwd 逃逸

**Files:**
- Modify: `OmniHarness/eval/replayer.py`
- Modify: `OmniHarness/harness_control/production.py`
- Modify: `OmniHarness/workspace/sandbox.py`
- Test: `OmniHarness/tests/eval/test_replayer_mock.py`
- Test: `OmniHarness/tests/workspace/test_sandbox.py`

**Interfaces:**
- Produces: `_ReadOnlyReplayWorkspace(initial_commit)`，方法 `init/current_head/create_checkpoint/rollback_to_step/rollback_to/create_branch/has_checkpoint`，类属性 `mutates_workspace=False`。
- Produces: `_ReadOnlyReplayWorkspace.rollback_to(target)` 仅接受 `initial_commit`，否则 `HarnessError("replay_workspace_not_isolated")`。
- Consumes: `TrajectoryReplayer.replay` 现有 mock 路径。

- [ ] **Step 1: 写失败测试**

在 `test_replayer_mock.py` 增加 `test_mock_replay_does_not_mutate_live_workspace`：真实临时 snapshotter + 未提交 `dirty.txt`，执行 Mock replay，断言 HEAD/文件不变；断言 `rollback_to("other-commit")` 抛 typed error。

在 `test_sandbox.py` 增加 `test_rejects_dotdot_and_prefix_sibling_cwd`，参数化 `{root}/ws1/../ws2` 与 `{root}/ws10`，调用 `manager.exec_command(..., cwd=...)`，断言 `path_escape`。

- [ ] **Step 2: 运行并确认失败**

Run:
```bash
cd OmniHarness && python -m pytest tests/eval/test_replayer_mock.py::test_mock_replay_does_not_mutate_live_workspace tests/workspace/test_sandbox.py::test_rejects_dotdot_and_prefix_sibling_cwd -q
```
Expected: FAIL（当前 mock 会 rollback；cwd `..` 未被拒绝）。

- [ ] **Step 3: 最小实现**

- `_replay_mock` 使用 `_ReadOnlyReplayWorkspace(manifest.initial_commit)`，不调用 `snapshotter_factory`。
- 只读适配器不持有真实 snapshotter；`rollback_to_step` no-op；`rollback_to` 校验 target。
- `production._build_replayer` Mock 路径不注入真实 snapshotter（Live 保持现状）。
- `_validate_exec_cwd`：拒绝 `..`；root/raw_cwd 都 `resolve(strict=False)`；`is_relative_to` 判断。

- [ ] **Step 4: 运行通过**

Run 同 Step 2；Expected: PASS。再跑：
```bash
cd OmniHarness && python -m pytest tests/eval/test_replayer_mock.py tests/workspace/test_sandbox.py -q
```

- [ ] **Step 5: Commit**

```bash
git add OmniHarness/eval/replayer.py OmniHarness/harness_control/production.py OmniHarness/workspace/sandbox.py OmniHarness/tests/eval/test_replayer_mock.py OmniHarness/tests/workspace/test_sandbox.py
git commit -m "fix(p1): isolate mock replay and reject cwd escape"
```

---

## Task 2: Batch 1B — token fail-closed + tenant gate

**Files:**
- Modify: `OmniHarness/workspace/engine.py`
- Modify: `backend/app/harness/tools.py`
- Test: `OmniHarness/tests/workspace/test_engine_api.py`
- Test: `backend/tests/integration/test_harness_tools.py`

**Interfaces:**
- Consumes: `ToolContext.tenant_id: uuid.UUID | None`、`current_tenant_id_or_none()`。
- Produces: gate key `(tenant_key, workspace_id, step_id)`；缺失 tenant 抛 `permission_denied`。

- [ ] **Step 1: 写失败测试**

- `test_engine_requires_token_and_uses_constant_time_compare`：删除 `HARNESS_ENGINE_TOKEN`/`HARNESS_DEV_MODE` 后 reload 抛 `RuntimeError`；恢复 token 后错误 token 401、正确 200。
- `test_gate_state_is_tenant_scoped`：同一 gate，两个 tenant 同 `workspace_id="demo-ws"`/`step_id="tool-1"`；A 阻塞在 checkpoint 后执行，B 必须创建自己的 checkpoint 并成功（`snapshots.created == ["tool-1","tool-1"]`）。

- [ ] **Step 2: 运行并确认失败**

```bash
cd OmniHarness && python -m pytest tests/workspace/test_engine_api.py::test_engine_requires_token_and_uses_constant_time_compare -q
cd backend && HARNESS_ENABLED=false python -m pytest tests/integration/test_harness_tools.py::test_gate_state_is_tenant_scoped -q
```
Expected: FAIL。

- [ ] **Step 3: 最小实现**

- `TOKEN` 无默认值；`HARNESS_DEV_MODE=1` 才允许 dev-token；启动缺失抛 RuntimeError；`hmac.compare_digest`。
- Gate 解析 tenant：`ctx.tenant_id or current_tenant_id_or_none()`；无 tenant fail closed；锁/cache key 三元组。

- [ ] **Step 4: 运行通过**

```bash
cd OmniHarness && python -m pytest tests/workspace/test_engine_api.py -q
cd backend && HARNESS_ENABLED=false python -m pytest tests/integration/test_harness_tools.py -q
```

- [ ] **Step 5: Commit**

```bash
git add OmniHarness/workspace/engine.py backend/app/harness/tools.py OmniHarness/tests/workspace/test_engine_api.py backend/tests/integration/test_harness_tools.py
git commit -m "fix(p1): require engine token and scope tool gate by tenant"
```

---

## Task 3: Batch 2A — Go transport context

**Files:**
- Modify: `OmniHarness/cmd/edge-daemon/transport/transport.go`
- Modify: `OmniHarness/cmd/edge-daemon/syncloop/loop.go`
- Modify: `OmniHarness/cmd/edge-daemon/main.go`
- Test: `OmniHarness/cmd/edge-daemon/transport/*_test.go`
- Test: `OmniHarness/cmd/edge-daemon/syncloop/*_test.go`

**Interfaces:**
- Produces: `Transport.Send(ctx context.Context, msg map[string]any) error`；`OnMessage func(context.Context, map[string]any)`；`Loop.HandleMessage(ctx, msg)`。
- Consumes: `Client.Run(ctx)`；`Loop.Run(ctx)`。

- [ ] **Step 1: 写失败测试**

新增 `TestSendUnblocksOnContextCancelWhenQueueFull`：填满队列，取消 ctx，断言 `serve` 1s 内退出；同步更新所有现有 fake transport 签名。

- [ ] **Step 2: 运行并确认失败**

```bash
cd OmniHarness/cmd/edge-daemon && go test -race ./transport ./syncloop
```
Expected: 编译失败或新测试 FAIL。

- [ ] **Step 3: 最小实现**

- `Send`/`OnMessage`/`readPump`/`HandleMessage` 改 context-aware；`Loop` 保存 `ctx`（默认 Background，`Run(ctx)` 设置）；所有 `Transport.Send` 调用传 ctx；`main.go:109` 接线。

- [ ] **Step 4: 运行通过**

```bash
cd OmniHarness/cmd/edge-daemon && go test -race ./...
```

- [ ] **Step 5: Commit**

```bash
git add OmniHarness/cmd/edge-daemon/transport OmniHarness/cmd/edge-daemon/syncloop OmniHarness/cmd/edge-daemon/main.go
git commit -m "fix(sync): make transport send and callbacks cancellable"
```

---

## Task 4: Batch 2B — tombstone 持久化 + pending 合并

**Files:**
- Modify: `OmniHarness/cmd/edge-daemon/syncloop/loop.go`
- Modify: `OmniHarness/cmd/edge-daemon/store/store.go`（如 blockedTombstones 需要 bbolt API）
- Test: `OmniHarness/cmd/edge-daemon/syncloop/*_test.go`
- Test: `OmniHarness/cmd/edge-daemon/store/*_test.go`

**Interfaces:**
- Consumes: `Store.Pending()`、`Store.DropEvent()`、`Store.GetFile()`。
- Produces: bbolt `blockedTombstones` 读写；`BuildManifest` 跳过 readError/blocked path。

- [ ] **Step 1: 写失败测试**

- `TestReadErrorDoesNotDelete`：模拟 permission/I/O 读错误，断言无 DELETE。
- `TestInboundWriteFailureDoesNotDelete`：入站写失败，断言无 DELETE。
- `TestBlockedTombstoneSurvivesRestart`：失败→重建 Loop→BuildManifest，仍无 DELETE。
- `TestSamePathPendingEventsMergeBeforeSend`：H1/H2 连续，断言发送前只剩最新，H2 base 不是 H1。
- `TestPermanentConflictDropsSupersededPending`。

- [ ] **Step 2: 运行并确认失败**

```bash
cd OmniHarness/cmd/edge-daemon && go test -race ./syncloop ./store
```

- [ ] **Step 3: 最小实现**

- `BuildManifest` 区分 `os.IsNotExist` 与其他读错误；错误 path 保留 last synced hash，不生成 tombstone。
- 入站写失败恢复 backup，bbolt 置 blocked；成功写入即清除。
- `sendPath` 只用 `LastSyncedSHA256`；合并同路径 pending 到最新；永久冲突 DropEvent 旧 pending。

- [ ] **Step 4: 运行通过**

```bash
cd OmniHarness/cmd/edge-daemon && go test -race ./...
```

- [ ] **Step 5: Commit**

```bash
git add OmniHarness/cmd/edge-daemon/syncloop OmniHarness/cmd/edge-daemon/store
git commit -m "fix(sync): persist tombstone blocks and merge pending paths"
```

---

## Task 5: Batch 3A — cancel 顺序 + reservation 集合

**Files:**
- Modify: `OmniHarness/runtime/engine.py`
- Modify: `OmniHarness/runtime/governance.py`
- Test: `OmniHarness/tests/runtime/test_pause_resume_cancel.py`
- Test: `OmniHarness/tests/runtime/test_barge_in.py`

**Interfaces:**
- Produces: `cancel()` 顺序：标记 → `child.cancel()` → kill pgid → 短超时 await → 终态；超时告警；`finally` 释放 run lock。
- Produces: reservation 唯一 id 集合；`BudgetGuard.release_llm(run_id, reservation_id)`（或等价按 id 删除）；`reserved_tokens` 由集合原子维护；延迟重复释放幂等。

- [ ] **Step 1: 写失败测试**

- `test_cancel_awaits_active_child_before_terminal`：child 阻塞在假沙箱 exec；断言 cancel ≤1s 返回、强杀先于 await 完成。
- `test_five_llm_interrupts_do_not_leak_reservations`：5 次打断，reserved_tokens=0、集合空；延迟 `_record_llm_response` 重复释放无负数。
- `test_cancel_releases_run_lock_when_child_times_out`：child 不退出，cancel 返回后第二操作可获取锁。

- [ ] **Step 2: 运行并确认失败**

```bash
cd OmniHarness && python -m pytest tests/runtime/test_pause_resume_cancel.py::test_cancel_awaits_active_child_before_terminal tests/runtime/test_barge_in.py::test_five_llm_interrupts_do_not_leak_reservations -q
```

- [ ] **Step 3: 最小实现**

- `cancel` 按固定顺序；超时记录 warning；`finally` 释放 `_lock_for(run_id)`。
- 删除 bool/整数双轨；`_check_llm` 生成 reservation_id 入集合；`release_llm` 按 id；`_record_llm_response` 按 id 删除，缺失即幂等；`reserved_tokens` 由集合原子增减。
- `cancel_current_task` 在 LLM 时释放对应 id。

- [ ] **Step 4: 运行通过**

```bash
cd OmniHarness && python -m pytest tests/runtime -q
```

- [ ] **Step 5: Commit**

```bash
git add OmniHarness/runtime/engine.py OmniHarness/runtime/governance.py OmniHarness/tests/runtime
git commit -m "fix(runtime): cancel child safely and track reservations by id"
```

---

## Task 6: Batch 3B — crash unresolved + WAITING_APPROVAL 出口 + 同路径声明

**Files:**
- Modify: `OmniHarness/runtime/engine.py`
- Modify: `OmniHarness/workspace/engine.py`
- Modify: `OmniHarness/tests/chaos/README.md` 或 `OmniHarness/workspace/README.md`
- Test: `OmniHarness/tests/runtime/test_crash_resume.py`
- Test: `OmniHarness/tests/workspace/test_engine_api.py`（文档断言）

**Interfaces:**
- Produces: `unresolved_tool_ids`；synthetic stale `TOOL_RESULT`；`resume(retry|skip)` 分支；`TOOL_RETRY_CONSUMED` 持久化事件。
- Consumes: `_replay_state`、`_normalise_tool_calls`、`resume`。

- [ ] **Step 1: 写失败测试**

- `test_crash_mid_tool_parks_unknown_instead_of_reissuing`：崩溃 mid-tool → resume 停 WAITING_APPROVAL，工具未执行；`resume(skip)` 能走出，执行计数 0。
- `test_retry_consumption_survives_second_crash`：retry 一次后崩溃，第二次 resume 不得再次放行；断言 `TOOL_RETRY_CONSUMED` 事件存在。
- 文档断言：README/engine 注释包含 exec 同路径 last-writer-wins。

- [ ] **Step 2: 运行并确认失败**

```bash
cd OmniHarness && python -m pytest tests/runtime/test_crash_resume.py::test_crash_mid_tool_parks_unknown_instead_of_reissuing -q
```

- [ ] **Step 3: 最小实现**

- `_replay_state` 记录 unresolved；写 stale synthetic result；`_normalise` 标记 blocked，不改写 `#1`。
- 遇 blocked 转 WAITING_APPROVAL；`resume(skip)` 使用 stale result 继续；`resume(retry)` 写 `TOOL_RETRY_CONSUMED` 后仅放行一次。
- `workspace/engine.py`/README 明确 last-writer-wins，不承诺 conflict。

- [ ] **Step 4: 运行通过**

```bash
cd OmniHarness && python -m pytest tests/runtime -q
```

- [ ] **Step 5: Commit**

```bash
git add OmniHarness/runtime/engine.py OmniHarness/workspace/engine.py OmniHarness/tests/runtime OmniHarness/tests/workspace/test_engine_api.py
git commit -m "fix(runtime): park unresolved crash tool and document exec write semantics"
```

---

## Task 7: Batch 4A — 网络降级、Live 隐藏、RunView、rollback、列表分页

**Files:**
- Modify: `OmniHarness/workspace/sandbox.py`
- Modify: `OmniHarness/workspace/snapshot.py`
- Modify: `OmniHarness/runtime/engine.py`
- Modify: `OmniHarness/harness_control/service.py`
- Modify: `backend/app/harness/tools.py`（P5-R1 文档/注册缺口标注，无新功能）
- Modify: `backend/app/services/harness_service.py`
- Modify: `backend/app/repositories/harness_repo.py`
- Modify: `backend/app/api/v1/harness.py`
- Modify: `web/src/views/HarnessInspector.vue`
- Test: `OmniHarness/tests/workspace/test_sandbox.py`
- Test: `OmniHarness/tests/workspace/test_snapshot.py`
- Test: `OmniHarness/tests/harness_control/test_run_api.py`
- Test: `backend/tests/integration/test_harness_api.py`
- Test: `web/tests/test_harness_inspector.spec.ts`

**Interfaces:**
- Consumes: `HarnessRuntime` 现有 `_runs` 字段；`BudgetGuard` snapshot。
- Produces: `HarnessRuntime.view(run_id)` -> `{current_step_id,budget,workspace_commit}`；`HarnessService.list(limit)` 只读本地；`GET /runs?limit`；`allowlist_proxy` `not_implemented`。

- [ ] **Step 1: 写失败测试**

- `test_allowlist_proxy_is_not_implemented`。
- `test_second_rewind_uses_latest_generation`。
- `test_run_view_projects_step_budget_and_commit`。
- `test_list_runs_is_paginated_without_control_n_plus_one`：25 行→20，client 调用 0，limit>100 422。
- 前端 `test_live_replay_option_is_hidden`。

- [ ] **Step 2: 运行并确认失败**

```bash
cd OmniHarness && python -m pytest tests/workspace/test_sandbox.py::test_allowlist_proxy_is_not_implemented tests/workspace/test_snapshot.py::test_second_rewind_uses_latest_generation tests/harness_control/test_run_api.py::test_run_view_projects_step_budget_and_commit -q
cd backend && HARNESS_ENABLED=false python -m pytest tests/integration/test_harness_api.py::test_list_runs_is_paginated_without_control_n_plus_one -q
cd web && npm test -- --run tests/test_harness_inspector.spec.ts
```

- [ ] **Step 3: 最小实现**

- `sandbox.create` 对 `allowlist_proxy` 抛 `not_implemented`；默认 none。
- `rollback_to_step` 用 `_ledger_last()`。
- runtime 维护 `current_step_id`；`view()` 返回三步投影；service `_view` 使用。
- 列表 `limit`（默认 20，上限 100），只读本地投影；详情 GET 走控制面。
- Inspector 删除 Live option；service.replay 对 SANDBOX_LIVE 返回 typed not_implemented。
- P5-R1 缺口写入代码注释/README（register_harness_tools 无生产调用者），不新增自动注册。

- [ ] **Step 4: 运行通过**

```bash
cd OmniHarness && python -m pytest tests/workspace tests/harness_control -q
cd backend && HARNESS_ENABLED=false python -m pytest tests/integration/test_harness_api.py -q
cd web && npm test -- --run
```

- [ ] **Step 5: Commit**

```bash
git add OmniHarness/workspace/sandbox.py OmniHarness/workspace/snapshot.py OmniHarness/runtime/engine.py OmniHarness/harness_control/service.py backend/app/harness/tools.py backend/app/services/harness_service.py backend/app/repositories/harness_repo.py backend/app/api/v1/harness.py web/src/views/HarnessInspector.vue
git commit -m "fix(p5): honest replay/status projection and paginated lists"
```

---

## Task 8: Batch 4B — 文档/矩阵/证据收口 + 最终门禁

**Files:**
- Modify: `docs/specs/2026-12-04-omniharness-design.md`
- Modify: `docs/plans/2026-12-04-omniharness-p1-workspace-plan.md`
- Modify: `docs/plans/2026-12-04-omniharness-p2-sync-plan.md`
- Modify: `docs/plans/2026-12-04-omniharness-p3-runtime-plan.md`
- Modify: `docs/plans/2026-12-04-omniharness-p4-eval-plan.md`
- Modify: `docs/plans/2026-12-05-omniharness-p5-integration-plan.md`
- Create: `OmniHarness/tests/chaos/artifacts/summary.json`（脱敏、纳入版本管理）
- Test: 文档/门禁命令

**Interfaces:**
- Consumes: Batch 1–4 代码与测试结果。
- Produces: 真实 DONE/PARTIAL 矩阵、计划勾选、summary.json。

- [ ] **Step 1: 更新文档**

- P1-R2、P2-R3、P3-R1、P4-R5、P5-R1、P5-R2 标 PARTIAL 并写缺口。
- 计划勾选与实际命令；记录 `-m 'not docker'` 范围。
- §10.5 场景 4 改为旧进程身份。
- summary.json 记录场景名、耗时、校验断言、回放前后 HEAD；原始日志仍 gitignore。

- [ ] **Step 2: 最终全量门禁**

```bash
cd OmniHarness && python -m pytest -q
cd OmniHarness/cmd/edge-daemon && go test -race ./...
cd backend && HARNESS_ENABLED=false python -m pytest -q
cd backend && HARNESS_ENABLED=true python -m pytest tests/integration/test_harness_tools.py tests/integration/test_harness_api.py -q
cd OmniHarness && python -m pytest -m docker tests/workspace/test_sandbox_docker.py -q
cd web && npm test -- --run
docker compose -f OmniHarness/tests/chaos/docker-compose.showcase.yml config -q
```

- [ ] **Step 3: Commit**

```bash
git add docs OmniHarness/tests/chaos/artifacts/summary.json
git commit -m "docs(p5): align completion matrix and tracked e2e summary"
```

---

## Self-Review

- [ ] Spec §4 Batch 1–4 均有对应 Task 1–8。
- [ ] 每条失败复现测试有名有文件。
- [ ] 所有 typed error/名称一致：`replay_workspace_not_isolated`、`not_implemented`、`TOOL_RETRY_CONSUMED`、`blockedTombstones`。
- [ ] 没有 TBD/TODO/“类似 Task N”。
- [ ] Batch 2 最终全量补跑 `go test -race ./...`。
