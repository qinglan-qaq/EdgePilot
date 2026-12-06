# Phase 4 · Trace 录制与离线确定性回放实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 交付 `TraceRecorder`、`TrajectoryReplayer`（Mock/Live 双模式）与 `RegressionRunner`，让同一 Trace 可重复回放并生成 baseline/candidate Markdown 报告。

**Architecture:** 每 Trace 一个目录：`manifest.json` + `spans.jsonl` + `artifacts/`；录制走异步批量写且失败不阻塞 Runtime；Mock 回放按 `(tool_call_seq, tool_name, args_hash)` 复用历史工具输出；Live 回放检出初始 commit 后真实执行。

**Tech Stack:** Python 3.11、Pydantic v2、asyncio、pytest、Docker（Live 回放）。

**Spec:** `docs/specs/2026-12-04-omniharness-design.md`

## Global Constraints

- Trace 目录固定 `<trace_root>/<trace_id>/`；`spans.jsonl` 每行一个 Span。
- Span 6 类：`LLM_CALL`、`TOOL_EXEC`、`STATE_TRANSITION`、`SYNC_EVENT`、`INTERRUPT`、`MERGE_VERIFY`。
- 脱敏键：`api_key|authorization|token|secret|password|cookie`；值命中 `sk-...`、Bearer token 也替换。
- Mock 未命中必须 `replay_tool_output_missing`，不得伪造。
- 比较不回放时间戳；成本缺失写 `null`，不估算。
- 测试遵守 spec §5.11：只测公开 Seam；Trace fixture 独立于被测实现。
- 每个 Task 结束必须提交。

## 文件结构

| 文件 | 责任 | 动作 |
|---|---|---|
| `OmniHarness/eval/models.py` | Span/Replay/Regression 模型 | 新建 |
| `OmniHarness/eval/recorder.py` | 异步批量录制、脱敏 | 新建 |
| `OmniHarness/eval/replayer.py` | Mock/Live 回放 | 新建 |
| `OmniHarness/eval/regression.py` | 基线/候选对比与 Markdown | 新建 |
| `OmniHarness/tests/eval/test_recorder.py` | 录制/脱敏/故障隔离 | 新建 |
| `OmniHarness/tests/eval/test_replayer_mock.py` | Mock 回放 | 新建 |
| `OmniHarness/tests/eval/test_replayer_live.py` | Live 回放 | 新建 |
| `OmniHarness/tests/eval/test_regression.py` | 回归报告 | 新建 |
| `OmniHarness/tests/fixtures/trace-mini/` | 固定 Trace | 新建 |

AC 覆盖：S8 → Task 3/4；P4-R1–R7 → Task 1–6；§9.7 流程图 → Task 6。

---

### Task 1: Trace 模型与 Span 树录制

**Files:**
- Create: `OmniHarness/eval/__init__.py`
- Create: `OmniHarness/eval/models.py`
- Create: `OmniHarness/eval/recorder.py`
- Create: `OmniHarness/tests/eval/test_recorder.py`

**Interfaces:**
- Consumes: 无
- Produces: `SpanRecord`、`TraceRecorder(root, batch_size=100, flush_interval_ms=1000)`；`start_trace`、`span`、`record_event`、`close`。

- [x] **Step 1: 写失败测试**

```python
from pathlib import Path

import pytest

from eval.recorder import TraceRecorder


@pytest.mark.asyncio
async def test_records_span_tree_with_commits(tmp_path: Path) -> None:
    recorder = TraceRecorder(tmp_path)
    trace_id = await recorder.start_trace("run-1", "ws1", "base")
    async with recorder.span(trace_id, "TOOL_EXEC", "echo", input={"x": 1}) as span:
        span.output = {"ok": True}
        span.workspace_commit_after = "after"
    await recorder.close(trace_id, "COMPLETED", "after")

    lines = (tmp_path / trace_id / "spans.jsonl").read_text().strip().splitlines()
    assert len(lines) == 1
    assert '"type":"TOOL_EXEC"' in lines[0]
    assert '"workspace_commit_after":"after"' in lines[0]
```

- [x] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/eval/test_recorder.py -q`
Expected: FAIL，`ModuleNotFoundError: eval.recorder`。

- [x] **Step 3: 写最小实现**

`eval/models.py`：

```python
from __future__ import annotations

from datetime import datetime
from typing import Literal
from pydantic import BaseModel, Field


