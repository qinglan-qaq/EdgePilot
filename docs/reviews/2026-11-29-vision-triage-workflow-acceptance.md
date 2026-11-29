# 视觉事件研判工作流补全 · 集成验收报告（AC1–AC6）

| 项目 | 内容 |
|---|---|
| 验收日期 | 2026-11-29 |
| 验收范围 | `docs/specs/2026-11-29-vision-triage-workflow-design.md` §6 的 AC1–AC6 |
| 被测分支 | `feat/vision-triage-workflow` @ `9740505` |
| 被测工作流 | 视觉事件研判（演示），workflow id = 4，验收时发布版本 = v2 |
| 验收方式 | 真实上传视频 → 真实推理 → 真实联动 → operator 人工审批 → 联动重放 |
| 结论 | **AC1–AC6 全部通过**；存在 1 项已授权的参数偏差与 2 项非阻塞观察项，见 §2、§8 |

## 0. 环境与前置

- 容器：api / worker / scheduler / postgres / redis / rabbitmq / mosquitto / vision 共 8 个，均 `running`，vision 为 `healthy`。
- `VISION_TRIGGER_ENABLED=true`（`docker/compose/docker-compose.yml:81`）。
- 演示账号：`admin@edgepilot.local`、`operator@edgepilot.local`，密码 `edgepilot-demo`。
- 验收前状态：工作流 4 仅有 v1（2 节点 / 1 边，创建于 2026-11-26T20:40:00Z），与计划描述一致。
- 执行期间未修改任何业务代码、迁移或数据；`git status` 仅显示 `docs/reviews/` 为未跟踪目录（验收文档本身）。

## 1. Step 1 发布新版本（AC1 背景）

命令（`E:\EdgePilot\backend`）：

```bash
SEED_PASSWORD='edgepilot-demo' F:/Anaconda_env/edgepilot/python.exe scripts/seed_workflow_demo.py
```

原始输出：

```text
夹具已生成：demo_vision.json, demo_report.json（事件 #35）
工作流已就绪：园区周界巡检（演示）#1（复用当前版本）
视觉联动工作流已就绪：视觉事件研判（演示）#4（已发布/已更新）
{
  "workflow_id": 1,
  "vision_trigger_workflow": {
    "name": "视觉事件研判（演示）",
    "id": 4,
    "published": true
  },
  "vision_agent_id": 1,
  "report_agent_id": 2,
  "event": { "event_id": 35, "zone": "东门大厅", "event_type": "dwell" }
}
```

发布后校验（`GET /api/v1/workflows/4/versions`）：

```text
versions: 2
 - version 2  nodes 7  edges 6  created 2026-11-29T15:51:56.520385Z
   node ids: ['start', 'vision', 'condition', 'approval', 'report', 'end_report', 'end_insufficient']
 - version 1  nodes 2  edges 1  created 2026-11-26T20:40:00.206774Z
```

`GET /api/v1/workflows/4`：`current_version: 2`、`status: published`。

> 与计划的字面差异：计划预期输出"已发布新版本"，实际脚本对触发工作流打印的是"（已发布/已更新）"。`published: true` 与版本数 2 证明新版本确已发布，不影响 AC。该字面量差异不是本次改动引入的（种子脚本原样）。

## 2. 参数偏差说明（经控制方裁定后执行）

### 2.1 现象：默认参数上传命中去重

按 runbook 第一版执行默认参数上传：

```bash
curl -s -X POST "http://127.0.0.1:8000/api/v1/vision/tasks" \
  -H "Authorization: Bearer $TOKEN" \
  -F "file=@vision-service/var/samples/vtest.avi;type=video/x-msvideo"
```

返回 HTTP 200，但原始响应表明命中去重，返回的是 3 天前的既有任务：

```json
{
  "deduplicated": true,
  "task": {
    "task_uid": "0c3649fd-beda-4a22-87e6-0c608dc744cc",
    "status": "completed",
    "conf_threshold": 0.25,
    "target_samples": 900,
    "frame_stride": 1,
    "created_at": "2026-11-26T20:40:58.089583Z",
    "finished_at": "2026-11-26T20:41:49.313079Z",
    "detection_count": 6790
  }
}
```

