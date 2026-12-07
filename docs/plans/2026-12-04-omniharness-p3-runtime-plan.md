# Phase 3 · Runtime 状态机、双工打断与预算熔断实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 交付可崩溃恢复的事件溯源 Runtime、幂等工具调用、暂停/恢复/取消、双工打断（追加/回滚分支）、预算与死循环熔断、上下文压缩。

**Architecture:** `HarnessRuntime` 只通过 `StateStore`、`LLMProtocol`、`ToolRegistryProtocol`、`WorkspacePort`、`SandboxPort` 工作；每个状态迁移与工具调用先写事件，再执行副作用；`DuplexInterruptController` 用每 run 高优先级队列取消当前 Task 并按意图选择 `APPEND_CONSTRAINT` 或 `REWIND_AND_BRANCH`。

**Tech Stack:** Python 3.11、asyncio、Pydantic v2、SQLite WAL、pytest-asyncio。

**Spec:** `docs/specs/2026-12-04-omniharness-design.md`

## Global Constraints

- 所有状态迁移与工具调用参数必须持久化；事件永不更新/删除。
- `cancel` 从任意活动态直达 `FAILED(error_code="cancelled")`；`pause` 记录 `previous_state`。
- 非幂等工具幂等键：`sha256(run_id + step_id + tool_name + canonical_json(args))`。
- 预算默认：60k tokens、300s、50 次工具、连续 3 次相似工具熔断（ratio ≥0.90）。
- 上下文压缩保留 system + 最近 6 轮，原始输出落 `<workspace>/.harness_logs/`。
- 测试遵守 spec §5.11：只测 `HarnessRuntime`/`DuplexInterruptController`/`BudgetGuard`/`ContextCompactor` 公开 Seam；只替身 LLM/Tool/Clock 边界。
- 每个 Task 结束必须提交。

## 文件结构

| 文件 | 责任 | 动作 |
|---|---|---|
| `OmniHarness/runtime/models.py` | 状态、消息、结果、配置模型 | 新建 |
| `OmniHarness/runtime/state_store.py` | StateStore 协议 + SQLite 实现 | 新建 |
| `OmniHarness/runtime/engine.py` | `HarnessRuntime` 执行循环 | 新建 |
| `OmniHarness/runtime/governance.py` | `BudgetGuard` + `ContextCompactor` | 新建 |
| `OmniHarness/runtime/barge_in.py` | `DuplexInterruptController` | 新建 |
| `OmniHarness/tests/runtime/test_state_machine.py` | 五步状态机 | 新建 |
| `OmniHarness/tests/runtime/test_crash_resume.py` | 崩溃恢复 | 新建 |
| `OmniHarness/tests/runtime/test_pause_resume_cancel.py` | 暂停/恢复/取消 | 新建 |
| `OmniHarness/tests/runtime/test_idempotency.py` | 幂等工具 | 新建 |
| `OmniHarness/tests/runtime/test_governance.py` | 预算/熔断 | 新建 |
| `OmniHarness/tests/runtime/test_compaction.py` | 上下文压缩 | 新建 |
| `OmniHarness/tests/runtime/test_barge_in.py` | 双工打断 | 新建 |
| `OmniHarness/tests/runtime/test_interrupt_contract.py` | 契约一致性 | 新建 |

AC 覆盖：S7 → Task 8；P3-R1–R13 → Task 1–9；§8.10 Mermaid → Task 9。

---

### Task 1: 状态模型、事件表与 SQLite StateStore

**Files:**
- Create: `OmniHarness/runtime/__init__.py`
- Create: `OmniHarness/runtime/models.py`
- Create: `OmniHarness/runtime/state_store.py`
- Create: `OmniHarness/tests/runtime/test_state_store.py`

**Interfaces:**
- Consumes: 无
- Produces: `RunState`、`RunResult`、`RuntimeConfig`、`Message`、`ToolSpec`、`ToolResult`、`LLMResponse`；`StateStore` 协议与 `SQLiteStateStore`。

- [ ] **Step 1: 写失败测试**

```python
from pathlib import Path

from runtime.state_store import SQLiteStateStore


def test_append_and_load_events(tmp_path: Path) -> None:
    store = SQLiteStateStore(tmp_path / "state.db")
    seq = store.append_event("run-1", "RUN_CREATED", {"task": {"goal": "x"}})
    events = store.load_events("run-1")
    assert seq == 1
    assert events[0]["type"] == "RUN_CREATED"
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/runtime/test_state_store.py -q`
Expected: FAIL，`ModuleNotFoundError: runtime.state_store`。

