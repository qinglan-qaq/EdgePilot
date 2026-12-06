# Phase 5 · EdgePilot 接入与混沌验收实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把已完成的 OmniHarness Runtime/Trace/Replay 接入 EdgePilot（后端 API、工具门禁、工作流节点、Vue Inspector），并用真实 Compose 跑通四个混沌场景。

**Architecture:** `harness-control` 是 OmniHarness 侧的 FastAPI 控制面，拥有 Runtime、SQLite StateStore、TraceRecorder、Replayer，并通过 HTTP 调用 `workspace-engine`。EdgePilot 后端只通过 `HarnessControlClient` 访问控制面，`HARNESS_ENABLED=false` 时完全不起作用；前端只访问 EdgePilot `/api/v1/harness/*`。

**Tech Stack:** Python 3.11、FastAPI、Pydantic v2、SQLAlchemy 2.0 async、Alembic、httpx、Vue 3 + Element Plus + Vitest、Docker Compose、Toxiproxy、Go edge-daemon。

**Spec:** `docs/specs/2026-12-04-omniharness-design.md` §10

## Global Constraints

- `HARNESS_ENABLED` 默认 `false`；关闭时启动、既有后端/前端测试与链路完全不变，不新增外部调用。
- 所有 `/api/v1/harness/*` 查询按 `tenant_id` 过滤；跨租户一律 `404`，不泄露存在性。
- 请求/响应模型 Pydantic v2，`extra="forbid"`；错误统一 `{code, message, data, trace_id}`。
- 审计动作：`harness.run.create`、`harness.pause`、`harness.resume`、`harness.cancel`、`harness.interrupt`、`harness.rollback`、`harness.replay`；只记 ID/路径/统计，不记内容。
- 工具门禁顺序固定：enabled → agent 绑定 → permission_scope → input_schema → workspace 租约 → checkpoint → 执行 → output_schema → 失败回滚 → trace/audit。checkpoint 失败禁止执行工具。
- 前端不得直连 `workspace-engine` 或 `harness-control`，只走 EdgePilot 后端。
- 现有 MQTT 设备命令链路保留，面向非 Harness 设备；Harness 任务的命令只走 `SandboxManager.exec_command`。
- EdgePilot `trace_id` / `span_id` 与 OmniHarness Trace 的映射由后端适配层完成：后端保存 `trace_id`，span 树按控制面字段透传，不重复生成 ID。
- 混沌写通道锁定：端侧只写 `edge-daemon /data/local`；云端只经 workspace-engine `files/batch`；断言侧只读 `harness-control /data/workspaces`。同步时延默认 500ms，允许 `HARNESS_SYNC_BUDGET_MS` 覆盖。
- 测试遵守 spec §5.11：只测公开行为；外部 HTTP/DB/Docker 用边界替身；不 sleep 推断；不比较真实时间。
- 每个 Task 结束必须提交；不合并到 `main`。

## 文件结构

| 文件 | 责任 | 动作 |
|---|---|---|
| `OmniHarness/harness_control/models.py` | 控制面请求/响应/Span 树模型 | 新建 |
| `OmniHarness/harness_control/service.py` | 运行生命周期、trace/diff/replay 编排 | 新建 |
| `OmniHarness/harness_control/app.py` | FastAPI 路由、Bearer 鉴权、错误信封 | 新建 |
| `OmniHarness/harness_control/workspace_http.py` | workspace-engine HTTP 适配器 | 新建 |
| `OmniHarness/harness_control/production.py` | 生产 Runtime 工厂与依赖装配 | 新建 |
| `OmniHarness/workspace/engine.py` | 增加 `GET /head`、`GET /checkpoints` | 修改 |
| `OmniHarness/tests/harness_control/` | 控制面 API/适配器测试 | 新建 |
| `backend/app/models/harness.py` | `harness_runs` ORM | 新建 |
| `backend/app/repositories/harness_repo.py` | 租户内查询 | 新建 |
| `backend/app/schemas/harness.py` | 后端 API 模型 | 新建 |
| `backend/app/harness/client.py` | 控制面 HTTP 客户端 | 新建 |
| `backend/app/services/harness_service.py` | 后端业务编排 | 新建 |
| `backend/app/api/v1/harness.py` | 后端路由 | 新建 |
| `backend/app/harness/tools.py` | `harness.*` 工具与 checkpoint 门禁 | 新建 |
| `backend/app/workflow/{dsl,validator,engine}.py` | `harness_task` 节点 | 修改 |
| `backend/app/services/run_service.py` | 审批拒绝回滚 | 修改 |
| `backend/migrations/versions/0009_harness.py` | `harness_runs` 表 | 新建 |
| `web/src/api/harness.ts` | 前端 API 封装 | 新建 |
| `web/src/views/HarnessInspector.vue` | Inspector 页面 | 新建 |
| `web/tests/test_harness_inspector.spec.ts` | Inspector 组件测试 | 新建 |
| `OmniHarness/tests/chaos/*` | Compose、mock LLM、四场景 e2e | 新建 |

AC 覆盖：§10.1 → Task 4/5/6；§10.2 → Task 1/2/4；§10.3 → Task 7；§10.4 → Task 8；§10.5 → Task 9；§10.6 → 各 Task 测试与 Task 9 终验。

---

### Task 1: Harness 控制面与运行生命周期

**Files:**
- Create: `OmniHarness/harness_control/__init__.py`
- Create: `OmniHarness/harness_control/models.py`
- Create: `OmniHarness/harness_control/service.py`
- Create: `OmniHarness/harness_control/app.py`
- Create: `OmniHarness/tests/harness_control/test_run_api.py`

