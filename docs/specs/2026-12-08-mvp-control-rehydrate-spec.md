# MVP 控制面重启后只读可见性规格（PR-2）

- 分支：`fix/mvp-control-rehydrate`
- 基线：`main @ c3f7504`
- 关联审查：`docs/reviews/2026-12-08-edgepilot-full-project-review.md` §1.3 第 10 项、§8.4、§8.7 第 1 行、§10 第 10 项
- 状态：待实施

## 1. 背景

`HarnessControlService` 的 run 句柄只存在进程内字典 `_handles`（`harness_control/service.py:80`）。`list()` 只遍历内存（`:137-142`），`get()` 走 `_handle()`，未命中直接 `run_not_found`（`:706-714`）。控制面重启后：

- 所有 `GET /api/v1/runs` 返回空列表；
- 所有 `GET /api/v1/runs/{id}` 404；
- 运行中的 run 可能还在别的进程/沙箱里跑，但 API 无法看见。

`runtime/state_store.py` 已有持久化投影 `runs` 表与 `list_runs()`（`:424`），`RUN_CREATED` 事件里也带 `trace_id`（`runtime/engine.py:1272-1286`），但 service 没有接。

本 PR 只做“重启后只读可见”，不做恢复执行、不重建 OS 子进程、不接管沙箱。

## 2. 目标与非目标

### 目标

1. `list()` 与 `get()` 在内存 `_handles` 未命中时回落到持久化投影。
2. 终态 run（`COMPLETED`/`FAILED`/`INTERRUPTED`）正常返回，状态不被改写。
3. 持久化仍为非终态、但当前进程无活跃 handle 的 run，不再显示为“规划中/执行中”，统一呈现为 `INTERRUPTED`（失联可见态），并在规格与测试中固定该语义。
4. `list()` 一次查询有界返回，不逐条起沙箱、不做 N+1 远程调用；`get()` 单条回退最多一次投影查询 + 一次快照查询。
5. 生产装配把共享 `StateStore` 注入 service。

### 非目标（明确不做）

- 不恢复/重建已丢失的 runtime、asyncio task、沙箱或 OS 子进程。
- 不为孤儿 run 提供 resume/cancel/approve；这些控制动作仍要求活跃 handle，未命中仍返回 404。
- 不修改 `runtime/engine.py`、`workspace/sandbox.py`、`eval/replayer.py`、`cmd/edge-daemon/`、`tests/chaos/`。
- 不把任何 PARTIAL 改成 DONE；不宣称“重启后可自动续跑”。
- 不做跨进程 leader election 或分布式租约。

## 3. 硬约束（逐条执行）

1. 禁止修改 `OmniHarness/runtime/engine.py`、`OmniHarness/workspace/sandbox.py`、`OmniHarness/eval/replayer.py`、`OmniHarness/cmd/edge-daemon/`、`OmniHarness/tests/chaos/`。
2. 禁止把任何 PARTIAL 改写为 DONE。
3. 禁止假装重启后能恢复已丢失的 OS 子进程。
4. 先读真实文件再改，不准凭行号盲改。
5. 红 → 绿：先写测试并保存真实失败输出，再改代码。
6. 只允许修改：
   - `OmniHarness/runtime/state_store.py`
   - `OmniHarness/harness_control/service.py`
   - `OmniHarness/harness_control/app.py`（仅列表 query 参数）
   - `OmniHarness/harness_control/production.py`（仅注入 store）
   - `OmniHarness/harness_control/models.py`（仅当需要新增可选字段；本规格默认不改）
   - 新增 `OmniHarness/tests/harness_control/test_rehydrate.py`
   - 必要时修正 `OmniHarness/tests/harness_control/` 内因新增 `limit` 参数或注入参数而需要同步的现有测试
7. 不改 `RunView` 的既有必填字段；默认方案不新增响应字段。

## 4. 现状事实（已核对）

- `runs` 表列：`run_id, status, config_json, created_at, updated_at`（`runtime/state_store.py:26-32`），**没有 trace_id**。
- `RUN_CREATED` 事件 payload 含 `trace_id`、`started_at`、`budget_started_at`（`runtime/engine.py:1272-1286`）。
- `list_runs()` 返回 `run_id/status/config/created/updated`，按 `created_at, run_id` 升序，无 limit（`state_store.py:424-445`）。
- `RunView` 必填 `run_id/trace_id/status/updated_at`（`harness_control/models.py:31-41`）。
- `load_latest_snapshot()` 返回反序列化 state，并补 `snapshot_seq` 与 `workspace_commit`（`state_store.py:300-311`）。
- 生产 service 构造未传 store（`harness_control/production.py:387-395`）。
- 列表路由无参数（`harness_control/app.py:205-211`）。

## 5. 设计

