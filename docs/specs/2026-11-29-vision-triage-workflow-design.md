# 视觉事件研判工作流补全 Agent / 审批节点 · 设计说明

| 项目 | 内容 |
|---|---|
| 状态 | **待审批** |
| 日期 | 2026-11-29 |
| 范围 | `backend/scripts/seed_workflow_demo.py` 中"视觉事件研判（演示）"的 DSL 与发布逻辑 |
| 关联 | 首页演示可用性；后续 `/dashboard/story` 端点依赖本 spec 产出的链路 |
| 不改动 | `VisionTriggerService` 逻辑、`园区周界巡检（演示）`、Agent 真实推理实现 |

## 1. 背景

视觉任务完成后会自动触发"视觉事件研判（演示）"工作流，但该工作流只有 `start → end` 两个节点，产生的 trace 也只有 3 个 span（workflow / start / end）。结果是：首页和运行详情都没有可以展示的 Agent 协作过程，对外演示无法证明"多 Agent 参与研判"这件事。

现有另一条工作流 `园区周界巡检（演示）` 已经具备完整结构（agent → condition → approval → agent → end），但它是手工触发、且当前状态是失败（approval_timeout）。**结论：缺的不是页面，而是一条由真实视觉任务自动产生、能够成功跑完的完整链路。**

## 2. 现状（代码事实）

| 事实 | 位置 |
|---|---|
| 触发工作流按名称精确查找 | `settings.vision_trigger_workflow_name = "视觉事件研判（演示）"` |
| 联动幂等键为 `task_uid`，同一任务只建一条运行 | `VisionTriggerService.trigger()` → `find_run_by_vision_task` |
| 触发输入结构 | `{task_uid, video_filename, event_ids, event_count, summary}` |
| 触发工作流 DSL 当前为 `start → end` | `seed_workflow_demo.py::_trigger_workflow_dsl()` |
| 富流程模板已存在，可直接对照 | `seed_workflow_demo.py::_workflow_dsl()` |
| Agent 输出由 `config.mock_fixture` 决定 | `app/agents/llm.py`；`demo/fixtures/llm/demo_vision.json` 的 `content` 含 `summary` 字段 |
| 工作流版本不可变，发布即固化 | 现有版本发布流程 |

## 3. 目标与非目标

**目标**

- 一次真实视觉任务完成后，自动产生一条包含 Agent 节点与人工审批节点的运行。
- 该运行能在无人干预时收敛为 `succeeded`（用于验收与自动演示），也能在演示时停在审批处由人点击通过。
- 同一条链路在 trace 中至少包含 6 个节点 span，其中 2 个是 agent span。

**非目标**

- 不改变视觉联动的触发条件、幂等语义与失败收敛策略。
- 不引入真实 LLM 调用（继续使用 `mock_fixture`，并在输出中保留模拟标记）。
- 不做首页时间轴与 `/dashboard/story` 端点（见 §9）。

## 4. 设计

### 4.1 目标 DSL

节点与边对照 `园区周界巡检（演示）`，标识与标题按视觉任务语义调整：

```json
{
  "nodes": [
    { "id": "start",           "type": "start",     "title": "接收视觉任务",       "timeout_ms": 60000,  "position": { "x": 40,   "y": 160 } },
    { "id": "vision",          "type": "agent",     "title": "视觉事件分析",       "agent": "demo-vision", "timeout_ms": 60000, "position": { "x": 260, "y": 160 } },
    { "id": "condition",       "type": "condition", "title": "是否有可回溯结论",   "expression": "$vision.output.summary != ''", "timeout_ms": 60000, "position": { "x": 500, "y": 160 } },
    { "id": "approval",        "type": "approval",  "title": "研判结论发布审批",   "approvers": ["operator"], "timeout_ms": 3600000, "position": { "x": 740, "y": 160 } },
    { "id": "report",          "type": "agent",     "title": "生成研判报告",       "agent": "demo-report", "input_map": { "input": "$input", "vision": "$vision.output" }, "timeout_ms": 60000, "position": { "x": 980, "y": 160 } },
    { "id": "end_report",      "type": "end",       "title": "研判完成",           "timeout_ms": 60000,  "position": { "x": 1220, "y": 160 } },
    { "id": "end_insufficient","type": "end",       "title": "证据不足结束",       "timeout_ms": 60000,  "position": { "x": 740,  "y": 360 } }
  ],
  "edges": [
    { "from": "start",     "to": "vision" },
    { "from": "vision",    "to": "condition" },
    { "from": "condition", "to": "approval",        "when": "true" },
    { "from": "condition", "to": "end_insufficient","when": "false" },
    { "from": "approval",  "to": "report" },
    { "from": "report",    "to": "end_report" }
  ]
}
```