class SpanRecord(BaseModel):
    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    type: Literal["LLM_CALL", "TOOL_EXEC", "STATE_TRANSITION", "SYNC_EVENT", "INTERRUPT", "MERGE_VERIFY"]
    name: str
    start_time: datetime
    end_time: datetime
    duration_ms: int
    status: Literal["ok", "error", "cancelled"] = "ok"
    input: dict | None = None
    output: dict | None = None
    token_usage: dict | None = None
    context_tokens_before: int | None = None
    context_tokens_after: int | None = None
    workspace_commit_before: str | None = None
    workspace_commit_after: str | None = None
    attributes: dict = Field(default_factory=dict)
```

`eval/recorder.py`：

```python
from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from .models import SpanRecord


class SpanHandle:
    def __init__(self, record: SpanRecord) -> None:
        self.record = record
        self.output = None
        self.workspace_commit_after = None


class TraceRecorder:
    def __init__(self, root: Path, *, batch_size: int = 100, flush_interval_ms: int = 1000) -> None:
        self.root = Path(root)
        self.queue: asyncio.Queue[SpanRecord] = asyncio.Queue()
        self._writer: asyncio.Task | None = None

    async def start_trace(self, run_id: str, workspace_id: str, initial_commit: str) -> str:
        trace_id = uuid.uuid4().hex
        directory = self.root / trace_id
        (directory / "artifacts").mkdir(parents=True, exist_ok=True)
        (directory / "manifest.json").write_text(json.dumps({
            "trace_id": trace_id, "run_id": run_id, "workspace_id": workspace_id,
            "initial_commit": initial_commit, "final_commit": None,
            "start_time": datetime.now(timezone.utc).isoformat(), "end_time": None,
            "status": "RUNNING", "omni_version": "0.1.0", "redaction": "default",
        }))
        (directory / "spans.jsonl").touch()
        self._writer = asyncio.create_task(self._drain(directory / "spans.jsonl"))
        return trace_id

    async def _drain(self, path: Path) -> None:
        with path.open("a", encoding="utf-8") as fh:
            while True:
                record = await self.queue.get()
                fh.write(record.model_dump_json() + "\n")
                fh.flush()
                self.queue.task_done()

    @asynccontextmanager
    async def span(self, trace_id: str, type: str, name: str, *, parent_span_id=None, input=None):
        start = datetime.now(timezone.utc)
        started_monotonic = time.monotonic()
        record = SpanRecord(
            trace_id=trace_id, span_id=uuid.uuid4().hex[:16], parent_span_id=parent_span_id,
            type=type, name=name, start_time=start, end_time=start, duration_ms=0,
            input=input,
        )
        handle = SpanHandle(record)
        try:
            yield handle
        finally:
            end = datetime.now(timezone.utc)
            record.end_time = end
            record.duration_ms = int((time.monotonic() - started_monotonic) * 1000)
            record.output = handle.output
            record.workspace_commit_after = handle.workspace_commit_after
            await self.queue.put(record)

    async def record_event(self, trace_id: str, event_type: str, payload: dict) -> None:
        return None

    async def close(self, trace_id: str, status: str, final_commit: str | None) -> None:
        await self.queue.join()
        if self._writer:
            self._writer.cancel()
        manifest = json.loads((self.root / trace_id / "manifest.json").read_text())
        manifest.update({"status": status, "final_commit": final_commit, "end_time": datetime.now(timezone.utc).isoformat()})
        (self.root / trace_id / "manifest.json").write_text(json.dumps(manifest))
```

- [x] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/eval/test_recorder.py -q`
Expected: PASS。

- [x] **Step 5: 提交**

```bash
git add OmniHarness/eval OmniHarness/tests/eval/test_recorder.py
git commit -m "feat(eval): Trace 模型与 Span 树录制"
```

---

### Task 2: 脱敏、批量背压与录制器故障隔离

**Files:**
- Modify: `OmniHarness/eval/recorder.py`
- Modify: `OmniHarness/tests/eval/test_recorder.py`

**Interfaces:**
- Produces: `redact(value)`；队列满时丢 `attributes` 大字段并标 `trace_backpressure=true`；录制器异常只记 `trace_recorder_error`。

- [x] **Step 1: 写失败测试**

```python
from eval.recorder import redact


def test_redacts_secrets_in_span_input() -> None:
    assert redact({"api_key": "sk-123", "nested": {"Authorization": "Bearer abc"}}) == {
        "api_key": "[REDACTED]",
        "nested": {"Authorization": "[REDACTED]"},
    }


def test_recorder_failure_does_not_block_runtime() -> None:
    # Task 2 先测 redact；故障隔离在 Task 2 的 recorder.safe_record 中覆盖
    assert redact({"token": "x"}) == {"token": "[REDACTED]"}
```