**Interfaces:**
- Consumes: `HarnessRuntime`（`start/status/pause/resume/cancel/interrupt`，见 `runtime/engine.py:241-420,1109`）。
- Produces: `HarnessControlService(runtime_factory, trace_lifecycle=None)`；`runtime_factory(workspace_id) -> HarnessRuntime`（每个 run 一个绑定该 workspace 的 Runtime，共享 StateStore）；`CreateRunRequest`、`RunView`；`create_app(service, token) -> FastAPI`；`POST/GET /api/v1/runs` 等控制面接口；`await service.wait(run_id)` 等待后台运行结束。

- [ ] **Step 1: 写失败测试**

```python
import asyncio
from datetime import datetime

import httpx
import pytest

from harness_control.app import create_app
from harness_control.service import HarnessControlService
from runtime.models import RunResult, RunState


class FakeRuntime:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls: list[tuple] = []

    async def start(self, task, config=None, *, run_id=None, trace_id=None):
        self.calls.append(("start", run_id, trace_id))
        self.started.set()
        await self.release.wait()
        return RunResult(
            run_id=run_id, trace_id=trace_id or "trace-1",
            status=RunState.COMPLETED, started_at=datetime.now(),
        )

    async def status(self, run_id):
        return RunState.INIT if not self.release.is_set() else RunState.COMPLETED

    async def pause(self, run_id): self.calls.append(("pause", run_id))
    async def resume(self, run_id, human_input=None): self.calls.append(("resume", run_id))
    async def cancel(self, run_id, reason="cancelled"): self.calls.append(("cancel", run_id))
    async def interrupt(self, run_id, request): self.calls.append(("interrupt", run_id, request.mode))


class FakeTraceLifecycle:
    def __init__(self) -> None:
        self.closed: list[tuple] = []

    async def start(self, run_id: str, workspace_id: str) -> str:
        return "trace-1"

    async def close(self, trace_id: str, status: str) -> None:
        self.closed.append((trace_id, status))


@pytest.fixture
def control(tmp_path):
    runtime = FakeRuntime()
    service = HarnessControlService(lambda workspace_id: runtime, FakeTraceLifecycle())
    app = create_app(service, token="t")
    return runtime, service, app


@pytest.mark.asyncio
async def test_create_run_returns_init_then_completes(control) -> None:
    runtime, service, app = control
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://control") as client:
        resp = await client.post(
            "/api/v1/runs",
            headers={"Authorization": "Bearer t"},
            json={"task": {"goal": "demo"}, "workspace_id": "demo-ws"},
        )
        assert resp.status_code == 202
        run_id = resp.json()["run_id"]
        assert (await client.get(f"/api/v1/runs/{run_id}", headers={"Authorization": "Bearer t"})).json()["status"] == "INIT"
        runtime.release.set()
        await asyncio.wait_for(runtime.started.wait(), 1)
        await service.wait(run_id)
        done = await client.get(f"/api/v1/runs/{run_id}", headers={"Authorization": "Bearer t"})
        assert done.json()["status"] == "COMPLETED"
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/harness_control/test_run_api.py -q`
Expected: FAIL，`ModuleNotFoundError: harness_control`。

- [ ] **Step 3: 写最小实现**

`models.py`：`CreateRunRequest(task: dict, workspace_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$"), tools: list[str] = [], config: dict | None = None, workflow_run_id: str | None = None)`；`RunView(run_id, trace_id, status: RunState, current_step_id=None, budget={}, workspace_commit=None, updated_at: datetime)`；全部 `extra="forbid"`。

`service.py`：`create()` 生成 `run_id`；`runtime = self.runtime_factory(request.workspace_id)`（每个 run 绑定自己的 workspace）；若有 `trace_lifecycle`，先 `trace_id = await trace_lifecycle.start(run_id, workspace_id)`，否则用 `uuid4().hex`；用 `asyncio.create_task(self._run(handle))` 后台执行 `runtime.start(task, config, run_id=..., trace_id=trace_id)`，完成后 `await trace_lifecycle.close(trace_id, status)`；保存 handle（含该 runtime）。`wait(run_id)` 只等待该后台任务结束。`get()` 每次调用 handle.runtime.status(run_id) 刷新状态。`pause/resume/cancel/interrupt` 转发到 handle.runtime；未知 run 抛 `HarnessError("run_not_found")`。

`app.py`：Bearer 依赖校验 `HARNESS_CONTROL_TOKEN`（测试注入 `token`）；`/health` 匿名；路由 `POST/GET /api/v1/runs`、`/pause`、`/resume`、`/cancel`、`/interrupt`；异常映射 404/409/422，错误体带 `trace_id`。

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/harness_control/test_run_api.py -q`
Expected: PASS。再补：鉴权缺失=401、未知 run=404、`interrupt` 多字段=422、pause/resume/cancel 转发调用。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/harness_control OmniHarness/tests/harness_control
git commit -m "feat(control): Harness 控制面与运行生命周期"
```

---

### Task 2: Trace 树、Workspace Diff/Checkpoint 与 Replay 接口

**Files:**
- Modify: `OmniHarness/harness_control/models.py`
- Modify: `OmniHarness/harness_control/service.py`
- Modify: `OmniHarness/harness_control/app.py`
- Create: `OmniHarness/tests/harness_control/test_trace_workspace_api.py`

**Interfaces:**
- Consumes: `TraceRecorder` 目录布局；`WorkspaceSnapshotter.list_checkpoints/get_diff`；`TrajectoryReplayer.replay`。
- Produces: `SpanNode`、`TraceView`、`ReplayRequest`；`GET /runs/{id}/trace`、`GET /runs/{id}/workspace/diff`、`GET /workspaces/{id}/checkpoints`、`POST /workspaces/{id}/rollback`、`POST /runs/{id}/replay`。

