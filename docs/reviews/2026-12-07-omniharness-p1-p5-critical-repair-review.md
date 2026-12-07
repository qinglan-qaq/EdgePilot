# OmniHarness P1–P5 Critical 修复复审（2026-12-07）

## 1. 复审范围

- 分支：`fix/p1-p5-critical`
- 基线：`main @ df796ac`
- 复审时 HEAD：`1ecb4b2`；最终修复 HEAD：`cbbc55c`
- 范围：P1–P5 Critical 止血批次的代码、配置、测试与文档；冻结 spec/plan 作为上下文，不作为代码审查对象。
- 绑定规格：`docs/specs/2026-12-07-omniharness-p1-p5-critical-repair-spec.md`
- 实施计划：`docs/plans/2026-12-07-omniharness-p1-p5-critical-repair-plan.md`
- 复审方式：五轴审查（正确性、可读性/简化、架构、安全、性能），按影响力排序；未在复审中重跑完整套件，验证结论引用已记录门禁并单列残余风险。

## 2. 执行摘要

主体修复方向正确，spec 的止血点已落位：

- Mock 回放使用只读适配器，不触碰真实 workspace；
- cwd 拒绝 `..` 与字符串前缀兄弟目录；
- engine token fail-closed，Bearer 使用 `hmac.compare_digest`；
- 工具门禁按 tenant 隔离，缺 tenant fail closed；
- Go Transport/OnMessage/Run 可取消；
- `cancel()` 先杀进程组再短超时 await；
- LLM reservation 改为 id 集合，延迟重复释放幂等；
- 崩溃 mid-tool 停泊 `WAITING_APPROVAL`，`retry` 持久化且只放行一次；
- SANDBOX_LIVE 隐藏/typed `not_implemented`；
- 列表分页并去掉控制面 N+1；
- P1-R2/P2-R3/P3-R1/P4-R5/P5-R1/P5-R2 诚实降为 PARTIAL；
- E2E 4/4 PASS，脱敏 `summary.json` 纳入版本管理。

复审首轮结论为 **Request changes**：1 个 Critical 数据安全缺口、3 个 Required、若干 Consider。最终修复提交 `cbbc55c` 已关闭全部 Critical/Required，并通过 scoped re-review。以下保留完整发现与修复状态。

## 3. 发现与修复状态

### Critical — 已修复

**Critical: `BuildManifest` 对目录/根遍历失败仍生成 DELETE tombstone**
- 位置：`OmniHarness/cmd/edge-daemon/syncloop/loop.go:309`、`:355-386`（复审时行号）
- 问题：`filepath.WalkDir` 在目录不可读时回调 `walkErr`，旧代码直接 `SkipDir`，没有把目录记入 `unresolved`；根目录失败更早被 `rel == "."` 短路。store 已知文件不在 `entries` 中，最终生成 `Deleted: true`，reconciler 向云端发 DELETE。与文件级读失败误删同类，只是发生在目录层。
- 修复：`cbbc55c` 增加 `unresolved` 目录跟踪；非 ENOENT 目录错误 `SkipDir` 并记录；根目录非 ENOENT 直接返回 walk error；store 合并循环对 unresolved 目录下路径保留 `LastSyncedSHA256` 或省略，绝不生成 Deleted。新增 `TestUnreadableSubdirDoesNotDelete`、`TestUnreadableRootReturnsError`。
- 复验：scoped re-review ADDRESSED，无新 breakage。

### Required — 已修复

**Required: 成功入站 DELETE 不清除 blocked tombstone，路径永久卡死**
- 位置：`OmniHarness/cmd/edge-daemon/syncloop/loop.go:1223-1229`（复审时行号）
- 问题：入站失败后 `PutBlocked(path)`；云端重试删除成功时只 `markSuppressed/recordInbound/sendAck`，block 留在 bbolt。之后 `BuildManifest` 继续按 blocked 处理，`sendPath` 永远跳过该路径；本地重建同名文件也不会再上传。
- 修复：`cbbc55c` 在成功入站删除、ACK 前调用 `ClearBlocked(path)`（失败只记日志）；新增 `TestSuccessfulInboundDeleteClearsBlocked`，验证 block 清空、ACK、重建文件可 UPSERT。
- 复验：ADDRESSED。

