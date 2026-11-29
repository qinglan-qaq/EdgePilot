# 视觉事件研判工作流补全 Agent/审批节点 · 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让一次真实视觉任务自动触发的"视觉事件研判（演示）"工作流从 `start→end` 扩展为六节点链路（agent→condition→approval→agent→end），从而产生可演示、可追溯的成功运行。

**Architecture:** 唯一的生产代码改动是把 `_trigger_workflow_dsl()` 的返回值从 2 节点换成 7 节点 DSL。发布与幂等复用现有 `_ensure_workflow()`（按完整 DSL 比对，内容变化才发布新版本）；审批的自动/人工两种形态复用现有 `--run` 开关。测试全部落在进程内公开接缝上，不依赖数据库。

**Tech Stack:** Python 3.11、pytest（`asyncio_mode = auto`）、FastAPI 后端既有 `validate_dsl` 校验器、httpx（仅脚本运行时）。

**Spec:** [docs/specs/2026-11-29-vision-triage-workflow-design.md](/E:/EdgePilot/docs/specs/2026-11-29-vision-triage-workflow-design.md)

## Global Constraints

- 不改数据库表结构与迁移。
- 不新增第三方依赖。
- 不改变 `VisionTriggerService` 的触发条件、`task_uid` 幂等语义与失败收敛策略。
- 不修改"园区周界巡检（演示）"的 DSL 与验收逻辑。
- 审批超时保持 `3_600_000` ms（1 小时）。
- 条件分支固定走"有结论"（true）路径：`$vision.output.summary != ''`。
- 注释与提交信息使用中文，风格与 `backend/scripts/seed_workflow_demo.py` 现有注释一致。

## 测试接缝（写测试前需确认）

| 接缝 | 类型 | 被测行为 |
|---|---|---|
| `seed_workflow_demo._trigger_workflow_dsl()` | 纯函数 | 返回的 DSL 是否构成完整链路 |
| `app.workflow.validator.validate_dsl()` | 公开校验器 | DSL 是否能被真实校验器接受 |
| `seed_workflow_demo._ensure_workflow(api, ...)` | 注入 fake Api 的异步函数 | 同一 DSL 不重复发布，DSL 变化则发布新版本 |

不测内部实现（不测节点位置、不测 `_ensure_workflow` 的分支细节），因此重构 DSL 布局不会让测试失效。

## 文件结构

| 动作 | 文件 | 职责 |
|---|---|---|
| 新增 | `backend/tests/unit/workflow/test_trigger_workflow_dsl.py` | 三条接缝的全部测试；自带脚本模块加载器与 FakeApi |
| 修改 | `backend/scripts/seed_workflow_demo.py:242-262` | `_trigger_workflow_dsl()` 返回六节点 DSL |

测试放在 `tests/unit/workflow/`，与既有 `test_dsl_validator.py` 同目录，符合"纯逻辑、不碰数据库"的既有约定。

---

### Task 1: 触发 DSL 是完整链路

**Files:**
- Create: `backend/tests/unit/workflow/test_trigger_workflow_dsl.py`
- Modify: `backend/scripts/seed_workflow_demo.py:242-262`

**Interfaces:**
- Consumes: 脚本模块级常量 `VISION_AGENT = "demo-vision"`、`REPORT_AGENT = "demo-report"`
- Produces: `_trigger_workflow_dsl() -> dict`，返回 `{"nodes": [...7], "edges": [...6]}`；节点 id 固定为 `start / vision / condition / approval / report / end_report / end_insufficient`

- [ ] **Step 1: 写失败测试**

新建 `backend/tests/unit/workflow/test_trigger_workflow_dsl.py`：

```python
"""视觉事件研判触发工作流的 DSL 与发布幂等测试。

覆盖 spec：docs/specs/2026-11-29-vision-triage-workflow-design.md
只测进程内公开接缝，不依赖数据库与 HTTP 服务。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from app.workflow.validator import validate_dsl

BACKEND_ROOT = Path(__file__).resolve().parents[3]
SEED_SCRIPT = BACKEND_ROOT / "scripts" / "seed_workflow_demo.py"


def load_seed_module() -> Any:
    """按文件路径加载种子脚本，避免要求 scripts/ 成为包。"""
    spec = importlib.util.spec_from_file_location("seed_workflow_demo", SEED_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_trigger_dsl_is_full_chain() -> None:
    dsl = load_seed_module()._trigger_workflow_dsl()
    nodes = {node["id"]: node for node in dsl["nodes"]}

    assert len(dsl["nodes"]) == 7
    assert sum(1 for node in dsl["nodes"] if node["type"] == "agent") == 2
    assert nodes["vision"]["agent"] == "demo-vision"
    assert nodes["report"]["agent"] == "demo-report"
    assert nodes["approval"]["approvers"] == ["operator"]
    assert nodes["approval"]["timeout_ms"] == 3_600_000
    assert nodes["condition"]["expression"] == "$vision.output.summary != ''"

    edges = {(edge["from"], edge["to"], edge.get("when")) for edge in dsl["edges"]}
    assert edges == {
        ("start", "vision", None),
        ("vision", "condition", None),
        ("condition", "approval", "true"),
        ("condition", "end_insufficient", "false"),
        ("approval", "report", None),
        ("report", "end_report", None),
    }
```