- [ ] **Step 3: 写最小实现**

`runtime/models.py`：

```python
from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class HarnessError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False, detail: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.detail = detail or {}


class RunState(str, Enum):
    INIT = "INIT"
    PLANNING = "PLANNING"
    EXECUTING_TOOL = "EXECUTING_TOOL"
    OBSERVING = "OBSERVING"
    INTERRUPTED = "INTERRUPTED"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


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
    idempotent_reused: bool = False


class RuntimeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_steps: int = 100
    approval_required: bool = False
    budget: dict | None = None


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
```

`runtime/state_store.py`：

```python
from __future__ import annotations

import asyncio
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol


class StateStore(Protocol):
    def append_event(self, run_id: str, event_type: str, payload: dict) -> int: ...
    def load_events(self, run_id: str, after_seq: int = 0) -> list[dict]: ...
    def save_snapshot(self, run_id: str, seq: int, state: dict, workspace_commit: str | None) -> None: ...
    def load_latest_snapshot(self, run_id: str) -> dict | None: ...
    def get_idempotent(self, key: str) -> dict | None: ...
    def put_idempotent(self, key: str, run_id: str, step_id: str, status: str, result: dict | None) -> None: ...


class SQLiteStateStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS run_events (
              event_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, seq INTEGER NOT NULL,
              type TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL,
              UNIQUE(run_id, seq)
            );
            CREATE TABLE IF NOT EXISTS run_snapshots (
              run_id TEXT NOT NULL, seq INTEGER NOT NULL, state_json TEXT NOT NULL,
              workspace_commit TEXT, created_at TEXT NOT NULL, PRIMARY KEY(run_id, seq)
            );
            CREATE TABLE IF NOT EXISTS idempotency_keys (
              key TEXT PRIMARY KEY, run_id TEXT NOT NULL, step_id TEXT NOT NULL,
              status TEXT NOT NULL, result_json TEXT,
              created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            """
        )

    def append_event(self, run_id: str, event_type: str, payload: dict) -> int:
        import json
        seq = self.conn.execute("SELECT COALESCE(MAX(seq),0)+1 FROM run_events WHERE run_id=?", (run_id,)).fetchone()[0]
        self.conn.execute(
            "INSERT INTO run_events VALUES (?,?,?,?,?,?)",
            (str(uuid.uuid4()), run_id, seq, event_type, json.dumps(payload), datetime.now(timezone.utc).isoformat()),
        )
        self.conn.commit()
        return seq

    def load_events(self, run_id: str, after_seq: int = 0) -> list[dict]:
        import json
        rows = self.conn.execute(
            "SELECT seq,type,payload_json FROM run_events WHERE run_id=? AND seq>? ORDER BY seq",
            (run_id, after_seq),
        ).fetchall()
        return [{"seq": seq, "type": kind, "payload": json.loads(payload)} for seq, kind, payload in rows]
```

```python
    def save_snapshot(self, run_id: str, seq: int, state: dict, workspace_commit: str | None) -> None:
        import json
        self.conn.execute(
            "INSERT OR REPLACE INTO run_snapshots VALUES (?,?,?,?,?)",
            (run_id, seq, json.dumps(state), workspace_commit, datetime.now(timezone.utc).isoformat()),
        )
        self.conn.commit()

    def load_latest_snapshot(self, run_id: str) -> dict | None:
        import json
        row = self.conn.execute(
            "SELECT state_json FROM run_snapshots WHERE run_id=? ORDER BY seq DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def get_idempotent(self, key: str) -> dict | None:
        import json
        row = self.conn.execute(
            "SELECT status,result_json FROM idempotency_keys WHERE key=?",
            (key,),
        ).fetchone()
        if not row:
            return None
        return {"status": row[0], "result": json.loads(row[1]) if row[1] else None}

    def put_idempotent(self, key: str, run_id: str, step_id: str, status: str, result: dict | None) -> None:
        import json
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "INSERT OR REPLACE INTO idempotency_keys VALUES (?,?,?,?,?,?,?)",
            (key, run_id, step_id, status, json.dumps(result) if result is not None else None, now, now),
        )
        self.conn.commit()
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/runtime/test_state_store.py -q`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/runtime OmniHarness/tests/runtime/test_state_store.py
git commit -m "feat(runtime): 事件表与 SQLite StateStore"
```

---

### Task 2: HarnessRuntime 五步执行循环

**Files:**
- Create: `OmniHarness/runtime/engine.py`
- Create: `OmniHarness/tests/runtime/test_state_machine.py`
- Create: `OmniHarness/tests/runtime/support.py`

**Interfaces:**
- Consumes: Task 1 的 `StateStore`、`models`。
- Produces: `HarnessRuntime(store, llm, tools, workspace, sandbox, budget=None, tracer=None)`；`start(task, config, run_id=None)`、`status(run_id)`。

- [ ] **Step 1: 写失败测试**

`tests/runtime/support.py`：

```python
from runtime.models import LLMResponse, ToolResult


class ScriptedLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self.responses = responses
        self.calls: list[list] = []

    async def complete(self, messages, tools, *, run_id: str, step_id: str) -> LLMResponse:
        self.calls.append(messages)
        return self.responses.pop(0)


class FakeTools:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def list_tools(self, agent_tools=None):
        return []

    async def execute(self, name: str, args: dict, ctx):
        self.calls.append(name)
        return ToolResult(ok=True, data={"name": name})
```

`tests/runtime/test_state_machine.py`：

```python
import pytest

from runtime.engine import HarnessRuntime
from runtime.state_store import SQLiteStateStore
from tests.runtime.support import FakeTools, ScriptedLLM
from runtime.models import LLMResponse, RunState


@pytest.mark.asyncio
async def test_completes_five_step_task(tmp_path) -> None:
    responses = [
        LLMResponse(tool_calls=[{"id": f"c{i}", "name": "echo", "arguments": {"i": i}}])
        for i in range(5)
    ] + [LLMResponse(content="done")]
    llm = ScriptedLLM(responses)
    tools = FakeTools()
    runtime = HarnessRuntime(
        store=SQLiteStateStore(tmp_path / "state.db"),
        llm=llm,
        tools=tools,
        workspace=object(),
        sandbox=object(),
    )
    result = await runtime.start({"goal": "five steps"})
    assert result.status == RunState.COMPLETED
    assert result.tool_calls == 5
    assert tools.calls == ["echo"] * 5
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/runtime/test_state_machine.py -q`
Expected: FAIL，`ModuleNotFoundError: runtime.engine`。

- [ ] **Step 3: 写最小实现**

`runtime/engine.py`：

```python
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from .models import LLMResponse, RunResult, RunState, RuntimeConfig
from .state_store import StateStore


class HarnessRuntime:
    def __init__(self, store: StateStore, llm, tools, workspace, sandbox, *, budget=None, compactor=None, tracer=None) -> None:
        self.store = store
        self.llm = llm
        self.tools = tools
        self.workspace = workspace
        self.sandbox = sandbox
        self.budget = budget
        self.compactor = compactor
        self.tracer = tracer
        self._current: dict[str, RunState] = {}

    async def status(self, run_id: str) -> RunState:
        return self._current.get(run_id, RunState.INIT)

    async def start(self, task: dict, config: RuntimeConfig | None = None, *, run_id: str | None = None) -> RunResult:
        run_id = run_id or str(uuid.uuid4())
        trace_id = uuid.uuid4().hex
        started = datetime.now(timezone.utc)
        self.store.append_event(run_id, "RUN_CREATED", {"task": task})
        self._current[run_id] = RunState.PLANNING
        self.store.append_event(run_id, "STATE_CHANGED", {"to": RunState.PLANNING.value})
        messages = [{"role": "user", "content": task.get("goal", "")}]
        tool_calls = 0
        for step in range((config or RuntimeConfig()).max_steps):
            response: LLMResponse = await self.llm.complete(messages, [], run_id=run_id, step_id=f"{run_id}:{step}")
            self.store.append_event(run_id, "LLM_RESPONSE", {"usage": response.usage})
            if not response.tool_calls:
                self._current[run_id] = RunState.COMPLETED
                self.store.append_event(run_id, "RUN_FINISHED", {"status": "COMPLETED"})
                return RunResult(
                    run_id=run_id, trace_id=trace_id, status=RunState.COMPLETED,
                    final_output=response.content, tool_calls=tool_calls, started_at=started,
                    finished_at=datetime.now(timezone.utc),
                )
            for call in response.tool_calls:
                step_id = call.get("id") or f"{run_id}:{step}"
                self._current[run_id] = RunState.EXECUTING_TOOL
                self.store.append_event(run_id, "TOOL_REQUEST", {"step_id": step_id, "name": call["name"]})
                result = await self.tools.execute(call["name"], call.get("arguments", {}), ctx={"run_id": run_id, "step_id": step_id})
                tool_calls += 1
                self._current[run_id] = RunState.OBSERVING
                self.store.append_event(run_id, "TOOL_RESULT", {"step_id": step_id, "ok": result.ok})
                messages.append({"role": "assistant", "content": None, "tool_call_id": step_id})
                messages.append({"role": "tool", "content": str(result.data)})
        self._current[run_id] = RunState.FAILED
        return RunResult(run_id=run_id, trace_id=trace_id, status=RunState.FAILED, error_code="max_steps", started_at=started)
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/runtime/test_state_machine.py -q`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/runtime/engine.py OmniHarness/tests/runtime
git commit -m "feat(runtime): 五步事件溯源执行循环"
```