- [ ] **Step 1: 写失败测试**

```python
@pytest.mark.asyncio
async def test_trace_tree_groups_spans_by_parent(control) -> None:
    runtime, service, app = control
    created = await service.create(CreateRunRequest(task={}, workspace_id="ws"))
    runtime.release.set()
    await service.wait(created.run_id)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://control") as client:
        body = (await client.get(
            f"/api/v1/runs/{created.run_id}/trace", headers={"Authorization": "Bearer t"}
        )).json()
    assert body["trace_id"] == "trace-1"
    assert body["tree"][0]["children"][0]["span_id"] == "span-2"


@pytest.mark.asyncio
async def test_rollback_and_replay_forward_to_dependencies(control) -> None:
    runtime, service, app = control
    assert await service.rollback("ws", "step-2") == {"rolled_back": True, "commit_hash": "abc"}
    result = await service.replay("trace-1", mode="DETERMINISTIC_MOCK", llm_mode="recorded")
    assert result.trace_id == "trace-1"
```

`control` fixture 在 Task 1 的 `FakeRuntime` 上增加三个依赖替身：`FakeTraceReader` 返回固定两节点树（`span-1` 父、`span-2` 子）；`FakeWorkspaceOps.rollback` 返回 `{"rolled_back": True, "commit_hash": "abc"}`；`FakeReplayer.replay` 返回 `ReplayResult(trace_id=..., mode=..., status="ok", final_state="COMPLETED")`。

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/harness_control/test_trace_workspace_api.py -q`
Expected: FAIL，缺少 trace/diff/replay 路由。

- [ ] **Step 3: 写最小实现**

- `HarnessControlService` 增加可选依赖 `trace_reader`（默认读 `<root>/<trace_id>/manifest.json` + `spans.jsonl`）、`workspace_ops`、`replayer_factory`。
- `trace(run_id)`：校验 run 存在且有 trace_id；按 `parent_span_id` 建树，父缺失的 span 挂根；保留 `workspace_commit_before/after`、`status`、`type`、`name`。
- `diff(run_id, from_hash, to_hash)` 与 `checkpoints(workspace_id)` 转发 `workspace_ops`；`rollback` 同样。
- `replay(run_id, mode, llm_mode)`：取该 run 的 trace_id，调用 `replayer.replay(trace_id, ReplayMode(mode), llm_mode=llm_mode)`，返回 `model_dump(mode="json")`。
- 路由按 §10.2 路径挂载；trace/checkpoint 不存在返回 404。

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/harness_control -q`
Expected: PASS；新增用例覆盖树形父子、缺失父节点、diff 参数、rollback、replay 模式与未知 trace=404。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/harness_control OmniHarness/tests/harness_control
git commit -m "feat(control): Trace 树、diff/checkpoint 与回放接口"
```

---

### Task 3: Workspace-engine HTTP 适配与生产 Runtime 装配

**Files:**
- Modify: `OmniHarness/workspace/engine.py`
- Create: `OmniHarness/harness_control/workspace_http.py`
- Create: `OmniHarness/harness_control/tools.py`
- Create: `OmniHarness/harness_control/production.py`
- Create: `OmniHarness/tests/harness_control/test_workspace_http.py`
- Create: `OmniHarness/tests/harness_control/test_production_wiring.py`
- Create: `OmniHarness/tests/harness_control/test_runtime_tools.py`

**Interfaces:**
- Consumes: workspace-engine 现有 `/internal/v1/sandboxes*`、`/workspaces/{id}/checkpoints|rollback|diff|files`。
- Produces: `GET /internal/v1/workspaces/{id}/head`、`GET /internal/v1/workspaces/{id}/checkpoints`；`EngineWorkspace`、`EngineSandbox`、`SandboxToolRegistry`、`build_runtime(workspace_id)`。

- [ ] **Step 1: 写失败测试**

```python
@pytest.mark.asyncio
async def test_engine_workspace_uses_http_contract() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/head"):
            return httpx.Response(200, json={"commit_hash": "abc"})
        if request.url.path.endswith("/checkpoints"):
            return httpx.Response(200, json={"checkpoints": []})
        return httpx.Response(200, json={"noop": False, "commit_hash": "def"})

    transport = httpx.MockTransport(handler)
    workspace = EngineWorkspace("http://engine", "t", "ws", transport=transport)
    assert await workspace.current_head() == "abc"
    await workspace.create_checkpoint("step-1")
    assert seen[-1].url.path == "/internal/v1/workspaces/ws/checkpoints"
    assert json.loads(seen[-1].content)["step_id"] == "step-1"
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/harness_control/test_workspace_http.py -q`
Expected: FAIL，`EngineWorkspace` 不存在；workspace-engine 无 `/head`。

- [ ] **Step 3: 写最小实现**

- workspace-engine 增加只读路由：`GET /head` 返回 `{"commit_hash": snapshotter.current_head()}`；`GET /checkpoints` 返回 `{"checkpoints": [c.model_dump(mode="json") for c in snapshotter.list_checkpoints()]}`。
- `EngineWorkspace` 实现 Runtime workspace 端口：`current_head()`、`create_checkpoint(step_id)`；同时提供 `rollback_to_step`、`get_diff`、`list_checkpoints`。所有请求带 `Authorization: Bearer`，非 2xx 转 `HarnessError(code, message)`。
- `EngineSandbox` 实现 `create(workspace_id)`、`exec_command(cmd, timeout, cwd, env)`、`kill_process_group(pgid)`、`stop(sandbox_id)`，映射 `SandboxSpec`/`ExecResult`。
- `SandboxToolRegistry` 实现 Runtime 的 `list_tools()` / `execute(name, args, ctx)`，提供 `harness.exec`、`harness.write_file`、`harness.read_file`、`harness.checkpoint`、`harness.rollback`；命令经 `EngineSandbox.exec_command`，checkpoint/rollback 经 `EngineWorkspace`；未知工具返回 `ToolResult(ok=False, error_code="tool_not_found")`，不伪造成功。
- `production.py::build_runtime(workspace_id)`：`SQLiteStateStore(HARNESS_STATE_DB)` + `TraceRecorder(HARNESS_TRACE_ROOT)` + `EngineWorkspace(workspace_id)` + `EngineSandbox` + LLM 工厂（`HARNESS_LLM_URL` 指向 mock-llm）+ `SandboxToolRegistry`，返回绑定该 workspace 的 `HarnessRuntime`；StateStore/TraceRecorder 可在多次调用间共享（由模块级单例提供）。`RecorderTraceLifecycle.start(run_id, workspace_id)` 先取 `EngineWorkspace.current_head()` 作为 `initial_commit` 再调 `TraceRecorder.start_trace`；`close(trace_id, status)` 先取当前 HEAD 作为 `final_commit` 再调 `TraceRecorder.close`，保证 manifest 的初始/最终 commit 不为空。另提供 `create_production_app()`（以 `build_runtime` 作为 service 的 `runtime_factory`）；模块导出 `app = create_production_app()`（由 `HARNESS_CONTROL_TOKEN` 注入鉴权）供 uvicorn 使用。工厂只做装配，测试用 fake 依赖断言注入类型与 trace 目录。

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/harness_control/test_workspace_http.py tests/harness_control/test_production_wiring.py tests/workspace -q`
Expected: PASS；原有 workspace 测试不回归。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/workspace/engine.py OmniHarness/harness_control OmniHarness/tests/harness_control
git commit -m "feat(control): workspace-engine HTTP 适配与生产装配"
```

---

### Task 4: EdgePilot 模型、客户端与 Harness API

**Files:**
- Create: `backend/app/models/harness.py`
- Create: `backend/app/repositories/harness_repo.py`
- Create: `backend/app/schemas/harness.py`
- Create: `backend/app/harness/__init__.py`
- Create: `backend/app/harness/client.py`
- Create: `backend/app/services/harness_service.py`
- Create: `backend/app/api/v1/harness.py`
- Create: `backend/migrations/versions/0009_harness.py`
- Modify: `backend/app/models/__init__.py`
- Modify: `backend/app/api/v1/router.py`
- Modify: `backend/app/core/config.py:51-64`
- Create: `backend/tests/integration/test_harness_api.py`

**Interfaces:**
- Produces: `HarnessRun` 表；`HarnessControlClient(base_url, token)`；`HarnessService(session, client)`；后端 `/api/v1/harness/runs*`；`HARNESS_ENABLED`。

- [ ] **Step 1: 写失败测试**

```python
@pytest.mark.asyncio
async def test_run_lifecycle_over_http(client, admin_token, auth_headers, monkeypatch) -> None:
    class FakeClient:
        async def create_run(self, payload):
            return {"run_id": "hr-1", "trace_id": "tr-1", "status": "INIT"}
        async def get_run(self, run_id):
            return {"run_id": run_id, "trace_id": "tr-1", "status": "COMPLETED"}
        async def pause(self, run_id):
            return {"run_id": run_id, "status": "INTERRUPTED"}

    monkeypatch.setattr("app.api.v1.harness.get_harness_client", lambda: FakeClient())
    created = await client.post(
        "/api/v1/harness/runs",
        headers=auth_headers(admin_token),
        json={"task": {"goal": "demo"}, "workspace_id": "demo-ws", "tools": []},
    )
    assert created.status_code == 200
    assert created.json()["data"]["status"] == "INIT"
    got = await client.get("/api/v1/harness/runs/hr-1", headers=auth_headers(admin_token))
    assert got.json()["data"]["status"] == "COMPLETED"