- [ ] **Step 2: 运行测试，确认失败**

```bash
cd backend && python -m pytest tests/unit/workflow/test_trigger_workflow_dsl.py::test_trigger_dsl_is_full_chain -v
```

预期：`AssertionError`，`assert 2 == 7`（当前 DSL 只有 start、end 两个节点）。

- [ ] **Step 3: 改实现**

把 `backend/scripts/seed_workflow_demo.py` 的 `_trigger_workflow_dsl()` 整体替换为：

```python
def _trigger_workflow_dsl() -> dict:
    """视觉任务完成后的研判链路：分析 → 条件 → 审批 → 报告。

    与"园区周界巡检"同构，但输入来自视觉联动（含 task_uid/event_ids/summary），
    因此 vision 节点不写 input_map，整份 $input 透传。
    真/假分支各接一个 end，避免 end 多入边丢输出。
    """
    return {
        "nodes": [
            {
                "id": "start",
                "type": "start",
                "title": "接收视觉任务",
                "timeout_ms": 60000,
                "position": {"x": 40, "y": 160},
            },
            {
                "id": "vision",
                "type": "agent",
                "title": "视觉事件分析",
                "agent": VISION_AGENT,
                "timeout_ms": 60000,
                "position": {"x": 260, "y": 160},
            },
            {
                "id": "condition",
                "type": "condition",
                "title": "是否有可回溯结论",
                "expression": "$vision.output.summary != ''",
                "timeout_ms": 60000,
                "position": {"x": 500, "y": 160},
            },
            {
                "id": "approval",
                "type": "approval",
                "title": "研判结论发布审批",
                "approvers": ["operator"],
                "timeout_ms": 3600000,
                "position": {"x": 740, "y": 160},
            },
            {
                "id": "report",
                "type": "agent",
                "title": "生成研判报告",
                "agent": REPORT_AGENT,
                "input_map": {"input": "$input", "vision": "$vision.output"},
                "timeout_ms": 60000,
                "position": {"x": 980, "y": 160},
            },
            {
                "id": "end_report",
                "type": "end",
                "title": "研判完成",
                "timeout_ms": 60000,
                "position": {"x": 1220, "y": 160},
            },
            {
                "id": "end_insufficient",
                "type": "end",
                "title": "证据不足结束",
                "timeout_ms": 60000,
                "position": {"x": 740, "y": 360},
            },
        ],
        "edges": [
            {"from": "start", "to": "vision"},
            {"from": "vision", "to": "condition"},
            {"from": "condition", "to": "approval", "when": "true"},
            {"from": "condition", "to": "end_insufficient", "when": "false"},
            {"from": "approval", "to": "report"},
            {"from": "report", "to": "end_report"},
        ],
    }
```

- [ ] **Step 4: 运行测试，确认通过**

```bash
cd backend && python -m pytest tests/unit/workflow/test_trigger_workflow_dsl.py -v
```

预期：`test_trigger_dsl_is_full_chain PASSED`。

- [ ] **Step 5: 提交**

```bash
git add backend/tests/unit/workflow/test_trigger_workflow_dsl.py backend/scripts/seed_workflow_demo.py
git commit -m "feat(demo): 视觉事件研判工作流补全 Agent 与审批节点"
```

---

### Task 2: DSL 通过真实校验器

**Files:**
- Modify: `backend/tests/unit/workflow/test_trigger_workflow_dsl.py`

**Interfaces:**
- Consumes: Task 1 的 `_trigger_workflow_dsl()`；`validate_dsl(dsl, *, known_agents: set[str] | None)` 返回 `ValidationReport`（`.valid`、`.node_count`、`.errors`）
- Produces: 无（只加测试）

- [ ] **Step 1: 写失败测试**