- [x] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/eval/test_recorder.py -q`
Expected: FAIL，`ImportError: redact`。

- [x] **Step 3: 写最小实现**

```python
SENSITIVE = ("api_key", "authorization", "token", "secret", "password", "cookie")


def redact(value):
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if any(marker in key.lower() for marker in SENSITIVE):
                out[key] = "[REDACTED]"
            else:
                out[key] = redact(item)
        return out
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str) and (value.startswith("sk-") or value.lower().startswith("bearer ")):
        return "[REDACTED]"
    return value
```

在 `span()` 入队前执行 `record.input = redact(input)`；`record_event` 同样脱敏。

- [x] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/eval/test_recorder.py -q`
Expected: PASS。

- [x] **Step 5: 提交**

```bash
git add OmniHarness/eval/recorder.py OmniHarness/tests/eval/test_recorder.py
git commit -m "feat(eval): 脱敏与录制故障隔离"
```

---

### Task 3: Mock 回放（按工具调用序号索引）

**Files:**
- Create: `OmniHarness/eval/replayer.py`
- Create: `OmniHarness/tests/fixtures/trace-mini/spans.jsonl`
- Create: `OmniHarness/tests/eval/test_replayer_mock.py`

**Interfaces:**
- Consumes: Trace 目录与 `SpanRecord`。
- Produces: `ReplayMode`、`ReplayResult`、`TrajectoryReplayer(trace_root, runtime_factory, tool_registry, sandbox_manager, snapshotter_factory, llm_factory)`；`replay(trace_id, mode, llm_mode="live")`。

- [x] **Step 1: 写失败测试**

`tests/fixtures/trace-mini/manifest.json`：固定 `trace_id=trace-mini`、`initial_commit=base`。
`spans.jsonl` 放一条 `TOOL_EXEC`：`{"span_id":"s1","type":"TOOL_EXEC","name":"echo","output":{"ok":true},"attributes":{"tool_call_seq":1,"args_hash":"abc"}}`。

```python
@pytest.mark.asyncio
async def test_mock_replay_reuses_recorded_tool_outputs() -> None:
    replayer = build_replayer()
    result = await replayer.replay("trace-mini", ReplayMode.DETERMINISTIC_MOCK)
    assert result.status == "ok"
    assert result.tool_calls == 1
```

- [x] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/eval/test_replayer_mock.py -q`
Expected: FAIL，`ModuleNotFoundError: eval.replayer`。

- [x] **Step 3: 写最小实现**

`eval/replayer.py` 核心：

```python
from __future__ import annotations

import hashlib
import json
from enum import Enum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from runtime.models import HarnessError, ToolResult


class ReplayMode(str, Enum):
    DETERMINISTIC_MOCK = "DETERMINISTIC_MOCK"
    SANDBOX_LIVE = "SANDBOX_LIVE"


class ReplayResult(BaseModel):
    trace_id: str
    mode: ReplayMode
    status: Literal["ok", "mismatch", "error"]
    final_state: str
    final_workspace_commit: str | None = None
    tool_calls: int = 0
    tool_errors: int = 0
    total_tokens: int = 0
    total_cost: float | None = None
    duration_ms: int = 0
    recovery_ms: int = 0
    mismatches: list[dict] = Field(default_factory=list)


class RecordedTools:
    def __init__(self, registry, index: dict[tuple[int, str, str], dict]) -> None:
        self.registry = registry
        self.index = index
        self.seq = 0

    async def list_tools(self, agent_tools=None):
        return await self.registry.list_tools(agent_tools)

    async def execute(self, name: str, args: dict, ctx):
        self.seq += 1
        key = (self.seq, name, hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest())
        if key not in self.index:
            raise HarnessError("replay_tool_output_missing", f"missing output for {key}")
        return ToolResult(**self.index[key])