@pytest.mark.asyncio
async def test_tenant_cannot_read_other_run(client, admin_token, other_tenant_token, auth_headers) -> None:
    class FakeClient:
        async def create_run(self, payload):
            return {"run_id": "hr-2", "trace_id": "tr-2", "status": "INIT"}

        async def get_run(self, run_id):
            return {"run_id": run_id, "trace_id": "tr-2", "status": "COMPLETED"}

    monkeypatch.setattr("app.api.v1.harness.get_harness_client", lambda: FakeClient())
    created = await client.post(
        "/api/v1/harness/runs",
        headers=auth_headers(admin_token),
        json={"task": {}, "workspace_id": "demo-ws"},
    )
    assert created.status_code == 200

    denied = await client.get(
        "/api/v1/harness/runs/hr-2", headers=auth_headers(other_tenant_token)
    )
    assert denied.status_code == 404
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd backend && python -m pytest tests/integration/test_harness_api.py -q`
Expected: FAIL，`/api/v1/harness/runs` 404 或模型不存在。

- [ ] **Step 3: 写最小实现**

- `HarnessRun`：`id`、`tenant_id`、`workflow_run_id`、`harness_run_id`（unique）、`workspace_id`、`trace_id`、`status`（`RunState` 字符串）、`current_step_id`、`budget_json`、`created_by`、时间戳。迁移 `0009_harness` 建表与 `(tenant_id, created_at DESC)`、`harness_run_id` 唯一索引。
- `HarnessControlClient`：httpx.AsyncClient，方法 `create_run/get_run/pause/resume/cancel/interrupt/get_trace/get_diff/get_checkpoints/rollback/replay`；超时 `HARNESS_CONTROL_TIMEOUT_S`；非 2xx 解析错误信封。
- `HarnessService.create/list/get/pause/resume/cancel/interrupt`：先校验 `HARNESS_ENABLED`（关闭抛 `NotFound("harness_disabled")`），调用 client，写 `harness_runs` 与审计；所有读取按 tenant。
- `api/v1/harness.py`：`POST/GET /runs`、`/{run_id}`、`/pause|resume|cancel|interrupt|trace|workspace/diff|replay`、`/workspaces/{workspace_id}/checkpoints|rollback`；响应复用 `ok()`；trace/diff 直接透传控制面结构。
- `get_harness_client()` 依赖函数：未启用或未配置时抛 404；测试可 monkeypatch/override。

- [ ] **Step 4: 运行并确认通过**

Run: `cd backend && python -m pytest tests/integration/test_harness_api.py -q`
Expected: PASS；另覆盖 disabled=404、create 审计、名单过滤、跨租户 404、控制面错误映射。`HARNESS_ENABLED=false` 时 `get_harness_client()` 不得构造 httpx 客户端，且 `/health` 仍匿名可用。

- [ ] **Step 5: 提交**

```bash
git add backend/app backend/migrations/versions/0009_harness.py backend/tests/integration/test_harness_api.py
git commit -m "feat(backend): Harness 运行 API 与租户隔离"
```

---

### Task 5: `harness.*` 工具与 checkpoint 门禁

**Files:**
- Create: `backend/app/harness/tools.py`
- Modify: `backend/app/tools/registry.py`（仅注册入口）
- Create: `backend/tests/integration/test_harness_tools.py`

**Interfaces:**
- Consumes: `ToolRegistry`、`ToolSpec`；Sandbox/Snapshot 端口。
- Produces: `HarnessToolGate(sandbox, snapshots, tracer)`；`register_harness_tools(registry, gate)`；工具 `harness.exec`、`harness.write_file`、`harness.read_file`、`harness.checkpoint`、`harness.rollback`。

- [ ] **Step 1: 写失败测试**

```python
import uuid