### 5.1 持久化投影补齐 trace_id（`runtime/state_store.py`）

**5.1.1 建表与轻量迁移**

- `CREATE TABLE IF NOT EXISTS runs` 增加 `trace_id TEXT NOT NULL DEFAULT ''`。
- 新增 `_ensure_runs_columns()`：启动时读 `PRAGMA table_info(runs)`，缺 `trace_id` 则 `ALTER TABLE runs ADD COLUMN trace_id TEXT NOT NULL DEFAULT ''`。
- 在 `__init__` 建表之后调用一次，保证旧 `HARNESS_STATE_DB` 可原地升级（SQLite 支持 ADD COLUMN）。

**5.1.2 写入投影**

- `_record_run_state` 的 `RUN_CREATED` 分支从 `payload["trace_id"]` 取值写入；缺失写 `''`。
- 其他分支的 `INSERT OR IGNORE` / 状态 upsert 不覆盖 `trace_id`（保持既有值）。
- 不修改事件流本身；trace_id 仍以 `RUN_CREATED` 事件为权威，投影只是索引。

**5.1.3 读取接口**

- `list_runs(status=None, limit=None)`：SELECT 增加 `trace_id`；`limit` 非空时按 `created_at DESC, run_id DESC LIMIT ?` 取最新 N 条，返回前反转成升序（保持调用方看到的顺序稳定）。
- 新增 `get_run(run_id) -> dict | None`：单条 SELECT，字段与 `list_runs` 一致。
- Protocol 同步新增 `get_run` 与 `limit` 参数；仓库内只有 `SQLiteStateStore` 一个实现。

### 5.2 Service 回退（`harness_control/service.py`）

**5.2.1 注入**

- 构造函数新增关键字参数 `state_store: StateStore | None = None`，放在现有参数之后，默认 `None`。
- `None` 时行为完全不变（现有测试/嵌入方不受影响）。
- `production.py` 传入 `_state_store()`（与 `build_runtime` 同一个单例）。

**5.2.2 列表**

```python
async def list(self, limit: int = 200) -> list[RunView]:
    handles = list(self._handles.items())
    views = [await self._view(h) for _, h in handles]
    if self.state_store is None:
        return views
    rows = self.state_store.list_runs(limit=limit)
    known = {view.run_id for view in views}
    for row in rows:
        if row["run_id"] in known:
            continue
        views.append(self._persisted_view(row, with_snapshot=False))
    return views
```

规则：

- 活跃 handle 优先，同一 run_id 不重复。
- 持久化回退不调用 `runtime_factory`、不建沙箱、不访问 engine、不读快照（避免 N+1）。
- `current_step_id=None`、`budget={}`、`workspace_commit=None`：这是列表投影的明确边界，不猜。
- 默认 `limit=200`；`app.py` 列表路由增加 `limit: int = Query(200, ge=1, le=1000)`（同时补 `from fastapi import Query`）。
- `updated_at` 用 `datetime.fromisoformat(row["updated"].replace("Z", "+00:00"))` 解析后再交给 `RunView`，不依赖 Pydantic 的隐式转换。

**5.2.3 详情**

```python
async def get(self, run_id: str) -> RunView:
    handle = self._handles.get(run_id)
    if handle is not None:
        return await self._view(handle)
    if self.state_store is not None:
        row = self.state_store.get_run(run_id)
        if row is not None:
            return self._persisted_view(row, with_snapshot=True)
    raise HarnessError("run_not_found", ...)
```

- 单条回退最多 2 次本地查询：`get_run` + `load_latest_snapshot`；无远程调用。
- 快照存在时填充 `current_step_id`、`budget`、`workspace_commit`；不存在时保持默认值。
- 快照查询异常不得把已有投影变成 404：记录 warning，按无快照返回。

**5.2.4 失联语义（关键）**

```python
_TERMINAL_STATUSES = {RunState.COMPLETED, RunState.FAILED, RunState.INTERRUPTED}

def _persisted_view(self, row, *, with_snapshot: bool) -> RunView:
    status = _parse_status(row["status"])
    orphaned = status not in _TERMINAL_STATUSES
    if orphaned:
        status = RunState.INTERRUPTED
    ...
```