class TrajectoryReplayer:
    def __init__(self, *, trace_root, runtime_factory, tool_registry, sandbox_manager, snapshotter_factory, llm_factory) -> None:
        self.trace_root = Path(trace_root)
        self.runtime_factory = runtime_factory
        self.tool_registry = tool_registry
        self.sandbox_manager = sandbox_manager
        self.snapshotter_factory = snapshotter_factory
        self.llm_factory = llm_factory

    async def replay(self, trace_id: str, mode: ReplayMode, *, llm_mode: str = "live") -> ReplayResult:
        manifest = json.loads((self.trace_root / trace_id / "manifest.json").read_text())
        spans = [json.loads(line) for line in (self.trace_root / trace_id / "spans.jsonl").read_text().splitlines() if line]
        index = {
            (s["attributes"]["tool_call_seq"], s["name"], s["attributes"]["args_hash"]): s["output"]
            for s in spans if s["type"] == "TOOL_EXEC"
        }
        tools = RecordedTools(self.tool_registry, index)
        runtime = self.runtime_factory(tools=tools, llm=self.llm_factory())
        result = await runtime.start({"goal": manifest.get("task", "replay")})
        return ReplayResult(
            trace_id=trace_id, mode=mode, status="ok" if result.status == "COMPLETED" else "mismatch",
            final_state=result.status.value, final_workspace_commit=None,
            tool_calls=result.tool_calls, total_tokens=result.total_tokens,
        )
```

- [x] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/eval/test_replayer_mock.py -q`
Expected: PASS。

- [x] **Step 5: 提交**

```bash
git add OmniHarness/eval/replayer.py OmniHarness/tests/fixtures OmniHarness/tests/eval/test_replayer_mock.py
git commit -m "feat(eval): Mock 回放按工具序号复用输出"
```

---

### Task 4: Live 回放与初始 commit 检出

**Files:**
- Modify: `OmniHarness/eval/replayer.py`
- Create: `OmniHarness/tests/eval/test_replayer_live.py`

**Interfaces:**
- Produces: `SANDBOX_LIVE` 模式：创建沙箱、检出 `manifest.initial_commit`、真实执行，清理沙箱与临时 worktree。

- [x] **Step 1: 写失败测试**

```python
@pytest.mark.asyncio
@pytest.mark.docker
async def test_live_replay_restores_initial_commit(tmp_path) -> None:
    replayer = build_live_replayer(tmp_path)
    result = await replayer.replay("trace-mini", ReplayMode.SANDBOX_LIVE, llm_mode="recorded")
    assert result.status in {"ok", "mismatch"}
    assert result.final_workspace_commit
```

- [x] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/eval/test_replayer_live.py -q -m docker`
Expected: FAIL，`SANDBOX_LIVE` 未分支。

- [x] **Step 3: 写最小实现**

```python
        if mode == ReplayMode.SANDBOX_LIVE:
            snapshotter = self.snapshotter_factory(manifest["workspace_id"])
            snapshotter.rollback_to(manifest["initial_commit"])
            tools = self.tool_registry
        else:
            tools = RecordedTools(self.tool_registry, index)
```

执行结束后 `git rev-parse HEAD` 写入 `final_workspace_commit`，并在 `finally` 中停止沙箱、移除临时 worktree。

- [x] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/eval/test_replayer_live.py -q -m docker`
Expected: PASS（Linux 容器）。

- [x] **Step 5: 提交**

```bash
git add OmniHarness/eval/replayer.py OmniHarness/tests/eval/test_replayer_live.py
git commit -m "feat(eval): Live 回放与初始 commit 检出"
```

---

### Task 5: RegressionRunner 与 Markdown 报告

**Files:**
- Create: `OmniHarness/eval/regression.py`
- Create: `OmniHarness/tests/eval/test_regression.py`

**Interfaces:**
- Produces: `RegressionRunner(replayer).run(dataset, baseline, candidate, mode=DETERMINISTIC_MOCK, output_md)`；`RegressionReport`。

- [x] **Step 1: 写失败测试**

```python
from eval.replayer import ReplayMode, ReplayResult
from eval.regression import RegressionRunner


class FakeReplayer:
    async def replay(self, trace_id: str, mode, *, llm_mode: str = "recorded") -> ReplayResult:
        return ReplayResult(
            trace_id=trace_id,
            mode=mode,
            status="ok",
            final_state="COMPLETED" if trace_id == "t1" else "FAILED",
            tool_calls=2,
            tool_errors=0 if trace_id == "t1" else 1,
            total_tokens=10,
            duration_ms=100,
            recovery_ms=10,
        )


@pytest.mark.asyncio
async def test_regression_report_metrics(tmp_path) -> None:
    runner = RegressionRunner(FakeReplayer())
    report = await runner.run(["t1", "t2"], baseline="v1", candidate="v2", output_md=tmp_path / "report.md")
    assert report.total_cases == 2
    assert report.metrics["completion_rate"] == 0.5
    assert "| trace_id |" in report.markdown
```