沿用现有约定：假分支单独接 `end_insufficient`，避免同一 end 节点多入边导致输出互相覆盖。

### 4.2 输入映射

触发输入没有单个 `event_id`，而是 `{task_uid, video_filename, event_ids, event_count, summary}`。因此：

- `vision` 节点不写 `input_map`，默认整份 `$input` 传入，避免表达式引用不存在的字段。
- `report` 节点显式映射 `{input: $input, vision: $vision.output}`，与现有富流程一致。

`demo_vision` fixture 的 `content` 是一个 JSON 字符串，含 `summary`、`events`、`evidence`，因此条件表达式 `$vision.output.summary != ''` 可稳定判定为真，走报告分支。

### 4.3 审批节点的两种形态

| 形态 | 行为 | 用途 |
|---|---|---|
| 自动收敛（默认） | 种子脚本以 `operator` 身份 `POST /runs/{id}/approve` | 验收脚本、CI、无人值守演示 |
| 人工介入（`--no-approve`） | 不自动审批，运行停在 `waiting_approval` | 现场演示：让人看到"系统会拦住并等待人签字" |

审批超时设为 1 小时（沿用现有值），避免演示过程中被 timeout 打断。

### 4.4 种子脚本改动

1. `_trigger_workflow_dsl()` 返回 §4.1 的 DSL。
2. 发布判据使用既有 `dsl_hash`（`app/workflow/dsl.py::dsl_hash`，已在 `workflow_versions.dsl_hash` 落库）：按名称取最新已发布版本，比对 `dsl_hash`，不同则创建新版本并发布，相同则跳过。
3. 幂等边界：**以 `dsl_hash` 为判据**，而不是"存在同名工作流就跳过"，否则脚本改完重跑不会生效。
4. 新增命令行开关 `--no-approve`，默认自动审批（保持现有脚本行为不变）。
5. 保留历史版本与历史运行，不做删除。

### 4.5 与视觉联动的关系

`VisionTriggerService` 按 `task_uid` 幂等，**本次改动只对改动后新产生的视觉任务生效**。历史任务（如已有 run 7）不会自动重跑，演示前需要新跑一次识别任务。

## 5. 数据影响

- 无表结构变更、无迁移。
- 新增 1 个工作流版本；每次真实触发新增 1 条运行 + 约 7 个 span。
- 旧版本与旧运行保留，可回滚（回滚方式：重新发布旧版本）。

## 6. 验收标准

| 编号 | 断言 |
|---|---|
| AC1 | 发布后，`/workflows` 中"视觉事件研判（演示）"最新版本节点数 = 7 |
| AC2 | 新跑一次视觉任务后，自动产生 `trigger_type = event` 的运行，其 `trigger_payload.vision_task_uid` 与该任务一致 |
| AC3 | 该运行的 trace 至少包含 6 个节点 span，其中 `span_type = agent` 的至少 2 个 |
| AC4 | operator 审批后，运行终态为 `succeeded`，`output.markdown` 非空 |
| AC5 | 不审批时，运行稳定停在 `waiting_approval`，`nodes` 中 approval 节点带审批元数据且 approvers 含 `operator` |
| AC6 | 同一 `task_uid` 重复触发不产生第二条运行 |

## 7. 风险与对策

| 风险 | 对策 |
|---|---|
| 审批阻塞自动化流程 | 种子脚本默认自动审批；保留 `--no-approve` 开关供现场演示 |
| `demo_vision` fixture 与视觉任务输入不匹配 | fixture 输出与输入无关，固定含 `summary`；AC3 会验证 |
| 视觉推理耗时约 47 秒，演示等待过长 | 演示前预热一次；或直接展示已产生的成功链路，现场再跑一次作为对照 |
| `vision_trigger_enabled = false` 导致联动被跳过 | 演示环境检查项，纳入 runbook |
| 条件表达式判定为假，走"证据不足"分支 | 属预期分支；验收断言走 `end_report`，若命中 `end_insufficient` 视为 fixture 异常需排查 |

## 8. 测试计划

- **单元**：DSL 通过校验（节点类型合法、边完整、condition 两分支齐全、end 节点单入边）。
- **集成**：`seed_workflow_demo.py` 执行 → 触发一次视觉任务 → 自动审批 → 断言 AC2–AC6。
- **回归**：`园区周界巡检（演示）` 的生成与验收逻辑不受影响；`seed_workflow_demo.py` 的既有断言全部保留。

## 9. 不在本 spec 范围

- `/dashboard/story` 聚合端点与首页时间轴布局（依赖本 spec 产出的链路，另立 spec）。
- 演示数据时间新鲜度策略（讨论中，倾向"演示前真跑一次"而非平移时间戳）。
- 首页叙事的信息层级与视觉稿。