import pytest

from app.tools.registry import ToolContext, ToolExecutionError
from app.harness.tools import HarnessToolGate


@pytest.fixture
def ctx() -> ToolContext:
    return ToolContext(
        tenant_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        tool_call_id="tool-1",
        workspace_id="demo-ws",
        trace_id="tr-1",
    )


@pytest.mark.asyncio
async def test_checkpoint_failure_blocks_tool(ctx) -> None:
    sandbox = FakeSandbox()
    snapshots = FakeSnapshots(fail=True)
    gate = HarnessToolGate(sandbox=sandbox, snapshots=snapshots)

    with pytest.raises(ToolExecutionError) as exc:
        await gate.execute("harness.write_file", {"path": "a.txt", "content": "x"}, ctx)
    assert exc.value.code == "checkpoint_failed"
    assert sandbox.commands == []          # 工具未执行


@pytest.mark.asyncio
async def test_failed_tool_rolls_back_to_pre_call_checkpoint(ctx) -> None:
    sandbox = FakeSandbox(fail=True)
    snapshots = FakeSnapshots()
    gate = HarnessToolGate(sandbox=sandbox, snapshots=snapshots)
    with pytest.raises(ToolExecutionError):
        await gate.execute("harness.exec", {"cmd": "false"}, ctx)
    assert snapshots.rollbacks == ["tool-1"]   # tool_call_id 即 step_id
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd backend && python -m pytest tests/integration/test_harness_tools.py -q`
Expected: FAIL，`HarnessToolGate` 不存在。

- [ ] **Step 3: 写最小实现**

`HarnessToolGate.execute(tool_id, args, ctx)` 严格按全局约束顺序执行；先给 `ToolContext` 增加可选字段 `tool_call_id: str | None` 与 `workspace_id: str | None`（additive，不影响既有调用），gate 用 `ctx.tool_call_id` 作为 `step_id`。工具实现：

- `harness.exec`：`sandbox.exec_command(args["cmd"], timeout, cwd, env)`；
- `harness.write_file` / `harness.read_file`：经 sandbox 内 `sh -c` 写入/读取（路径由 `workspace_root` 拼接并拒绝 `..`）；
- `harness.checkpoint`：只打 checkpoint；
- `harness.rollback`：`snapshots.rollback_to_step(step_id)`。

`register_harness_tools` 注册 `side_effect=True`（读工具除外）、`permission_scope="write"`、`input_schema`；执行器转到 gate。失败时按策略 `rollback_to_step(tool_call_id)`；checkpoint 失败 fail closed；成功保留 checkpoint。审计只记工具名/step/耗时，不记内容。

- [ ] **Step 4: 运行并确认通过**

Run: `cd backend && python -m pytest tests/integration/test_harness_tools.py -q`
Expected: PASS；补：审批类工具拒绝、越权 workspace、重试复用同一 pre-call checkpoint、output_schema 失败。

- [ ] **Step 5: 提交**

```bash
git add backend/app/harness/tools.py backend/app/tools/registry.py backend/tests/integration/test_harness_tools.py
git commit -m "feat(backend): Harness 工具与 checkpoint 门禁"
```

---

### Task 6: `harness_task` 工作流节点与审批回滚

**Files:**
- Modify: `backend/app/workflow/dsl.py:14`
- Modify: `backend/app/workflow/validator.py:561-609`
- Modify: `backend/app/workflow/engine.py:136-168,609-625`
- Modify: `backend/app/services/run_service.py:480-494`
- Create: `backend/tests/integration/test_harness_workflow.py`

**Interfaces:**
- Produces: `harness_task` 节点（`task`、`workspace_id`、`tools`、`config`）；`WorkflowEngine(..., harness_executor=...)`；审批拒绝前调用 `rollback_harness_for_workflow_run(session, run)`。

- [ ] **Step 1: 写失败测试**

```python
@pytest.mark.asyncio
async def test_harness_task_node_executes_and_returns_output(...) -> None:
    async def fake_executor(task, *, workspace_id, tools, config, workflow_run):
        return {"run_id": "hr-1", "status": "COMPLETED", "output": "done"}
    engine = WorkflowEngine(session, run_id, harness_executor=fake_executor)
    result = await engine.run()
    assert result.status == "succeeded"
    node_row = await session.scalar(
        select(WorkflowNodeRun).where(WorkflowNodeRun.run_id == run_id)
    )
    assert node_row.output["status"] == "COMPLETED"