---

### Task 3: 崩溃恢复与状态重放

**Files:**
- Modify: `OmniHarness/runtime/engine.py`
- Create: `OmniHarness/tests/runtime/test_crash_resume.py`

**Interfaces:**
- Produces: `HarnessRuntime.resume(run_id, human_input=None)` 从最近 snapshot + events 恢复；不重复副作用。

- [ ] **Step 1: 写失败测试**

```python
@pytest.mark.asyncio
async def test_resume_does_not_repeat_side_effect(tmp_path) -> None:
    store = SQLiteStateStore(tmp_path / "state.db")
    tools = FakeTools()
    llm = ScriptedLLM([
        LLMResponse(tool_calls=[{"id": "s1", "name": "notify", "arguments": {}}]),
        LLMResponse(content="done"),
    ])
    first = HarnessRuntime(store=store, llm=llm, tools=tools, workspace=object(), sandbox=object())
    result = await first.start({"goal": "x"})
    # 模拟崩溃后新 Runtime 实例
    llm2 = ScriptedLLM([LLMResponse(content="done")])
    second = HarnessRuntime(store=store, llm=llm2, tools=tools, workspace=object(), sandbox=object())
    await second.resume(result.run_id)
    assert tools.calls.count("notify") == 1
```

`RunResult` 已携带 `run_id`，直接使用它。

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/runtime/test_crash_resume.py -q`
Expected: FAIL，`AttributeError: resume`。

- [ ] **Step 3: 写最小实现**

在 `engine.py` 增加：

```python
    async def resume(self, run_id: str, human_input: str | None = None) -> RunResult:
        events = self.store.load_events(run_id)
        if not events:
            raise ValueError(f"run {run_id} has no events")
        done = {e["payload"].get("step_id") for e in events if e["type"] == "TOOL_RESULT"}
        self._current[run_id] = RunState.PLANNING
        # 重放已完成 step_id，跳过的工具不再执行；随后继续规划。
        return await self._continue(run_id, done, human_input)
```

`_continue` 复用 `start` 的循环，区别是对 `step_id in done` 的 tool call 直接写 `TOOL_RESULT(stale=False, replayed=True)` 并跳过 `tools.execute`。

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/runtime/test_crash_resume.py -q`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/runtime/engine.py OmniHarness/tests/runtime/test_crash_resume.py
git commit -m "feat(runtime): 崩溃恢复与事件重放"
```

---

### Task 4: pause/resume/cancel 与沙箱释放

**Files:**
- Modify: `OmniHarness/runtime/engine.py`
- Create: `OmniHarness/tests/runtime/test_pause_resume_cancel.py`

**Interfaces:**
- Produces: `pause(run_id)`、`resume(run_id, human_input)` 恢复 `previous_state`、`cancel(run_id)` 直达 `FAILED(cancelled)` 并调用 `sandbox.kill_process_group`。

- [ ] **Step 1: 写失败测试**

```python
class FakeSandbox:
    def __init__(self) -> None:
        self.killed = False

    async def kill_process_group(self, sandbox_id: str, pgid: int | None = None) -> None:
        self.killed = True