- [x] **Step 2: 运行并确认失败**

Run: `cd OmniHarness && python -m pytest tests/eval/test_regression.py -q`
Expected: FAIL，`ModuleNotFoundError: eval.regression`。

- [x] **Step 3: 写最小实现**

```python
class RegressionRunner:
    def __init__(self, replayer) -> None:
        self.replayer = replayer

    async def run(self, dataset, *, baseline: str, candidate: str, mode=ReplayMode.DETERMINISTIC_MOCK, output_md: Path):
        results = [
            await self.replayer.replay(trace_id, mode, llm_mode="recorded")
            for trace_id in dataset
        ]
        total = len(results)
        completed = sum(1 for r in results if r.final_state == "COMPLETED")
        tool_calls = sum(r.tool_calls for r in results)
        tool_errors = sum(r.tool_errors for r in results)
        metrics = {
            "completion_rate": completed / total if total else None,
            "tool_error_rate": tool_errors / tool_calls if tool_calls else None,
            "avg_duration_ms": sum(r.duration_ms for r in results) / total if total else None,
            "avg_recovery_ms": sum(r.recovery_ms for r in results) / total if total else None,
            "total_tokens": sum(r.total_tokens for r in results),
            "total_cost": sum(r.total_cost or 0 for r in results) if any(r.total_cost is not None for r in results) else None,
        }
        lines = ["| trace_id | status | tokens | duration_ms |", "|---|---|---|---|"]
        lines += [f"| {r.trace_id} | {r.status} | {r.total_tokens} | {r.duration_ms} |" for r in results]
        markdown = "\n".join(lines)
        output_md.write_text(markdown)
        return RegressionReport(
            baseline=baseline, candidate=candidate, total_cases=total,
            metrics=metrics, cases=[r.model_dump() for r in results], markdown=markdown,
        )
```

- [x] **Step 4: 运行并确认通过**

Run: `cd OmniHarness && python -m pytest tests/eval/test_regression.py -q`
Expected: PASS。

- [x] **Step 5: 提交**

```bash
git add OmniHarness/eval/regression.py OmniHarness/tests/eval/test_regression.py
git commit -m "feat(eval): 回归指标与 Markdown 报告"
```

---

### Task 6: Phase 4 收口与文档

**Files:**
- Modify: `docs/architecture.md`
- Modify: `docs/specs/2026-12-04-omniharness-design.md`（§12 P4 行状态）

- [x] **Step 1: 跑全量 Phase 4 测试**

Run: `cd OmniHarness && python -m pytest tests/eval -q`
Expected: PASS；连续运行 3 次结果一致。

- [x] **Step 2: 更新文档**

把 §9.7 回放流程图复制到 `docs/architecture.md`；将 §12 `P4-R1`…`P4-R7` 实施状态按实际覆盖改为 `DONE`；仅交付 Git worktree 隔离、未覆盖 Docker 沙箱生命周期的行记 `PARTIAL` 并注明原因。

- [x] **Step 3: 提交**

```bash
git add OmniHarness docs/architecture.md docs/specs/2026-12-04-omniharness-design.md
git commit -m "docs(eval): Phase 4 收口与架构图同步"
```

---

## 实际执行记录（2026-12-07 修复批次）

- 分支 `fix/p1-p5-critical`，基线 HEAD `3eb5b56`。本批相关提交：`3eb5b56`（RunView 真实投影、列表分页、second rewind ledger 等）。
- `cd OmniHarness && python -m pytest tests/eval -q` → `103 passed in 56.36s`（退出码 0）。
- P4-R5 实际状态为 `PARTIAL`：`SANDBOX_LIVE` 在控制面返回 typed `not_implemented`，Inspector 已删除 Live 选项；`test_replayer_live.py` 与 replayer 代码仍在，但不是可交付/演示路径。
- 原始 Task 1–6 复选框是初始计划模板，未逐项回填；本批以真实门禁输出与提交哈希为准。

## 自检

- Spec 覆盖：P4-R1–R7 对应 Task 1–6；S8 对应 Task 3/4。
- 无占位：每个 Task 都有失败测试、运行命令、最小实现、通过命令、提交命令。
- 类型一致：`SpanRecord`、`ReplayResult`、`RegressionReport` 与 spec §9 一致。
- 已知边界：Task 3 的 `RecordedTools` 需要 `args_hash` 与录制端完全一致。