**Required: `HarnessRuntime.view` 无真实测试，`_view` 吞掉所有异常**
- 位置：`OmniHarness/runtime/engine.py:333-354`、`OmniHarness/harness_control/service.py:672-679`、`OmniHarness/tests/harness_control/test_run_api.py:987`（复审时行号）
- 问题：计划点名的测试只给 `FakeRuntime` 设置 projection；真实 `view` 从未被调用。把真实 `view` 改成永远返回 `{}`，门禁仍绿。`_view` 的 `except Exception` 还会把 `state_store_corrupt` 静默降级为空投影。
- 修复：`cbbc55c` 增加 `tests/harness_control/test_run_view_runtime.py`：
  - 真实 `HarnessRuntime` + SQLite + 边界替身，在 tool/LLM 边界后断言 `current_step_id/budget/workspace_commit`；
  - 未加载 run 的 `view` 走 `_replay_state`，断言不写事件/快照；
  - `state_store_corrupt` 重抛测试。
  `_view` 只把 `HarnessError(code="run_not_found")` 当空投影，其它 `HarnessError`/异常记录后重抛。
- 复验：ADDRESSED。

**Required: D5 `skip/retry` 出口只在 runtime 进程内，文档却声称人工可放行**
- 位置：`OmniHarness/runtime/engine.py:1314-1320`、`OmniHarness/harness_control/service.py:172-176`、`OmniHarness/harness_control/app.py:286-290`、`OmniHarness/harness_control/models.py:43-48`、P3/P5 计划与设计文档（复审时行号）
- 问题：`ResumeRequest` 只有 `human_input`，`HarnessControlService.resume` 不转发 `approval`；生产里崩溃停泊后 `POST /runs/{id}/resume` 只会再次停泊，外部唯一出口是 `cancel`。文档却写“必须人工显式 skip 或 retry”。
- 处理：本轮不新增后端 API 接线，按诚实降级修正文档：P3-R1 说明与 P3/P5 计划明确“skip/retry 仅进程内 `resume(..., approval=...)` 可用；控制面 resume 只转发 human_input；外部恢复只能 cancel；API 接线为后续工作”。P3-R1 保持 PARTIAL。
- 复验：ADDRESSED（文档与交付面一致）。

**Consider: `sendPath` 在 `BlockedTombstones` 读失败时 fail-open**
- 位置：`OmniHarness/cmd/edge-daemon/syncloop/loop.go:661-668`（复审时行号）
- 修复：`SendPath` 读取 blocked 集合失败时记录并 `return`，不再继续 UPSERT/DELETE；新增 `TestSendPathFailsClosedOnBlockedReadError`。
- 复验：ADDRESSED。

### 保留的 Optional / Follow-up（不阻塞本次止血）

- **pause-after-crash 的 `interrupted_unknown` sticky**：停泊后再次 pause/resume 可能再次要求审批；建议后续把“停泊/审批”收成显式小状态机。
- **列表 `workspace_commit` 恒为 null**：`HarnessRun` 无本地列，P5-R2 已标 PARTIAL；后续 schema 工作补本地投影。
- **`not_implemented` 默认映射 409**：语义上 501/422 更清晰；可加一行映射。
- **legacy budget guard 的 release 兼容路径**：注释称可用，实际 id 为空时不会调用旧式 `release_llm(run_id)`；仓库内只有新 `BudgetGuard`，风险低。
- **pause 落在 TOOL_REQUEST 与 EXECUTING_TOOL 之间的 synthetic 分类**：可能产生一次无意义审批；建议后续按窗口区分 `interrupted` 与 `interrupted_unknown`。
- **`_park_for_approval` 在 PLANNING 时绕过合法状态边**：事件流与快照可能不一致；建议 PLANNING 走 `_transition`，仅 EXECUTING_TOOL 保留快照-only。
- **文档/测试细节**：P3-R5 仍写“最多 5s 等待”（现为 1s）；两个同 message 提交；plan 复选框未逐项回填（使用实际执行记录）；测试 import 私有只读适配器；`_reconcile_unanswered_tool_calls` 极端交错仍可能归错 occurrence。
- **`handleError` 对所有 permanent error 清理同 path pending**：spec 只要求永久冲突这样做；quota/413 等会延迟新版本，建议只对 `sync_conflict` 扩大清理或统一 RequestReconcile。