原因（代码事实）：上传去重键为 `fingerprint(tenant, sha256, model, version, conf_threshold, target_samples, stride, zones)`，`VisionRepo.get_by_dedup` 只按 `tenant_id + dedup_key` 查询，没有时间过滤（`backend/app/services/vision_task_service.py:201-216`、`backend/app/repositories/vision_repo.py:61-67`）。该既有任务已关联 run 7（workflow v1，2 节点），因此默认参数重传既不会重新推理，也不会产生新的 `trigger_type=event` 运行；`retry` 对 completed 任务返回 409，无法在允许范围内制造新任务。

### 2.2 本次验收采用的偏差

经控制方裁定，使用**非默认** `target_samples=300` 重新上传，其余参数保持默认（`conf_threshold=0.25`，`frame_stride` 由服务端按采样目标推导为 3）：

```bash
curl -s -X POST "http://127.0.0.1:8000/api/v1/vision/tasks" \
  -H "Authorization: Bearer $TOKEN" \
  -F "file=@vision-service/var/samples/vtest.avi;type=video/x-msvideo" \
  -F "target_samples=300"
```

返回 `deduplicated: false`，新任务：

```json
{
  "task_uid": "3402d1b9-abe7-48b6-9263-04a6fe241324",
  "status": "pending",
  "conf_threshold": 0.25,
  "target_samples": 300,
  "frame_stride": 3,
  "created_at": "2026-11-29T15:53:57.134992Z",
  "video_filename": "vtest.avi"
}
```

### 2.3 偏差对 AC 的影响

不影响 AC2–AC6 的判定。AC2–AC6 验收的是"视觉任务完成 → 自动联动 → v2 七节点链路 → 审批 → 成功 → 幂等"这条链路结构与联动行为，与检测数量、采样密度无关。本次仍是同一份真实视频、真实推理服务、真实事件（16 条）、真实联动与真实人工审批，未修改去重逻辑、未删除数据、未改业务代码。

与默认参数的唯一可观察差异是检测数量（本任务 2259 次检测 / 16 条事件，旧任务 6790 次检测 / 16 条事件），事件数相同，不影响研判链路的触发与分支。

### 2.4 如需用默认参数复跑（仅记录，未执行）

需要先消除同一指纹的历史任务，例如清理 `vision_tasks` 中该 `dedup_key` 的行（会连带删除 run 7 这条历史证据），或换一个内容不同的视频文件。以下仅为线索，本次未执行：

```sql
-- 仅示意，请勿在保留历史证据的环境执行
SELECT task_uid, created_at, dedup_key FROM vision_tasks WHERE task_uid = '0c3649fd-beda-4a22-87e6-0c608dc744cc';
```

## 3. AC2：自动产生 event 运行，且 vision_task_uid 一致

任务轮询（每 10 秒）：

```text
23:54:04 try=1 -> running 0
23:54:14 try=2 -> running 53
23:54:25 try=3 -> completed 100
```

任务终态（UTC）：`finished_at = 2026-11-29T15:54:24.247994Z`，`detection_count = 2259`，`event_count = 16`，`inference_ms = 23703`，`processed_frames = 265`。

随后查询 `GET /api/v1/runs?page=1&size=3`，最新一条为自动产生：

```json
{
  "id": 8,
  "workflow_id": 4,
  "workflow_name": "视觉事件研判（演示）",
  "workflow_version": 2,
  "status": "waiting_approval",
  "trigger_type": "event",
  "created_at": "2026-11-29T15:54:24.255298Z",
  "trace_id": "dc92cf0af0cbf04e10af875288600087",
  "trigger_payload": {
    "source": "vision",
    "first_event_id": 349,
    "vision_task_id": 2,
    "vision_task_uid": "3402d1b9-abe7-48b6-9263-04a6fe241324",
    "vision_event_ids": [349, 350, 351, 352, 353, 354, 355, 356, 357, 358, 359, 360, 361, 362, 363, 364]
  }
}
```

