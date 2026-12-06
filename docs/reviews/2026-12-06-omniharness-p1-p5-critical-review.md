# OmniHarness P1–P5 合并前 Critical 问题标注

- 日期：2026-12-06
- 范围：`main..feat/omniharness-p4-trace`（P1–P5 全部新增内容）
- 结论：代码、测试与真实 4/4 e2e 已执行；但复审发现多项 Critical，**不满足生产合入质量门禁**。
- 处理：按用户要求先合并到 `main` 保留完整历史；以下问题在修复前不得视为生产可用。

## Critical

1. **Mock 回放会重置真实租户工作区**
   `OmniHarness/eval/replayer.py:785` 对真实 `EngineWorkspace` 调用 `rollback_to(initial_commit)`；`harness_control/production.py:320` 未提供隔离 workspace。运营人员点击回放即可丢弃工作区后续提交。

2. **SANDBOX_LIVE 在生产控制面不可用**
   `harness_control/production.py:312-322` 未提供 `live_tool_registry_factory`，`EngineWorkspace` 也没有 `git()` seam；Live 回放会报 `replay_worktree_failed`，且 registry 绑定到 `"replay"` 而非 worktree。

3. **P1 白名单代理未真正隔离网络**
   `OmniHarness/workspace/sandbox.py:197` 只注入 `HTTP_PROXY/HTTPS_PROXY` 环境变量，容器仍在默认 bridge；命令可清除 env 或直连任意地址。

4. **P1 exec cwd 可逃逸到兄弟 workspace**
   `OmniHarness/workspace/sandbox.py:456-464` 在解析 `..` 前做字符串前缀检查，`/data/workspaces/ws1/../ws2` 可执行到 `ws2`。

5. **P1 引擎默认 token 为公开的 `dev-token`**
   `OmniHarness/workspace/engine.py:52` 在环境变量缺失时回退 `dev-token`，且 `require_token` 使用普通比较。

6. **P2 transport 队列满时死锁**
   `cmd/edge-daemon/transport/transport.go:133-147,214-241,287-300`：`serve` 等 `readDone`，`readPump` 等满队列 `Send`，`done` 只在 `Run` 返回后关闭。

7. **P2 pending predecessor 可造成永久同步循环**
   `cmd/edge-daemon/syncloop/loop.go:504-528` 把未确认送达的 pending 事件当作 base，云端拒绝后反复重建同一事件。

8. **P2 本地读失败被当作删除**
   `cmd/edge-daemon/syncloop/loop.go:279-303`：`os.ReadFile` 瞬时失败会让 manifest 生成 tombstone，上传 `DELETE` 删除云端文件。

9. **P2 入站写入失败可导致云端文件被删**
   `cmd/edge-daemon/syncloop/loop.go:889-891`：冲突改名后写入失败，路径缺失，下一轮 manifest 生成删除事件。

10. **P3 崩溃在工具执行中可重复非幂等副作用**
    `OmniHarness/runtime/engine.py:2419-2441,3106-3128`：未完成 `TOOL_REQUEST` 只进 `used`，reissue 被改写成新 step id，幂等键随之改变。

11. **P3 `cancel()` 不取消正在执行的 child task**
    `OmniHarness/runtime/engine.py:374-406,933-950`：cancel 写终态并返回，但 LLM/长工具仍可继续执行。

12. **P3 打断泄漏 LLM token 预留**
    `OmniHarness/runtime/engine.py:488-565,2785-2796`：`cancel_current_task` 不释放 `llm_reserved`，重复打断会错误耗尽预算。

13. **files/batch 与 sandbox exec 同一路径仍可静默丢写**
    `OmniHarness/workspace/engine.py:681,958`：两者共享租约，`_batch_lease` 只串行 batch，不覆盖 exec；base SHA 无法阻止工具写覆盖。

14. **P5 工具门禁跨租户共享进程内状态**
    `backend/app/harness/tools.py:264-265` 用 tenant-local `workspace_id` 作为锁/checkpoint cache key；两个租户使用同名 workspace 会共享 checkpoint/lock。

## 其他必须在生产前修复

- P4/P5 控制面 `RunView` 的 `current_step_id/budget/workspace_commit` 恒为空（`harness_control/service.py:668-670`）。
- `GET /api/v1/harness/runs` 无分页且逐行 GET 控制面、逐行提交（`backend/app/services/harness_service.py:290-300`）。
- `rollback_to_step` 仍用 `_ledger_first`，与 `create_checkpoint` 的 `_ledger_last` 不一致（`workspace/snapshot.py:372`）。
- `register_harness_tools` 无生产调用者，默认 registry 不含 `harness.*` 工具。
- `CHECKPOINT_CREATED` 每次持久化完整 messages，事件表 O(N²) 增长（`runtime/engine.py:3002`）。
- P2-R3 的 Go 端 unified diff/入站 diff 仍未实现，实际缺口大于 spec 注释。
- P3 仍只有 SQLiteStateStore，spec 要求的 PostgresStateStore 缺失。

## 验证与已知限制

- OmniHarness 613 passed / 4 skipped / 4 deselected；web 220 passed；Go 全包通过；backend harness 52 passed。
- 真实 e2e 4/4 PASS，22.55s，artifact `OmniHarness/tests/chaos/artifacts/20261206-033009`（gitignored）。
- 默认 pytest 排除 `-m docker`，P1 的真实 Docker 超时/回收用例不在常规门禁内。