在测试文件末尾追加：

```python
def test_trigger_dsl_passes_validator() -> None:
    dsl = load_seed_module()._trigger_workflow_dsl()

    report = validate_dsl(dsl, known_agents={"demo-vision", "demo-report"})

    assert report.node_count == 7
    assert report.valid, [issue.message for issue in report.errors]
```

- [ ] **Step 2: 运行测试**

```bash
cd backend && python -m pytest tests/unit/workflow/test_trigger_workflow_dsl.py::test_trigger_dsl_passes_validator -v
```

预期：PASSED。此用例在 Task 1 实现之后编写，属于约束测试（首次即绿）。

若需确认它确实对实现敏感（证明断言不是恒真），暂存实现再跑一次：

```bash
git stash push backend/scripts/seed_workflow_demo.py
cd backend && python -m pytest tests/unit/workflow/test_trigger_workflow_dsl.py::test_trigger_dsl_passes_validator -v
# 预期失败于 assert 2 == 7
git stash pop
```

- [ ] **Step 3: 运行测试，确认通过**

```bash
cd backend && python -m pytest tests/unit/workflow/test_trigger_workflow_dsl.py -v
```

预期：两条用例均 PASSED。若失败于 `unknown_agent`，说明 DSL 里的 agent 名与 `demo-vision`/`demo-report` 不一致。

- [ ] **Step 4: 提交**

```bash
git add backend/tests/unit/workflow/test_trigger_workflow_dsl.py
git commit -m "test(demo): 校验触发工作流 DSL 通过真实校验器"
```

---

### Task 3: 发布幂等（回归保护）

**Files:**
- Modify: `backend/tests/unit/workflow/test_trigger_workflow_dsl.py`

**Interfaces:**
- Consumes: `_ensure_workflow(admin, name, description, dsl) -> tuple[dict, bool]`，其中第二项表示"本次是否发布了新版本"
- Produces: `FakeApi`，只实现 `_ensure_workflow` 用到的 5 条路由

> 说明：这是**特征化测试**，保护既有发布行为不被后续改动破坏，预期首次运行即通过。若它失败，说明对 `_ensure_workflow` 的理解有误，应先停下来核对。

- [ ] **Step 1: 写测试与 FakeApi**

在测试文件末尾追加：

```python
class FakeApi:
    """只实现 _ensure_workflow 用到的路由，记录发布次数。"""

    def __init__(self) -> None:
        self.workflow: dict | None = None
        self.versions: list[dict] = []

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: dict | None = None,
        params: dict | None = None,
    ) -> Any:
        if method == "GET" and path == "/workflows":
            return {"items": [self.workflow] if self.workflow else []}
        if method == "POST" and path == "/workflows":
            assert json is not None
            self.workflow = {"id": 1, "name": json["name"], "dsl": json["dsl"]}
            return dict(self.workflow)
        if method == "GET" and path == "/workflows/1":
            assert self.workflow is not None
            return dict(self.workflow)
        if method == "PATCH" and path == "/workflows/1":
            assert json is not None and self.workflow is not None
            self.workflow = {**self.workflow, **json}
            return dict(self.workflow)
        if method == "GET" and path == "/workflows/1/versions":
            return list(self.versions)
        if method == "POST" and path == "/workflows/1/publish":
            assert self.workflow is not None
            self.versions.append(
                {"version": len(self.versions) + 1, "dsl": self.workflow["dsl"]}
            )
            return {"version": len(self.versions)}
        raise AssertionError(f"未预期的请求：{method} {path}")


async def test_publish_is_idempotent_for_same_dsl() -> None:
    module = load_seed_module()
    api = FakeApi()
    dsl = module._trigger_workflow_dsl()

    await module._ensure_workflow(api, "视觉事件研判（演示）", "说明", dsl)
    _, published_again = await module._ensure_workflow(
        api, "视觉事件研判（演示）", "说明", dsl
    )

    assert published_again is False
    assert len(api.versions) == 1


async def test_changed_dsl_publishes_new_version() -> None:
    module = load_seed_module()
    api = FakeApi()
    dsl = module._trigger_workflow_dsl()

    await module._ensure_workflow(api, "视觉事件研判（演示）", "说明", dsl)
    changed = {**dsl, "edges": dsl["edges"][:-1]}
    await module._ensure_workflow(api, "视觉事件研判（演示）", "说明", changed)

    assert len(api.versions) == 2
```

- [ ] **Step 2: 运行测试**