判定依据：
- 运行在任务 `finished_at` 之后约 7 ms 自动创建（15:54:24.247994Z → 15:54:24.255298Z），未经过任何手工建运行接口；
- `trigger_type = "event"`；
- `trigger_payload.vision_task_uid = "3402d1b9-abe7-48b6-9263-04a6fe241324"`，与本任务一致；
- `workflow_version = 2`（即 Step 1 发布的七节点版本）。

**AC2 判定：通过。** 实测 run_id = 8，workflow_version = 2，vision_task_uid 完全一致。

## 4. AC3：trace 至少 6 个节点 span，其中 agent ≥ 2

审批前（运行停在 `waiting_approval` 时）快照：`total 5`，分布 `{'workflow': 1, 'start': 1, 'agent': 1, 'condition': 1, 'approval': 1}`。

审批完成、运行成功后，查询 `GET /api/v1/observability/traces/dc92cf0af0cbf04e10af875288600087/spans`：

```text
total 7
span_type distribution: {'workflow': 1, 'start': 1, 'agent': 2, 'condition': 1, 'approval': 1, 'end': 1}
agent count: 2
non-workflow node spans: 6
 - workflow | workflow.视觉事件研判（演示） | node_id=None | succeeded | dur_ms=18377.32
 - start    | node.start    | node_id=start           | succeeded | dur_ms=0.25
 - agent    | node.vision   | node_id=vision          | succeeded | dur_ms=36.70
 - condition| node.condition| node_id=condition       | succeeded | dur_ms=4.04
 - approval | node.approval | node_id=approval        | succeeded | dur_ms=18216.15
 - agent    | node.report   | node_id=report          | succeeded | dur_ms=11.65
 - end      | node.end_report| node_id=end_report     | succeeded | dur_ms=0.12
```

判定依据：`agent` span = 2（vision、report），满足 ≥ 2；非 workflow 根节点 span = 7 − 1 = 6，满足 ≥ 6。`end_insufficient` 节点未执行（条件为真，走 `end_report`），因此没有它的 span，符合 DSL 设计。

**AC3 判定：通过。** 实测总 span = 7，agent = 2，非根节点 span = 6。

## 5. AC5：不审批时稳定停在 waiting_approval

审批前 `GET /api/v1/runs/8` 的原始节点状态：

```text
status: waiting_approval | workflow_version: 2 | trigger_type: event
output: null
start          start      succeeded
vision         agent      succeeded
condition      condition  succeeded
approval       approval   waiting_approval
  approval = {"decision": null, "by": null, "comment": null, "title": "研判结论发布审批",
              "approvers": ["operator"],
              "created_at": "2026-11-29T15:54:27.474869+00:00",
              "expires_at": "2026-11-29T16:54:27.474869+00:00"}
report         agent      pending
end_report     end        pending
end_insufficient end      pending
```

判定依据：运行状态为 `waiting_approval`；approval 节点带完整审批元数据（title、approvers、created_at、expires_at）；`approvers = ["operator"]`；超时窗口为 1 小时（15:54:27 → 16:54:27），与 spec 约定的 `3_600_000` ms 一致。

**AC5 判定：通过。** 实测状态 waiting_approval，approvers=["operator"]，有效期 3600 秒。

## 6. AC4：operator 审批后 succeeded，output.markdown 非空

审批命令（operator 账号，token 已脱敏）：

```bash
curl -s -X POST "http://127.0.0.1:8000/api/v1/runs/8/approve" \
  -H "Authorization: Bearer <operator-token>" \
  -H 'Content-Type: application/json; charset=utf-8' \
  --data-binary @approve_body.json   # {"comment":"演示审批通过"}
```

审批返回 HTTP 200，运行由 `waiting_approval` 变为 `running`，随后轮询到终态：

```text
23:54:48 try=1 -> succeeded | finished= 2026-11-29T15:54:45.725625Z
```

终态详情：

```text
status: succeeded | version: 2 | trace_id: dc92cf0af0cbf04e10af875288600087
output keys: ['evidence', 'highlights', 'markdown', 'title']
markdown type: str | len: 160
approval: decision=approved by=2 comment=演示审批通过 at=2026-11-29T15:54:45.661862+00:00
节点终态：start/vision/condition/approval/report/end_report = succeeded；end_insufficient = skipped
```