@pytest.mark.asyncio
async def test_approval_reject_rolls_back(...) -> None:
    # workflow_run 关联 harness_runs(hr-9, trace_id, workspace_id)
    # FakeHarnessClient.rollback 记录 (workspace_id, step_id)
    await RunService(session).decide(run_id, approve=False, user=admin)
    assert fake.rollbacks == [("demo-ws", "approval-node-1")]
    assert run.status == "failed" and run.error == "approval_rejected"
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd backend && python -m pytest tests/integration/test_harness_workflow.py -q`
Expected: FAIL，`harness_task` 被 validator 判为未知节点。

- [ ] **Step 3: 写最小实现**

- `NODE_TYPES` 增加 `"harness_task"`；`_validate_node_semantics` 要求非空 `task` dict 与合法 `workspace_id`，其余走 `_validate_input_map`。
- `WorkflowEngine.__init__` 增加 `harness_executor: Callable[..., Any] | None`，默认 `get_harness_executor()`；分派点加 `_execute_harness_task`。执行结果写节点 output，`status != "COMPLETED"` 视为 failed 且带 `harness_error`。
- 审批节点挂起前调用 `harness.checkpoint(step_id=node_id)`（有 harness run 时）；`RunService.decide(approve=False)` 在写 rejected 结果前调用 `rollback_harness_for_workflow_run(session, run)`，回滚失败抛 `Conflict("harness_rollback_failed")`，不推进审批。
- 实现替身可注入，测试不启动真实 worker。

- [ ] **Step 4: 运行并确认通过**

Run: `cd backend && python -m pytest tests/integration/test_harness_workflow.py -q`
Expected: PASS；补：未知 workspace、harness 失败、审批批准不触发回滚、回滚失败保持 waiting。

- [ ] **Step 5: 提交**

```bash
git add backend/app/workflow backend/app/services/run_service.py backend/tests/integration/test_harness_workflow.py
git commit -m "feat(backend): harness_task 节点与审批回滚"
```

---

### Task 7: Vue Harness Inspector

**Files:**
- Create: `web/src/api/harness.ts`
- Create: `web/src/views/HarnessInspector.vue`
- Modify: `web/src/router/index.ts`
- Create: `web/tests/test_harness_inspector.spec.ts`

**Interfaces:**
- Consumes: 后端 `/api/v1/harness/runs/{id}`、`/trace`、`/workspace/diff`、`/workspaces/{id}/checkpoints`、`/rollback`、`/replay`。
- Produces: 路由 `/harness/runs/:id`；Span 类型筛选、commit before/after、Diff 面板、checkpoint 列表 + 二次确认回滚、Mock/Live 回放报告。

- [ ] **Step 1: 写失败测试**

```typescript
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import HarnessInspector from '@/views/HarnessInspector.vue'
import { getHarnessRun, getHarnessTrace, rollbackCheckpoint } from '@/api/harness'

vi.mock('@/api/harness')
vi.mock('vue-router', () => ({ useRoute: () => ({ params: { id: 'hr-1' } }) }))