@pytest.mark.asyncio
async def test_cancel_marks_failed_and_releases_sandbox(tmp_path) -> None:
    sandbox = FakeSandbox()
    runtime = HarnessRuntime(
        store=SQLiteStateStore(tmp_path / "db"),
        llm=ScriptedLLM([]),
        tools=FakeTools(),
        workspace=object(),
        sandbox=sandbox,
    )
    await runtime.cancel("run-x")
    assert await runtime.status("run-x") == RunState.FAILED
    assert sandbox.killed is True
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/runtime/test_pause_resume_cancel.py -q`
Expected: FAIL，`AttributeError: cancel`。

- [ ] **Step 3: 写最小实现**

```python
    async def pause(self, run_id: str) -> None:
        previous = self._current.get(run_id, RunState.PLANNING)
        self._current[run_id] = RunState.INTERRUPTED
        self.store.append_event(run_id, "PAUSE", {"previous_state": previous.value})

    async def cancel(self, run_id: str, reason: str = "cancelled") -> None:
        await self.sandbox.kill_process_group("", None)
        self._current[run_id] = RunState.FAILED
        self.store.append_event(run_id, "CANCEL", {"reason": reason})
        self.store.append_event(run_id, "RUN_FINISHED", {"status": "FAILED", "error_code": "cancelled"})
```

`resume` 从最近 `PAUSE` 事件的 `previous_state` 恢复；测试断言 `resume` 后状态回到 `OBSERVING` 或 `PLANNING`。

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/runtime/test_pause_resume_cancel.py -q`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/runtime/engine.py OmniHarness/tests/runtime/test_pause_resume_cancel.py
git commit -m "feat(runtime): 暂停、恢复与取消"
```

---

### Task 5: 幂等工具调用包装器

**Files:**
- Create: `OmniHarness/runtime/idempotency.py`
- Create: `OmniHarness/tests/runtime/test_idempotency.py`

**Interfaces:**
- Produces: `IdempotentToolWrapper(registry, store).execute(run_id, step_id, tool_name, args, idempotent, force=False) -> ToolResult`；`idempotent_reused` 标记。

- [ ] **Step 1: 写失败测试**

```python
@pytest.mark.asyncio
async def test_non_idempotent_tool_runs_once() -> None:
    store = SQLiteStateStore(tmp_path / "db")
    tools = FakeTools()
    wrapper = IdempotentToolWrapper(tools, store)
    first = await wrapper.execute(run_id="r", step_id="s", tool_name="notify", args={"x": 1}, idempotent=False)
    second = await wrapper.execute(run_id="r", step_id="s", tool_name="notify", args={"x": 1}, idempotent=False)
    assert tools.calls.count("notify") == 1
    assert second.idempotent_reused is True
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/runtime/test_idempotency.py -q`
Expected: FAIL，`ModuleNotFoundError: runtime.idempotency`。

- [ ] **Step 3: 写最小实现**

```python
from __future__ import annotations

import hashlib
import json