`output.markdown` 原文（160 字符，完整）：

```markdown
# 东门大厅巡检报告

## 结论

- 东门大厅存在 1 条 high 级 dwell 事件，建议现场复核。[1]

## 证据

1. 事件 #35：东门大厅 / dwell / high

> 数据来源：演示种子事件（simulated=true），非真实设备检测结论；
> 原始事件未提供置信度，报告不做估算。
```

**AC4 判定：通过。** 实测终态 `succeeded`，`output.markdown` 长度 160（非空），审批人为 user id 2（operator），审批意见已记录。

## 7. AC6：同一 task_uid 重复触发不产生第二条运行

对 Step 2 的新任务 `3402d1b9-abe7-48b6-9263-04a6fe241324` 连续重放两次：

```text
# 重放前
total: 8
# 重放 #1
{"task_uid":"3402d1b9-abe7-48b6-9263-04a6fe241324","trigger_status":"triggered","workflow_run_id":8,"trigger_error":null}
# 重放 #2
{"task_uid":"3402d1b9-abe7-48b6-9263-04a6fe241324","trigger_status":"triggered","workflow_run_id":8,"trigger_error":null}
# 重放后
total: 8
runs with this vision_task_uid: 1 [8]
```

判定依据：两次重放均返回既有 `workflow_run_id = 8`；运行总数重放前后均为 8；按 `trigger_payload.vision_task_uid` 过滤，该任务恰好只有 1 条运行。

**AC6 判定：通过。** 实测重放 2 次，运行数 8 → 8，该 task_uid 对应运行数 = 1。

## 8. 观察项（不阻塞 AC）

1. **报告内容与任务事件不一致（mock 夹具固定值）**：run 8 的输入事件是 349–364，但 `output.markdown` 引用"事件 #35：东门大厅 / dwell / high"。原因是 `backend/demo/fixtures/llm/demo_report.json` 由种子脚本按事件 #35 生成，是固定 mock 内容（spec 明确不引入真实 LLM），且输出中带 `simulated=true` 标记。AC4 只要求 `output.markdown` 非空，故判定通过；但演示时观众可能误以为报告在讲本次任务的事件，建议后续给 mock 夹具加动态占位或调整文案。
2. **种子脚本字面量**：触发工作流的就绪提示是"（已发布/已更新）"，计划里写的是"已发布新版本"。仅文案差异，`published: true` 与 versions=2 已证实发布成功。
3. **runbook 缺陷（去重）**：见 §2。默认参数重传同一视频会永久命中去重，无法在"不删数据"的前提下复跑。建议把"验收前清理同指纹任务或使用不同采样参数"写进 runbook。

## 9. 判定汇总

| 编号 | 断言 | 实测值 | 判定 |
|---|---|---|---|
| AC1 | 发布后工作流最新版本节点数 = 7 | 工作流 4，`current_version=2`，版本 2 为 7 节点 / 6 边（2026-11-29T15:51:56Z），`status=published` | 通过（证据见 §1） |
| AC2 | 自动产生 `trigger_type=event` 运行，`vision_task_uid` 一致 | run 8，event，v2，uid `3402d1b9-…241324`，任务完成后 7 ms 创建 | 通过 |
| AC3 | trace ≥ 6 个节点 span，`agent` ≥ 2 | 总 span 7；agent 2；非根 span 6 | 通过 |
| AC4 | 审批后 `succeeded`，`output.markdown` 非空 | succeeded，markdown 160 字符 | 通过 |
| AC5 | 不审批时停在 `waiting_approval`，approvers 含 operator | waiting_approval，approvers=["operator"]，超时 3600 s | 通过 |
| AC6 | 同一 `task_uid` 重复触发不产生第二条运行 | 重放 2 次，均返回 run 8；运行总数 8 → 8；该 uid 运行数 = 1 | 通过 |

**总体结论：AC1–AC6 全部通过。** AC1 的发布证据（`current_version=2`、7 节点 / 6 边）见 §1；其余五项断言见 §3–§7。唯一前提是 §2 记录的 `target_samples=300` 参数偏差（已经控制方授权），该偏差不影响上述断言的判定。