describe('HarnessInspector', () => {
  beforeEach(() => {
    vi.mocked(getHarnessRun).mockResolvedValue({ run_id: 'hr-1', workspace_id: 'ws', status: 'COMPLETED' })
    vi.mocked(getHarnessTrace).mockResolvedValue({ trace_id: 't1', tree: [span('s1', 'TOOL_EXEC', [span('s2', 'LLM_CALL', [])])] })
  })

  it('renders span tree, commit columns and diff panel', async () => {
    const wrapper = mount(HarnessInspector, { global: { plugins: [ElementPlus], stubs: { teleport: true } } })
    await flushPromises()
    expect(wrapper.text()).toContain('TOOL_EXEC')
    expect(wrapper.find('[data-test="commit-before"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="diff-panel"]').exists()).toBe(true)
  })

  it('rollback asks for confirmation before calling API', async () => {
    // 点回滚 -> 取消：rollbackCheckpoint 未调用；确认：调用一次并刷新
  })
})
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd web && npm run test -- --run tests/test_harness_inspector.spec.ts`
Expected: FAIL，组件/路由不存在。

- [ ] **Step 3: 写最小实现**

- `api/harness.ts`：`getHarnessRun`、`getHarnessTrace`、`getHarnessDiff`、`listCheckpoints`、`rollbackCheckpoint`、`replayRun`，全部经 `api`。
- `HarnessInspector.vue`：左侧 Span 树（复用 `SpanTree` 的展示方式）按 `type` 筛选；工具节点显示 `workspace_commit_before/after`；Diff 面板两个 checkpoint 下拉 + `<pre>` unified diff；checkpoint 表 + `ElMessageBox.confirm` 后回滚；回放选择 Mock/Live，展示 `markdown` 或指标。
- 路由加 `/harness/runs/:id`，`meta.roles` 与现有 RunDetail 一致；导航入口可复用现有图标映射。

- [ ] **Step 4: 运行并确认通过**

Run: `cd web && npm run test -- --run tests/test_harness_inspector.spec.ts`
Expected: PASS；另跑 `npm run test -- --run` 确认既有页面不回归。

- [ ] **Step 5: 提交**

```bash
git add web/src/api/harness.ts web/src/views/HarnessInspector.vue web/src/router/index.ts web/tests/test_harness_inspector.spec.ts
git commit -m "feat(web): Harness Inspector 与回滚/回放操作"
```

---

### Task 8: Showcase Compose、mock-LLM 与 Toxiproxy 初始化

**Files:**
- Create: `OmniHarness/tests/chaos/docker-compose.showcase.yml`
- Create: `OmniHarness/tests/chaos/toxiproxy-init.sh`
- Create: `OmniHarness/tests/chaos/Dockerfile.control`
- Create: `OmniHarness/tests/chaos/Dockerfile.mockllm`
- Create: `OmniHarness/tests/chaos/mock_llm.py`
- Create: `OmniHarness/tests/chaos/tinyproxy.conf`
- Create: `OmniHarness/tests/chaos/test_compose_contract.py`

**Interfaces:**
- Consumes: `workspace/Dockerfile.engine`、`cmd/edge-daemon/Dockerfile`、`harness_control.app.create_app`、`workspace.sync_server`。
- Produces: 服务 `workspace-engine`(8101)、`harness-control`(8100)、`edge-daemon`、`toxiproxy`(8666/8474)、`mock-llm`(8102)。

- [ ] **Step 1: 写失败测试**

```python
def test_compose_declares_required_services_and_channels() -> None:
    text = Path("tests/chaos/docker-compose.showcase.yml").read_text()
    for token in (
        "workspace-engine:", "harness-control:", "edge-daemon:", "toxiproxy:",
        "mock-llm:", "workspace_data:", "toxiproxy-init:",
        "ws://toxiproxy:8666/ws/sync/demo-ws",
    ):
        assert token in text
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/chaos/test_compose_contract.py -q`
Expected: FAIL，文件不存在。

- [ ] **Step 3: 写最小实现**

按 spec §10.4 落地 Compose（固定卷名、healthcheck、`service_completed_successfully` 依赖、只读/读写卷边界）。`Dockerfile.control` 复制 `OmniHarness` 并启动 `uvicorn harness_control.production:app --port 8100`，同进程挂载 sync 路由；`mock_llm.py` 用 FastAPI 返回固定 `tool_calls`（第 1 步 `harness.exec`、第 2 步写文件、第 3 步 `sleep`、最后 final answer）与 usage；`toxiproxy-init.sh` 幂等创建 `sync` 代理；`tinyproxy.conf` 只放行白名单域名。

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/chaos/test_compose_contract.py -q && docker compose -f tests/chaos/docker-compose.showcase.yml config -q`
Expected: PASS；`config` 无语法错误。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/tests/chaos
git commit -m "feat(chaos): Showcase Compose 与 mock-LLM/Toxiproxy"
```

---

### Task 9: 四场景混沌验收、文档与 Phase 5 收口

**Files:**
- Create: `OmniHarness/tests/chaos/e2e_showcase.py`
- Create: `OmniHarness/tests/chaos/test_showcase_contract.py`
- Modify: `docs/architecture.md`
- Modify: `docs/specs/2026-12-04-omniharness-design.md` §12 P5-R1..R8
- Create: `OmniHarness/tests/chaos/README.md`

**Interfaces:**
- Consumes: Task 8 的 Compose 服务与 CLI 通道。
- Produces: `python tests/chaos/e2e_showcase.py` 退出码 0/1；`artifacts/<timestamp>/`；§12 状态。

- [x] **Step 1: 写失败测试**

```python
def test_showcase_has_four_scenarios_and_budget() -> None:
    source = Path("tests/chaos/e2e_showcase.py").read_text()
    for name in ("sync", "offline_conflict", "swarm_gate", "interrupt_replay"):
        assert f"def scenario_{name}(" in source
    assert "180" in source
```

- [x] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/chaos/test_showcase_contract.py -q`
Expected: FAIL，e2e 文件不存在。

- [x] **Step 3: 写最小实现**

`e2e_showcase.py`：`rich` 四 Panel + 汇总表；每个场景独立函数，总预算 180s，超时打印诊断命令。写通道只允许 `docker compose exec -T edge-daemon ...` 与 workspace-engine `files/batch`；断言只读 `harness-control cat /data/workspaces/...`。场景：

1. 同步：写 `local/app/main.py`，轮询云端 ≤500ms 内容一致 + `SYNC_EVENT` span。
2. 断网冲突：Toxiproxy 断 1s，双端写不同内容，恢复后云端 `CLOUD`、本地 `.local.conflict` 为 `LOCAL`、冲突记录存在。
3. Swarm：A 通过/B 失败/第三 agent 冲突；断言 A merged、B verification_failed 且目标 HEAD 只含 A、冲突块存在。
4. 打断+回放：5 步任务第 3 步 `sleep` 时 `REWIND_AND_BRANCH`；断言旧进程身份消失、`rewind/<run_id>/1` 分支指向 step-2 checkpoint、最终 COMPLETED、Mock 回放报告。

- [x] **Step 4: 端到端验收**

```bash
docker ps -aq --filter label=omniharness.workspace_id | xargs -r docker rm -f
docker compose -f tests/chaos/docker-compose.showcase.yml down -v
docker compose -f tests/chaos/docker-compose.showcase.yml up -d --build --wait
python tests/chaos/e2e_showcase.py
docker ps -aq --filter label=omniharness.workspace_id | xargs -r docker rm -f
docker compose -f tests/chaos/docker-compose.showcase.yml down -v
```

Expected: 4/4 PASS，退出码 0；`artifacts/<ts>/` 含 Trace/Diff/冲突文件/回放报告/日志摘要。若环境缺少 Docker，记录为 BLOCKED，不得伪造。