class IdempotentToolWrapper:
    def __init__(self, registry, store) -> None:
        self.registry = registry
        self.store = store

    def _key(self, run_id: str, step_id: str, tool_name: str, args: dict) -> str:
        raw = run_id + step_id + tool_name + json.dumps(args, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()

    async def execute(self, *, run_id: str, step_id: str, tool_name: str, args: dict, idempotent: bool, force: bool = False):
        key = self._key(run_id, step_id, tool_name, args)
        if not idempotent and not force:
            cached = self.store.get_idempotent(key)
            if cached and cached["status"] == "succeeded":
                from .models import ToolResult
                return ToolResult(ok=True, data=cached.get("result"), idempotent_reused=True)
        result = await self.registry.execute(tool_name, args, ctx={"run_id": run_id, "step_id": step_id})
        self.store.put_idempotent(key, run_id, step_id, "succeeded" if result.ok else "failed", result.data)
        return result
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/runtime/test_idempotency.py -q`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/runtime/idempotency.py OmniHarness/tests/runtime/test_idempotency.py
git commit -m "feat(runtime): 幂等工具调用包装器"
```

---

### Task 6: BudgetGuard 与死循环熔断

**Files:**
- Create: `OmniHarness/runtime/governance.py`
- Create: `OmniHarness/tests/runtime/test_governance.py`

**Interfaces:**
- Produces: `BudgetConfig`、`BudgetGuard(config, clock=time.monotonic)`；`check_llm`、`check_tool`、`record_llm_usage`、`snapshot`；`loop_detected`。

- [ ] **Step 1: 写失败测试**

```python
def test_loop_detected_after_three_similar_calls() -> None:
    guard = BudgetGuard(BudgetConfig(max_consecutive_same_tool=3), clock=lambda: 0.0)
    guard.check_tool("r", "echo", {"x": 1})
    guard.check_tool("r", "echo", {"x": 1})
    guard.check_tool("r", "echo", {"x": 1})
    with pytest.raises(HarnessError) as exc:
        guard.check_tool("r", "echo", {"x": 1})
    assert exc.value.code == "loop_detected"
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/runtime/test_governance.py -q`
Expected: FAIL，`ModuleNotFoundError: runtime.governance`。

- [ ] **Step 3: 写最小实现**

```python
from __future__ import annotations

import time
from difflib import SequenceMatcher
from pydantic import BaseModel, Field
from .models import HarnessError


class BudgetConfig(BaseModel):
    max_tokens: int = 60_000
    max_wall_time_sec: float = 300.0
    max_tool_calls: int = 50
    max_consecutive_same_tool: int = 3
    similarity_threshold: float = 0.90
    reserve_tokens_per_llm: int = 4_096


class BudgetGuard:
    def __init__(self, config: BudgetConfig, clock=time.monotonic) -> None:
        self.config = config
        self.clock = clock
        self.started = clock()
        self.tokens = 0
        self.tool_calls = 0
        self.history: list[tuple[str, dict]] = []

    def check_llm(self, run_id: str, estimated_tokens: int) -> None:
        if self.tokens + estimated_tokens > self.config.max_tokens:
            raise HarnessError("budget_exceeded", "token budget exceeded")
        if self.clock() - self.started > self.config.max_wall_time_sec:
            raise HarnessError("budget_exceeded", "wall clock exceeded")
        self.tokens += estimated_tokens

    def check_tool(self, run_id: str, tool_name: str, args: dict) -> None:
        self.tool_calls += 1
        if self.tool_calls > self.config.max_tool_calls:
            raise HarnessError("budget_exceeded", "tool call budget exceeded")
        self.history.append((tool_name, args))
        recent = self.history[-self.config.max_consecutive_same_tool:]
        if len(recent) == self.config.max_consecutive_same_tool and len({n for n, _ in recent}) == 1:
            first = str(recent[0][1])
            if all(SequenceMatcher(None, first, str(a)).ratio() >= self.config.similarity_threshold for _, a in recent[1:]):
                raise HarnessError("loop_detected", "similar tool calls detected")
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/runtime/test_governance.py -q`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/runtime/governance.py OmniHarness/tests/runtime/test_governance.py
git commit -m "feat(runtime): 预算与死循环熔断"
```

---

### Task 7: ContextCompactor

**Files:**
- Modify: `OmniHarness/runtime/governance.py`
- Create: `OmniHarness/tests/runtime/test_compaction.py`

**Interfaces:**
- Produces: `ContextCompactor(context_window_tokens=32000, watermark=0.75, keep_last_turns=6, log_dir)`；`compact(run_id, messages) -> CompactResult`。

- [ ] **Step 1: 写失败测试**

```python
@pytest.mark.asyncio
async def test_compaction_keeps_system_and_recent_turns(tmp_path) -> None:
    compactor = ContextCompactor(log_dir=tmp_path, context_window_tokens=100, watermark=0.5, keep_last_turns=2)
    messages = [{"role": "system", "content": "sys"}] + [
        {"role": "tool", "content": "x" * 80} for _ in range(10)
    ]
    result = await compactor.compact("r", messages)
    assert result.tokens_after < result.tokens_before
    assert result.messages[0]["role"] == "system"
    assert any(p.name.endswith(".log") for p in tmp_path.rglob("*.log"))
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/runtime/test_compaction.py -q`
Expected: FAIL，`ContextCompactor` 未定义。

- [ ] **Step 3: 写最小实现**

```python
class CompactResult(BaseModel):
    tokens_before: int
    tokens_after: int
    messages: list[dict]
    dropped_span_ids: list[str] = Field(default_factory=list)
    summary_span_ids: list[str] = Field(default_factory=list)


class ContextCompactor:
    def __init__(self, *, log_dir, context_window_tokens=32_000, watermark=0.75, keep_last_turns=6, summarizer=None) -> None:
        self.log_dir = log_dir
        self.limit = int(context_window_tokens * watermark)
        self.keep_last_turns = keep_last_turns
        self.summarizer = summarizer

    async def compact(self, run_id: str, messages: list[dict]) -> CompactResult:
        before = sum(len(str(m.get("content", ""))) for m in messages) // 4
        if before <= self.limit:
            return CompactResult(tokens_before=before, tokens_after=before, messages=messages)
        system = messages[:1]
        tail = messages[-self.keep_last_turns * 2:]
        log = self.log_dir / run_id
        log.mkdir(parents=True, exist_ok=True)
        for idx, msg in enumerate(messages[1:len(messages) - len(tail)]):
            text = str(msg.get("content", ""))
            (log / f"{idx:04d}.log").write_text(text)
        summary = {"role": "system", "content": "[truncated middle turns; raw logs in .harness_logs]"}
        kept = system + [summary] + tail
        after = sum(len(str(m.get("content", ""))) for m in kept) // 4
        return CompactResult(tokens_before=before, tokens_after=after, messages=kept)
```

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/runtime/test_compaction.py -q`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/runtime/governance.py OmniHarness/tests/runtime/test_compaction.py
git commit -m "feat(runtime): 上下文压缩与原始日志"
```

---

### Task 8: DuplexInterruptController（APPEND / REWIND）

**Files:**
- Create: `OmniHarness/runtime/barge_in.py`
- Create: `OmniHarness/tests/runtime/test_barge_in.py`

**Interfaces:**
- Produces: `InterruptMode`、`InterruptRequest`、`DuplexInterruptController(runtime, queue_size=64)`；`interrupt(run_id, request)`。

- [ ] **Step 1: 写失败测试**

```python
class FakeWorkspace:
    def __init__(self) -> None:
        self.rolled_back_to = None
        self.branch_created = None

    def create_branch(self, name: str, commit: str) -> str:
        self.branch_created = name
        return commit

    def rollback_to_step(self, step_id: str) -> None:
        self.rolled_back_to = step_id

    def current_head(self) -> str:
        return "head"


class SlowTools(FakeTools):
    async def execute(self, name: str, args: dict, ctx):
        await asyncio.sleep(0.05)
        return await super().execute(name, args, ctx)


async def wait_for_step(store, run_id: str, wanted: int) -> None:
    for _ in range(200):
        events = store.load_events(run_id)
        if sum(1 for e in events if e["type"] == "TOOL_REQUEST") >= wanted:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"run {run_id} did not reach step {wanted}")