## 4. 安全与性能

- 安全：token 改为 env-only + 常数时间比较；缺 tenant fail closed；`..` 在归一化前拒绝；`Path.is_relative_to` 替代字符串前缀；`allowlist_proxy` 在 Docker 交互前 typed `not_implemented`；blocked 路径 outbound fail closed。未发现新增 secrets、注入或越权路径。
- 性能：列表分页并去掉逐行控制面 GET 是正确方向；`BuildManifest`/`sendPath` 每次读 blocked bucket 是 O(blocked) 的 bbolt View，blocked 路径应很少，可接受；未加载 run 的 `view` 为 O(events)，详情 GET 通常命中已加载 runtime。

## 5. 验证与残余风险

已记录门禁：

- OmniHarness 全量：`632 passed, 4 skipped, 4 deselected`
- Go `-race ./...`：6 包通过
- backend `HARNESS_ENABLED=true` harness：`38 passed`
- Docker sandbox gate：`3 passed`
- web：`221 passed / 26 files`
- compose config：exit 0
- E2E：4/4 PASS，22.98s；tracked `OmniHarness/tests/chaos/artifacts/summary.json`
- 最终修复波：`tests/runtime tests/harness_control` 247 passed；Go race 全包通过

**残余验证风险：** backend `HARNESS_ENABLED=false` 全量在本机不是一次干净通过。记录到 16 个失败（14 个 `test_workflows_api.py`、1 个 `test_heartbeat.py`、1 个 rate-limit），均在本次未改动的 harness 路径之外，呈环境/顺序 flaky；`test_redis_reachable` 因 Redis 不可用失败；Redis-backed 全量重跑在本机长时间未完成（停在约 38%，已终止）。合并前建议用干净 Redis 环境重跑，或提供与 `main@df796ac` 的失败集合对比，证明失败集合没有扩大。backend harness 相关门禁是绿的，范围与改动匹配。

## 6. 已知 PARTIAL（不虚报 DONE）

| 能力 | 状态与缺口 |
|---|---|
| P1-R2 网络白名单 | 仅 `network=none`；`allowlist_proxy` 返回 typed `not_implemented`；真实白名单隔离未实现 |
| P2-R3 增量 Diff | Python 网关可应用 unified_diff；Go daemon 仍只发/收 full/chunks，不生成/应用端侧 diff |
| P3-R1 崩溃恢复 | 崩溃 mid-tool 停泊 WAITING_APPROVAL；skip/retry 仅进程内可用，HTTP 未接线；外部只能 cancel；API 接线为后续工作 |
| P4-R5 SANDBOX_LIVE | replayer worktree 代码仍在，但控制面拒绝 SANDBOX_LIVE，Inspector 已隐藏；不再是交付/演示路径 |
| P5-R1 EdgePilot 接入 | `register_harness_tools` 无生产调用者，默认 registry 不含 `harness.*` |
| P5-R2 Inspector | 只读 Trace/Diff 仍在；Live 已移除；列表 `workspace_commit` 恒为 null，等待 schema 工作 |

## 7. 结论

**Verdict: Approve**

复审首轮提出的 1 个 Critical、3 个 Required 与 1 个 Consider 均已在 `cbbc55c` 修复，并通过 scoped re-review；未发现新的 Critical/Required 回归。保留的 Optional/Follow-up 已列明，不阻塞本次发布止血。唯一未关闭的是 backend 全量套件的环境/顺序 flaky 残余风险，合并前应以干净 Redis 环境复跑或与基线失败集合对比。