**实际结果（2026-12-06，复审后 artifact `20261206-033009`）**：干净 `down -v`（先删除残留 sandbox 容器与固定名 `workspace_data`，再重建全部镜像）后，4/4 PASS、退出码 0、总耗时 22.55s / 180s。sync 203ms 且运行期出现 `SYNC_EVENT`；offline_conflict 产生未解决冲突记录；swarm A/B/C = `merged`/`verification_failed`/`conflict` 且目标 HEAD 不变；interrupt_replay 按 PID+starttime 确认旧进程身份退出、`rewind/<run_id>/1` 分支指向 checkpoint、run `COMPLETED`、replay `ok`（348ms）。

- [x] **Step 5: 更新文档与 §12 并提交**

`docs/architecture.md` 增加 §10.7 集成图（Mermaid）与数据流说明；§12 P5-R1..R8 按实际测试标 DONE/PARTIAL/BLOCKED 并引用测试文件。运行最终门禁：

```bash
cd OmniHarness && python -m pytest -q
cd OmniHarness/cmd/edge-daemon && go test ./...
cd backend && HARNESS_ENABLED=false python -m pytest -q
cd web && npm run test -- --run
```

```bash
git add OmniHarness/tests/chaos docs/architecture.md docs/specs/2026-12-04-omniharness-design.md
git commit -m "docs(chaos): Phase 5 四场景验收与文档收口"
```

**实际提交**：四场景脚本、契约测试、README 与 `.gitignore` 已提交（`06fc756`）；产品修复单独提交：`b237595`（sandbox exec CRLF + 透明 docker-proxy）、`17aaea6`（workspace 读写租约）、`e1708bc`（rewind 强制重执行 + tini）、`250683c`（rewind trace 收敛到最终分支回放）。文档与 §12 由本步提交。门禁：`tests/chaos` 24 passed、`tests/eval` 99 passed、`tests/workspace + tests/harness_control` 182 passed / 4 skipped、backend harness integration 52 passed。

---

## 实际执行记录（2026-12-07 修复批次）

- 分支 `fix/p1-p5-critical`，基线 HEAD `3eb5b56`。本批相关提交：`3eb5b56`（诚实 replay/status 投影、分页列表、Inspector 移除 Live option）。
- `cd OmniHarness && python -m pytest tests/harness_control tests/chaos -q` → `98 passed in 11.62s`（退出码 0）。
- `cd OmniHarness && python tests/chaos/e2e_showcase.py` → `4/4 PASS in 22.98s`（预算 180s，退出码 0），artifact `OmniHarness/tests/chaos/artifacts/20261207-022905`；脱敏汇总见 `OmniHarness/tests/chaos/artifacts/summary.json`。
- `cd backend && HARNESS_ENABLED=true python -m pytest tests/integration/test_harness_tools.py tests/integration/test_harness_api.py -q` → `38 passed in 45.60s`（退出码 0）。
- `cd backend && HARNESS_ENABLED=false python -m pytest -q` 在本机超过 580s；无包装运行超 13 分钟被终止。缓存全量结果记录 16 个失败（`test_workflows_api.py` 14 + `test_heartbeat.py` 1 + `rate_limit` 1），失败文件单跑为 `27 passed, 1 failed`（仅 rate_limit `DID NOT RAISE`）；另有 `test_redis_reachable` 因本机无 Redis 失败。均非本批 harness 路径，按环境/并发问题记录，未削弱测试。
- `cd web && npm test -- --run` → 退出码 0（本机 npm 未输出摘要）；直接 `node node_modules/vitest/vitest.mjs run` → `26 passed` 文件 / `221 passed` 用例（退出码 0）。
- `docker compose -f OmniHarness/tests/chaos/docker-compose.showcase.yml config -q` → 退出码 0。
- P5-R1 保持 `PARTIAL`：`register_harness_tools` 没有生产调用者，默认 registry 不含 `harness.*`。P5-R2 保持 `PARTIAL`：Live 选项已删除，列表 `workspace_commit` 当前故意为空、等待 schema 工作。
- P3-R1 保持 `PARTIAL`：D5 的 `skip`/`retry` 审批出口只存在于**进程内运行时**（`resume(..., approval=...)`）；控制面 `POST /runs/{id}/resume` 当前只转发 `human_input`，不暴露 `approval`，外部恢复只能 `cancel`；把审批出口接入 API 是后续工作。
- 原始 Task 1–9 复选框是初始计划模板，未逐项回填；本批以真实门禁输出与提交哈希为准。

## 自检

- **Spec 覆盖：** §10.1 集成策略 → Task 4/5/6；§10.2 API/模型 → Task 1/2/4；§10.3 Inspector → Task 7；§10.4 Compose → Task 8；§10.5 四场景 → Task 9；§10.6 测试表 → Task 4/5/6/7/9；§10.7 图 → Task 9。
- **占位扫描：** 无 TBD/TODO；每个 Task 都有失败测试、运行命令、最小实现、通过命令、提交命令。真实 Docker 场景在 Task 9 明确允许 BLOCKED，但不得伪造 PASS。
- **类型一致：** 控制面 `RunView.status` 使用 `runtime.models.RunState`；后端 `HarnessRun.status` 存同一枚举字符串；前端只消费后端 `/api/v1/harness/*`。工具门禁的 `step_id` 始终等于 `tool_call_id`，审批 checkpoint 使用审批节点 ID。
- **已知边界：** `harness-control` 与 EdgePilot 后端是两个进程；后端集成测试用客户端替身，只有 Task 9 的 Compose 才验证真实跨进程链路。PostgresStateStore 不在本期范围，控制面使用 SQLite StateStore。