@pytest.mark.asyncio
async def test_barge_in_rewind(tmp_path) -> None:
    workspace = FakeWorkspace()
    runtime = HarnessRuntime(
        store=SQLiteStateStore(tmp_path / "state.db"),
        llm=ScriptedLLM([
            LLMResponse(tool_calls=[{"id": f"s{i}", "name": "echo", "arguments": {"i": i}}])
            for i in range(1, 6)
        ]),
        tools=SlowTools(),
        workspace=workspace,
        sandbox=object(),
    )
    controller = DuplexInterruptController(runtime)
    run_id = "run-barge"
    task = asyncio.create_task(runtime.start({"goal": "five"}, run_id=run_id))
    await wait_for_step(runtime.store, run_id, 3)
    await controller.interrupt(
        run_id,
        InterruptRequest(instruction="重来", mode=InterruptMode.REWIND_AND_BRANCH, target_step_id="step-2"),
    )
    await task
    assert workspace.rolled_back_to == "step-2"
    assert workspace.branch_created.startswith("rewind/")
    assert await runtime.status(run_id) == RunState.COMPLETED
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/runtime/test_barge_in.py -q`
Expected: FAIL，`ModuleNotFoundError: runtime.barge_in`。

- [ ] **Step 3: 写最小实现**

```python
from __future__ import annotations

import asyncio
from enum import Enum
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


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
    def __init__(self, runtime, queue_size: int = 64) -> None:
        self.runtime = runtime
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=queue_size)

    async def interrupt(self, run_id: str, request: InterruptRequest) -> dict[str, Any]:
        # Structured outcome: {"status": "applied"|"rejected", ...}.
        await self.queue.put((run_id, request))
        await self._apply(run_id, request)

    async def _apply(self, run_id: str, request: InterruptRequest) -> None:
        mode = request.mode or (
            InterruptMode.REWIND_AND_BRANCH if any(k in request.instruction for k in ("重来", "回滚", "撤销")) else InterruptMode.APPEND_CONSTRAINT
        )
        await self.runtime.cancel_current_task(run_id)
        if mode == InterruptMode.REWIND_AND_BRANCH:
            await self.runtime.rewind(run_id, request.target_step_id)
        await self.runtime.append_instruction(run_id, request.instruction)