```bash
cd backend && python -m pytest tests/unit/workflow/test_trigger_workflow_dsl.py -v
```

预期：4 条全部 PASSED。这是特征化测试，首次运行就应该通过。

- [ ] **Step 3: 若失败，核对再改**

失败说明 `_ensure_workflow` 的实际行为与本文描述不同（例如返回值的第二项含义不同）。此时**不改测试去迁就代码**，先读 `backend/scripts/seed_workflow_demo.py:306-343` 确认语义，再修正计划或实现。

- [ ] **Step 4: 提交**

```bash
git add backend/tests/unit/workflow/test_trigger_workflow_dsl.py
git commit -m "test(demo): 锁定触发工作流发布幂等行为"
```

---

### Task 4: 集成验收（AC2–AC6，手工执行）

**Files:** 无代码改动。

**前置条件：** Postgres / API / worker / vision-service 均已启动；`backend/.env` 中 `VISION_TRIGGER_WORKFLOW_NAME=视觉事件研判（演示）` 且 `VISION_TRIGGER_ENABLED=true`。

- [ ] **Step 1: 发布新版本**

```bash
cd backend && SEED_PASSWORD='edgepilot-demo' python scripts/seed_workflow_demo.py
```

预期输出包含"工作流已就绪：视觉事件研判（演示）#<id>（已发布新版本）"。

- [ ] **Step 2: 触发一次真实视觉任务（AC2）**

在 Web「视频识别 → 视频识别」上传 `vtest.avi` 并提交，等待任务 `completed`（约 1 分钟）。随后查询：

```bash
TOKEN=$(curl -s -X POST http://127.0.0.1:8000/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"admin@edgepilot.local","password":"edgepilot-demo"}' \
  | python -c "import sys,json;print(json.load(sys.stdin)['data']['access_token'])")

curl -s -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8000/api/v1/runs?page=1&size=5" | python -m json.tool | head -40
```

预期：最新一条运行 `trigger_type == "event"`，`workflow_name == "视觉事件研判（演示）"`，`trigger_payload.vision_task_uid` 与刚提交的任务 UID 一致。

- [ ] **Step 3: 校验 span 数量（AC3）**

```bash
curl -s -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8000/api/v1/observability/traces/<trace_id>/spans" \
  | python -c "
import sys,json,collections
spans=json.load(sys.stdin)['data']
print('total', len(spans))
print(collections.Counter(s['span_type'] for s in spans))
"
```

预期：`agent` 计数 ≥ 2；节点 span（非 workflow 根）≥ 6。

- [ ] **Step 4: 审批后成功（AC4）**

运行此刻应停在 `waiting_approval`（这也是 AC5）。在 Web「运行追踪 → 详情」点「通过审批」，或：

```bash
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"comment":"演示审批通过"}' \
  "http://127.0.0.1:8000/api/v1/runs/<run_id>/approve"
```

预期：运行终态 `succeeded`，`output.markdown` 非空。

- [ ] **Step 5: 幂等（AC6）**

对同一任务再次触发联动（重放/等待轮询）后查询运行列表：

预期：该 `vision_task_uid` 对应运行仍只有 1 条。

- [ ] **Step 6: 记录验收结果**

把上述输出贴进 `docs/reviews/`（新增一份 `2026-11-29-vision-triage-workflow-acceptance.md`），列出 AC2–AC6 的实际值与结论。

---

## Self-Review

**1. Spec 覆盖**

| Spec 要求 | 对应任务 |
|---|---|
| §4.1 六节点 DSL | Task 1 |
| §4.2 输入映射（vision 不写 input_map，report 显式映射） | Task 1（断言节点字段） |
| §4.3 审批两形态 | 复用现有 `--run`，Task 4 Step 4 验证人工形态 |
| §4.4 唯一生产改动 + 复用发布逻辑 | Task 1 Step 3；Task 3 锁定幂等 |
| §6 AC1（节点数=7） | Task 2 的 `node_count == 7` |
| §6 AC2–AC6 | Task 4 |
| §8 单元/集成/回归 | Task 1–3（单元/回归）、Task 4（集成） |

无遗漏。

**2. 占位符扫描**：无 TBD/TODO；所有步骤含可直接执行的代码与命令；`<trace_id>`、`<run_id>` 为运行时取值，已在步骤中说明来源。

**3. 类型一致性**：`_trigger_workflow_dsl()` 返回 `dict`；`_ensure_workflow` 返回 `tuple[dict, bool]`，两处测试均按此断言；节点 id 在 Task 1 与 Task 4 中保持一致。