- 非终态持久化 run（INIT/PLANNING/EXECUTING_TOOL/OBSERVING/WAITING_APPROVAL）在无 handle 时一律显示 `INTERRUPTED`。
- `INTERRUPTED` 在这里的语义是“本进程无法继续它”，不是“用户暂停过它”。原始状态仍可从事件流/快照恢复，但**不在 API 投影里伪装成可继续**。
- 不新增 `orphaned` 字段（避免改变响应契约）；测试固定该语义，规格第 9 节写明边界。
- 非法/未知 status 字符串按 `INTERRUPTED` 处理，并记录 warning（不抛 500）。
- 旧库中 `trace_id` 为空的历史 run 返回 `trace_id=""`；客户端必须容忍空字符串（不新增“未知”占位符）。
- **投影只读**：`_persisted_view` 是纯函数式映射，禁止调用 `append_event`、`save_snapshot`、`put_idempotent` 或任何写方法；事件流与快照只作为读取来源，不得因 list/get 被修改。
- **终态不覆盖**：`COMPLETED`/`FAILED`/`INTERRUPTED` 原样返回；只有非终态才映射为 `INTERRUPTED`。不得把已经终态的 run 再写一次“失联”状态。

**5.2.7 单进程假设（必须显式写入代码与文档）**

- 在 `HarnessControlService` 类 docstring 与 `_handles` 定义处加注释：
  “`_handles` is per-process. If another worker still owns the run, this process cannot see its liveness and will project non-terminal persisted runs as `INTERRUPTED`. This is read-only visibility, not multi-worker liveness detection.”
- 不在本 PR 引入 leader election、heartbeat 注册表或跨进程存活探测；交付说明不得宣称“可探测其他 worker 上的运行”。
- 该假设必须同时出现在 §9 语义边界与交付报告中。

**5.2.5 控制动作边界**

- `pause/resume/cancel/interrupt` 继续走 `_handle()`；孤儿 run 返回 `run_not_found`。
- 这是刻意保留的边界：没有活跃 runtime 就不能安全地控制它。测试固定该行为，避免后续误以为“列表可见 = 可操作”。

**5.2.6 其他**

- `trace_id_for(run_id)` 可选择性回退到 `get_run` 的 trace_id，让错误信封在重启后仍有 trace 线索；若实现，必须只用一次本地查询。默认建议实现，成本低。
- 内存 handle 到达终态后仍保留在 `_handles`，与现状一致；本 PR 不改变生命周期回收策略。

## 6. 测试计划（红 → 绿）

新增 `OmniHarness/tests/harness_control/test_rehydrate.py`。使用临时 `SQLiteStateStore`，不启动 Docker/engine。

### 6.1 用例

| 用例 | 构造 | 期望 |
|---|---|---|
| `test_list_and_get_survive_restart` | 直接向 store `append_event(RUN_CREATED)` + `STATE_CHANGED(COMPLETED)`；新 service 同一 store，`runtime_factory` 一旦被调用就 fail | `list` 含该 run；`get` 返回 `COMPLETED`；factory 调用次数 0 |
| `test_non_terminal_orphan_is_reported_interrupted` | 只 append `RUN_CREATED` + `STATE_CHANGED(PLANNING)` | `get.status == INTERRUPTED`；`list` 同；不出现 `PLANNING` |
| `test_waiting_approval_orphan_is_interrupted` | `STATE_CHANGED(WAITING_APPROVAL)` | 同上 |
| `test_terminal_status_is_not_rewritten` | `COMPLETED` / `FAILED` / `INTERRUPTED` 三条 | 各自保持原状态 |
| `test_get_missing_run_is_404` | 空 store | `HarnessError(code="run_not_found")` |
| `test_list_is_bounded_and_offline` | 插入 3 条 run，包一层计数的 store | `list_runs` 调用 1 次、`get_run` 0 次、`load_latest_snapshot` 0 次；factory 0 次 |
| `test_get_fills_from_snapshot` | 插入投影 + `save_snapshot(state={current_step_id, budget, workspace_commit})` | `get` 返回对应字段 |
| `test_read_path_does_not_write_events_or_snapshots` | 包一层 store，任何 `append_event/save_snapshot/put_idempotent` 调用直接 fail；先 `list()` 再 `get()` | 无写方法被调用；`run_events` 与 `run_snapshots` 行数前后一致 |
| `test_terminal_run_keeps_original_status` | `COMPLETED`、`FAILED`、`INTERRUPTED` 各一条，逐个 `get` | 状态与投影完全一致，无 `INTERRUPTED` 覆盖 |
| `test_orphan_control_calls_still_404` | 非终态孤儿 | `pause/cancel` 抛 `run_not_found`（固定边界） |

### 6.2 RED 证据要求

先只提交测试并运行，真实失败应为：

- `list` 返回空/`get` 抛 `run_not_found`；
- 或 `AttributeError: 'HarnessControlService' object has no attribute 'state_store'`（若测试先按新构造写）。

保存命令与输出，不得只写“预期失败”。

### 6.3 GREEN 后全量目录

```bash
cd OmniHarness
python -m pytest tests/harness_control/ -q
```

必须真实执行并贴输出；同时说明未跑 `tests/runtime`、`tests/workspace`、chaos。

## 7. 验收标准