```

`HarnessRuntime` 需提供 `cancel_current_task`、`rewind`、`append_instruction` 三个公开方法；实现分别对应 Task 4/6 的取消、`workspace.create_branch + rollback_to_step`、把 instruction 写入下一次 LLM messages。

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/runtime/test_barge_in.py -q`
Expected: PASS（Linux）；涉及真实进程组时使用 Docker 并 skip 非 Linux。

- [ ] **Step 5: 提交**

```bash
git add OmniHarness/runtime/barge_in.py OmniHarness/tests/runtime/test_barge_in.py
git commit -m "feat(runtime): 双工打断与回滚分支"
```

---

### Task 9: 打断契约测试、Phase 3 收口

**Files:**
- Create: `OmniHarness/tests/runtime/test_interrupt_contract.py`
- Modify: `docs/architecture.md`
- Modify: `docs/specs/2026-12-04-omniharness-design.md`（§12 P3 行状态）

**Interfaces:**
- Consumes: Task 8 的 `InterruptRequest`。
- Produces: 字段/边界/API 一致性测试；§8.10 状态图进入 architecture.md。

- [ ] **Step 1: 写失败测试**

```python
import pytest
from pydantic import ValidationError
from runtime.barge_in import InterruptMode, InterruptRequest


def test_rejects_unknown_interrupt_field() -> None:
    with pytest.raises(ValidationError):
        InterruptRequest(instruction="x", extra="nope")


def test_transcript_confidence_bounds() -> None:
    with pytest.raises(ValidationError):
        InterruptRequest(instruction="x", transcript_confidence=1.1)
```

- [ ] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/runtime/test_interrupt_contract.py -q`
Expected: FAIL 或 PASS 取决于 Task 8 的 `extra="forbid"`；若已通过，补充 API 契约断言（P5 路由 schema 与 `InterruptRequest` 完全一致）。

- [ ] **Step 3: 写最小实现**

补齐 `InterruptRequest` 的 `target_step_id` 校验：`REWIND_AND_BRANCH` 时必须存在；APPEND 时忽略并记录 `ignored_target_step_id=true`。

- [ ] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/runtime -q`
Expected: PASS。

- [ ] **Step 5: 更新文档并提交**

把 §8.10 状态图复制到 `docs/architecture.md`；将 §12 `P3-R1`…`P3-R13` 实施状态改为 `DONE`。

```bash
git add OmniHarness docs/architecture.md docs/specs/2026-12-04-omniharness-design.md
git commit -m "feat(runtime): 打断契约与 Phase 3 收口"
```

---

## 实际执行记录（2026-12-07 修复批次）

- 分支 `fix/p1-p5-critical`，基线 HEAD `3eb5b56`。本批修复提交：`effbf9a`（cancel 先标记/取消 child/强杀再短超时 await；LLM reservation_id 集合）、`80c5f3b`（崩溃中未完成工具停泊 `WAITING_APPROVAL`，声明 exec 同路径 last-writer-wins）。
- `cd OmniHarness && python -m pytest tests/runtime -q` → `170 passed in 12.12s`（退出码 0）。
- P3-R1 实际状态为 `PARTIAL`：崩溃 mid-tool 的未完成 `TOOL_REQUEST` 会被标记 blocked 并停在 `WAITING_APPROVAL`；`skip`/`retry`（`retry` 仅放行一次）只是**进程内运行时** `resume(..., approval=...)` 的出口，控制面 `POST /runs/{id}/resume` 当前只转发 `human_input`，不暴露 `approval`，外部恢复只能 `cancel`；把审批出口接入 API 是后续工作。这是可控停泊，不是全自动恢复。
- 原始 Task 1–9 复选框是初始计划模板，未逐项回填；本批以真实门禁输出与提交哈希为准。

## 自检

- Spec 覆盖：P3-R1–R13 对应 Task 1–9；S7 对应 Task 8。
- 无占位：每个 Task 都有失败测试、运行命令、最小实现、通过命令、提交命令。
- 类型一致：`RunState`、`RunResult`、`InterruptRequest`、`BudgetConfig`、`CompactResult` 名称与 spec §8 一致。
- 已知边界：Task 3 的 `_continue` 与 Task 8 的 `cancel_current_task/rewind/append_instruction` 需在实现时补全；测试用替身固定行为，不允许 mock 自己。
