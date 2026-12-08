# MVP 控制面重启可见性实施计划（PR-2）

> **For agentic workers:** 按任务顺序执行；每任务先红后绿，独立提交。

**Goal:** 让 `HarnessControlService.list/get` 在内存 `_handles` 未命中时回落到 SQLite 投影，重启后 run 可读；非终态孤儿显示 `INTERRUPTED`，且读路径零写入。

**Architecture:** `runs` 投影补 `trace_id` 列；`SQLiteStateStore` 增加 `get_run`/`limit`；service 增加 `state_store` 注入与 `_persisted_view` 纯投影；生产装配注入共享 store。

**Tech Stack:** Python 3.11、SQLite、pytest、FastAPI。

**Spec:** `docs/specs/2026-12-08-mvp-control-rehydrate-spec.md`（权威）

## Global Constraints

- 分支：`fix/mvp-control-rehydrate`，基线 `c3f7504`。
- 禁止修改 `runtime/engine.py`、`workspace/sandbox.py`、`eval/replayer.py`、`cmd/edge-daemon/`、`tests/chaos/`。
- 禁止把任何 PARTIAL 改写为 DONE。
- 不新增响应字段；`RunView` 保持不变。
- 测试 Python：`/f/Anaconda_env/edgepilot/python`（工作目录 `OmniHarness/`）。
- 测试不启动 Docker/engine，使用临时 SQLite。

---

### Task 1: 投影补 trace_id + get_run + limit

**Files:**
- Modify: `OmniHarness/runtime/state_store.py`
- Create: `OmniHarness/tests/harness_control/test_rehydrate.py`（先放 store 层用例）

**Interfaces:**
- Produces: `get_run(run_id: str) -> dict | None`；`list_runs(status: str | None = None, limit: int | None = None) -> list[dict]`；返回 dict 增加 `trace_id`。

- [ ] **Step 1: 写红测试**

```python
def test_projection_persists_trace_id(tmp_path):
    from runtime.state_store import SQLiteStateStore
    store = SQLiteStateStore(str(tmp_path / "state.db"))
    store.append_event("r1", "RUN_CREATED", {
        "status": "INIT", "config": {}, "trace_id": "trace-1",
        "started_at": "2026-01-01T00:00:00Z", "budget_started_at": "2026-01-01T00:00:00Z",
    })
    row = store.get_run("r1")
    assert row["trace_id"] == "trace-1"
```

加两条：旧库无列时 `_ensure_runs_columns` 可升级（用 `sqlite3` 手工建旧表再实例化）；`list_runs(limit=2)` 只回最新两条。

- [ ] **Step 2: 跑红**
```bash
cd OmniHarness
/f/Anaconda_env/edgepilot/python -m pytest tests/harness_control/test_rehydrate.py -q
```

- [ ] **Step 3: 实现**

- `runs` CREATE 增加 `trace_id TEXT NOT NULL DEFAULT ''`。
- `_ensure_runs_columns()`：`PRAGMA table_info(runs)`，缺列则 `ALTER TABLE runs ADD COLUMN trace_id TEXT NOT NULL DEFAULT ''`；在 `__init__` 建表后调用。
- `_record_run_state` 的 `RUN_CREATED` 分支写入 `payload.get("trace_id") or ""`；其他 upsert 不覆盖。
- `list_runs(status=None, limit=None)`：SELECT 加 `trace_id`；limit 时 `ORDER BY created_at DESC, run_id DESC LIMIT ?`，返回前反转。
- `get_run(run_id)`：单条 SELECT，字段与 list 一致。

- [ ] **Step 4: 跑绿并提交**
```bash
git add OmniHarness/runtime/state_store.py OmniHarness/tests/harness_control/test_rehydrate.py
git commit -m "feat(state): persist trace_id and add get_run"
```

---

### Task 2: Service 回退 + 孤儿投影 + 单进程注释

**Files:**
- Modify: `OmniHarness/harness_control/service.py`
- Modify: `OmniHarness/tests/harness_control/test_rehydrate.py`

**Interfaces:**
- Consumes: `state_store.get_run/list_runs`（Task 1）。
- Produces: `HarnessControlService(..., state_store=None)`；`list(limit: int = 200)`；`_persisted_view(row, *, with_snapshot)`。

- [ ] **Step 1: 写红测试**（spec §6.1 其余七条）

关键：
```python
class CountingStore(SQLiteStateStore):
    def __init__(self, path):
        super().__init__(path)
        self.calls = {"list_runs": 0, "get_run": 0, "snapshot": 0, "write": 0}
    def list_runs(self, *a, **k):
        self.calls["list_runs"] += 1
        return super().list_runs(*a, **k)
    ...
```
- 新 service + 同一 store：终态 run 的 list/get 可见。
- 非终态：`get.status == RunState.INTERRUPTED`。
- 读路径：`append_event/save_snapshot/put_idempotent` 调用 0，事件/快照行数不变。
- 终态保持：COMPLETED/FAILED/INTERRUPTED 原样。

- [ ] **Step 2: 跑红**：`list` 空 / `get` 404 / 无 `state_store` 属性。

- [ ] **Step 3: 实现**

- 构造函数末尾加 `state_store: StateStore | None = None`。
- 类 docstring 与 `_handles` 注释写明单进程假设（spec §5.2.7 原文）。
- `list(limit=200)`：活跃 handle 视图 + `list_runs(limit=limit)` 中未命中的行 → `_persisted_view(row, with_snapshot=False)`。
- `get`：handle 优先；否则 `get_run` → `_persisted_view(with_snapshot=True)`；仍无 → `run_not_found`。
- `_persisted_view`：`status = RunState(row["status"])`（异常按 INTERRUPTED）；`_TERMINAL_STATUSES` 原样，非终态改 `INTERRUPTED`；`updated_at` 用 `datetime.fromisoformat(...replace("Z","+00:00"))`；快照存在时填 `current_step_id/budget/workspace_commit`。
- 不调用任何写方法。

- [ ] **Step 4: 跑绿并提交**
```bash
git add OmniHarness/harness_control/service.py OmniHarness/tests/harness_control/test_rehydrate.py
git commit -m "feat(control): rehydrate read-only run views"
```

---

### Task 3: 生产装配 + 列表上限

**Files:**
- Modify: `OmniHarness/harness_control/production.py`
- Modify: `OmniHarness/harness_control/app.py`

- [ ] **Step 1: 装配**：`HarnessControlService(..., state_store=_state_store())`。
- [ ] **Step 2: 路由**：`list_runs(limit: int = Query(200, ge=1, le=1000))`，导入 `Query`，传给 `service.list(limit)`。
- [ ] **Step 3: 全目录测试**
```bash
cd OmniHarness
/f/Anaconda_env/edgepilot/python -m pytest tests/harness_control/ -q
```
- [ ] **Step 4: 提交**
```bash
git add OmniHarness/harness_control/production.py OmniHarness/harness_control/app.py
git commit -m "feat(control): wire state store into production service"
```