1. 重启模拟（新 service 实例 + 同一 SQLite 文件）后，终态 run 的 `list/get` 不再 404/空。
2. 非终态孤儿 run 的 API 投影为 `INTERRUPTED`，测试固定；响应模型无破坏性变化。
3. `list` 只做一次 `list_runs`，无快照读取、无 runtime 构造、无 HTTP；`get` 最多两次本地查询。
4. 读路径零写入：`append_event`/`save_snapshot`/`put_idempotent` 调用次数为 0，`run_events`/`run_snapshots` 行数不变。
5. 终态 run（`COMPLETED`/`FAILED`/`INTERRUPTED`）保持原状态，不被覆盖为失联。
6. `HarnessControlService` 的类 docstring 与 `_handles` 注释写明单进程假设；交付报告不宣称多 worker 存活探测。
7. `tests/harness_control/` 全目录通过。
8. 改动文件只落在 §3 第 6 条清单；`git diff --name-only` 不含硬禁区路径。
9. 交付报告明确写“可读 ≠ 可续跑”，并列出 resume/cancel 仍 404 的边界。

## 8. 风险与回滚

| 风险 | 影响 | 缓解 |
|---|---|---|
| 旧 DB 无 trace_id 列 | 查询报错 | `PRAGMA table_info` + `ALTER TABLE`；测试用旧 schema 建库覆盖 |
| 列表返回旧 run 过多 | 响应变慢 | `limit` 默认 200，SQL LIMIT |
| 孤儿显示 INTERRUPTED 与真正暂停混淆 | 客户端误判 | 规格与测试固定语义；控制动作 404 作为第二信号 |
| 另一 worker 仍在跑，本进程却显示 INTERRUPTED | 可见性假阴性 | 规格/注释明确“单进程假设，无存活探测”；不宣称多 worker |
| 读路径误写事件/快照 | 状态被污染 | `_persisted_view` 只读；测试捕获任何写方法调用 |
| 终态被覆盖为 INTERRUPTED | 历史结论失真 | 终态集合显式排除；独立测试逐条断言 |
| 现有测试断言精确 `model_dump()` | 若新增字段会失败 | 默认不新增字段 |
| `state_store=None` 的嵌入方 | 行为变化 | 默认 None 时完全走旧路径 |

回滚：revert 本 PR 即可；DB 新增列对旧代码无害（SELECT 显式列，不读多余列）。

## 9. 语义边界（必须原样写进交付说明）

- **可读**：重启后，持久化过的 run 可以通过 `GET /api/v1/runs` 与 `GET /api/v1/runs/{id}` 看到。
- **不可续跑**：没有活跃 handle 的 run 不能 `pause/resume/cancel/interrupt`；这些接口仍 404。工具副作用、沙箱进程、asyncio task 都不会被恢复。
- **状态含义**：孤儿 run 的 `INTERRUPTED` 表示“本进程无法继续”，不表示“用户暂停”。原始状态以事件流为准，不在 API 投影里猜测。
- **投影只读**：list/get 不会修改事件流或快照；`INTERRUPTED` 只存在于响应投影，不落库、不 append、不 save。
- **单进程假设**：本服务没有跨 worker 存活探测。另一个 worker 仍在跑的 run，在本进程重启后也会显示 `INTERRUPTED`——这是可见性投影的已知假阴性，不是“多 worker 存活探测”。
- **终态优先**：`COMPLETED`/`FAILED`/`INTERRUPTED` 保持原终态，只有非终态孤儿才映射为 `INTERRUPTED`。
- **PARTIAL 不变**：P3-R1 的“skip/retry 仅进程内、HTTP 未接线”仍是 PARTIAL，本 PR 不改变它。

## 10. 与总审查文档的对账

| 总审查条目 | 本 PR 处置 | 备注 |
|---|---|---|
| §1.3 #10 / §8.7 第 1 行 / §10 #10 控制面重启丢 run | 修复“只读可见” | list/get 回落持久化；不做恢复执行 |
| §8.7 #2 事件投影 vs 快照双真相 | **不修** | 需要改 runtime 状态语义，属硬禁区 |
| §8.8 P3-R1 崩溃恢复 PARTIAL | **保持 PARTIAL** | HTTP approval 未接线；本 PR 不改变 |
| §8.7 #3 merge 租约争用 | **不修** | workspace 范围，非本 PR |
| §8.7 #14 读路径 O(事件数) | 部分缓解 | 重启 run 的 get 走投影+快照，不再全量重放；活跃 handle 仍走 runtime.view |

结论：本 PR 只让“重启后可读”，不宣称“可续跑/可恢复”。

## 11. 提交建议

1. `test(control): cover restart rehydration and orphan visibility`
2. `feat(control): rehydrate read-only run views from state store`

提交信息中写清“未跑 runtime/workspace/chaos 全量”。
