# 视觉闭环补齐设计（Vision Closed Loop Completion）

- 日期：2026-12-01
- 状态：待评审
- 关联：[视觉中心规格](./2026-11-26-edgepilot-vision-spec.md)、[视觉交付说明](./2026-11-26-edgepilot-vision-delivery.md)
- 输入：产品提示词《EdgePilot 四项核心功能完善任务》

## 1. 背景与结论

提示词描述的四项任务——独立 Vision Service、后端任务调度与视频管理、视觉事件幂等与 Agent/Workflow 联动、前端 Vision Center——在仓库中**主体已经交付并有测试覆盖**：

| 提示词要求 | 现有实现 |
| --- | --- |
| 独立 vision-service、YOLO11n、CPU、8 个接口 | `vision-service/app/*`；compose `vision` profile；api 不依赖 vision |
| 200MB / 900 秒 / 抽帧目标 900、上限 2000 | `vision-service/app/config.py`、`jobs.py`；后端 `VisionTaskService` |
| 帧级 JSON artifact、SHA/schema 校验、2 秒轮询 | `vision_result_service.py`、`vision_storage.py`、`vision_sync.py` |
| 签名 URL + HTTP Range | `vision_media.py`；`GET /vision/tasks/{uid}/video` |
| person ≥ 0.6、5 秒冷却、确定性 dedup_key | `vision_event_service.py`；`vision_events` 唯一约束 |
| 触发既有工作流、Vision Agent、审批恢复 | `vision_trigger_service.py`、`vision_agent_service.py` |
| 前端上传 / 列表 / 播放叠框 / 时间匹配 / 统计 / 事件 | `web/src/views/vision/*`、`VisionPlayer.vue` |
| 测试 | 视觉后端 219 个用例；前端 147 个用例 |

本轮**不做重复建设**，只补齐提示词中尚未打通的 6 个断点：

1. **截图证据缺失**：平台已有 `vision_events.snapshot_path`、`GET /events/{id}/snapshot`、事件页「快照」列，但 vision-service 从不产出截图，视频事件的 `has_snapshot` 恒为 `false`；前端也从未展示过图片。
2. **视觉推理与事件生成没有 Trace**：只有 Agent 研判有 `agent_trace_id`；`vision_task_service`/`vision_sync`/`vision_event_service` 均未使用 `Tracer`。
3. **事件中心无法跳回视觉任务**：事件 payload 已有 `task_uid/frame_id/timestamp_ms`，但 Events 页没有入口；TaskDetail 不识别 `?frame=&t=`。
4. **没有单任务删除**：只有 `scripts/vision_cleanup.py` 的批量运维清理。
5. **前端校验与诊断信息不全**：上传前不校验 900 秒；记录列表没有失败原因与处理耗时；没有帧级 JSON 查看器。
6. **两处字面偏差**：状态全栈使用 `running`（提示词写 `processing`）；检测默认置信度 0.25（事件侧已满足 0.6）。

## 2. 代码事实（审计依据）

- `vision-service/app/jobs.py`：任务状态 `pending → running → completed/failed/cancelled`；`state` 含 `started_at`、`finished_at`、`elapsed_ms`。
- `vision-service/app/inference.py`：逐帧 `capture.read()`、`model.predict()`、`make_frame()`；作业目录 `settings.jobs_dir/<task_uid>/`，结果 `result.json`。
- `vision-service/app/standardize.py`：`make_frame` 只输出 `frame_id/timestamp_ms/inference_ms/detections`，schema 版本 `vision-result/v1`。
- `backend/app/services/vision_result_service.py`：`ingest()` 顺序为「结果行 → 事件 → completed → 触发联动」；`_read_verified` 校验字节 SHA、canonical SHA、schema。
- `backend/app/services/vision_event_service.py`：`build_event_candidates` 只取 person 且 conf ≥ `vision_event_conf`（0.6），5 秒冷却，`dedup_key = vision:{uid}:{type}:{frame}:{class}`；插入使用 `ON CONFLICT DO NOTHING`。
- `backend/app/models/event.py`：`vision_events.snapshot_path` 已存在；`backend/app/services/event_service.py::snapshot_file` 以 `settings.storage_dir` 为根解析。
- `backend/app/api/v1/events.py`：`GET /events/{id}/snapshot` 已存在，返回 `FileResponse`。
- `backend/app/observability/tracer.py`：`start_trace`/`start_span` 只接受「当前时间」；`SpanHandle.finish` 用墙钟计算 `duration_ms`；writer 用 `start_time + duration_ms` 推导 `end_time`。
- `backend/app/services/vision_cleanup_service.py`：单任务清理逻辑已存在（删视频 + 作业目录，默认保留汇总并写 `purged_at`，审计 `vision.cleanup`），但未暴露在线接口。
- `web/src/components/vision/VisionPlayer.vue`：`defineExpose({ seek })`；按 `currentTime * 1000` 用 `findFrameAt` 匹配帧。
- `web/src/views/vision/TaskDetail.vue`：已从任务详情链接到 `runs/{id}` 与 `observability/traces/{agent_trace_id}`；不读取查询参数。
- `web/src/views/Events.vue`：抽屉只显示 `snapshot_path` 文本，没有图片与跳转。
- `web/src/views/vision/Detect.vue`：只校验后缀与 200MB；默认 `confThreshold = 0.25`。

## 3. 决策记录

| 编号 | 决策 | 选择 | 代价 |
| --- | --- | --- | --- |
| D1 | 截图证据形态 | 全帧 JPEG，事件复用同帧图；单任务上限 200 张 | 磁盘占用受控；目标级裁剪不做 |
| D2 | 视觉链路 Trace | 独立 `vision.task` Trace，含上传/推理/事件/触发四段 span | 不是单一树；工作流/Agent 用链接串联 |
| D3 | 单任务删除 | 新增 `DELETE /vision/tasks/{uid}`，admin，保留任务摘要 | 视频/artifact/截图删除后不可恢复 |
| D4 | 状态命名 | 保留 `running`，文档声明 `running ≡ processing` | 与提示词字面不一致 |
| D5 | 默认置信度 | 上传页与服务端默认 0.6，仍可下调查看低分框 | 低分框默认不显示 |

## 4. 目标与非目标

### 4.1 目标

- 视觉事件在事件中心能看到**真实截图**，并能从事件跳回任务与对应帧。
- 推理、事件生成、联动进入既有 Trace 体系，任务详情能看到完整阶段链。
- 任务可被单条删除，语义与批量清理一致：**删文件、留摘要、写审计**。
- 前端补齐提示词要求的校验、诊断与 JSON 查看能力。
- 以上全部有自动化测试；真实推理与 Mock LLM 明确区分。

### 4.2 非目标

- 不做摄像头/RTSP 实时流、目标跟踪、转码/HLS、对象存储。
- 不新增消息队列；不使用 Celery 之外的任务系统。
- 不重命名数据库状态值，不重构事件中心，不改工作流执行引擎。
- 不做目标级裁剪图、区域绘制 UI、逐帧实时推送。
- 不引入 Mock 检测结果；没有真实权重时视觉功能保持显式不可用。

## 5. 设计

### 5.1 证据截图链路

数据流：

```
vision-service 抽帧推理
  └─ 命中 person ≥ 0.6 的帧 → 画框 → 写 evidence/frame-XXXXXXXX.jpg
       └─ artifact.frames[i].evidence = "evidence/frame-00000138.jpg"
            └─ 主平台入库事件时写 vision_events.snapshot_path =
               "jobs/<task_uid>/evidence/frame-00000138.jpg"（相对 vision 存储根）
                 └─ GET /events/{id}/snapshot 按来源选择根目录并返回 JPEG
                      └─ Events 页 / 任务详情显示缩略图
```

#### 5.1.1 vision-service 侧

新增 `vision-service/app/evidence.py`：

- `EvidenceWriter(settings)`，方法 `write(job_dir: Path, frame_id: int, frame_bgr, detections: list[dict]) -> str | None`。
- 判定：帧内存在 `class_name == "person"` 且 `confidence >= settings.evidence_conf` 的检测。
- 绘制：只画命中阈值的人形框（颜色固定，线宽按分辨率取 2–4px），左上角写 `person 0.87`。
- 命名：`evidence/frame-{frame_id:08d}.jpg`，与 `frame_id` 一一对应，可重放。
- 上限：每个任务最多 `evidence_max`（默认 200）张，由 writer 内部计数；达到上限后 `write()` 返回 `None` 并置 `stats.truncated=True`。超出上限的帧没有 `evidence`，其事件 `snapshot_path` 为空（前端显示「无快照」，不伪造）。
- 统计：`writer.stats` 暴露 `EvidenceStats(written: int, truncated: bool)`，由引擎写入 `summary.evidence`。
- 原子写：先写 `.tmp` 再 `os.replace`；失败只记 warning 并计数，**不让证据失败拖垮推理**。
- 编码：`cv2.imencode(".jpg", ..., [IMWRITE_JPEG_QUALITY, quality])`，quality 默认 80。

配置（`vision-service/app/config.py`）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `VISION_EVIDENCE_ENABLED` | `true` | 关闭后 artifact 不出现 `evidence` 字段 |
| `VISION_EVIDENCE_CONF` | `0.6` | 与事件规则默认阈值一致 |
| `VISION_EVIDENCE_MAX` | `200` | 单任务上限 |
| `VISION_EVIDENCE_QUALITY` | `80` | JPEG 质量 |

artifact 变更（向后兼容，schema 仍为 `vision-result/v1`）：

```json
{
  "frame_id": 138,
  "timestamp_ms": 5520,
  "inference_ms": 41.2,
  "detections": [ ... ],
  "evidence": "evidence/frame-00000138.jpg"
}
```

`summary.evidence = {"written": 37, "truncated": false, "conf": 0.6}`，仅在启用时出现。旧 artifact 没有该字段，读取方按「无证据」处理。

#### 5.1.2 主平台入库

- `vision_event_service.build_event_candidates` 在 `_candidate` 中带上 `snapshot_path`：
  - 仅当 `frame.get("evidence")` 匹配 `^evidence/frame-\d{1,12}\.jpg$`；
  - 值为 `f"jobs/{task.task_uid}/{evidence}"`（相对 vision 存储根）。
- `generate()` 把 `snapshot_path` 写入 `vision_events`；`ON CONFLICT DO NOTHING` 保证重放不覆盖。
- 路径校验在读取端再做一次：`resolve_snapshot_path` 拒绝绝对路径、`..`、越界。

#### 5.1.3 快照根目录解析

`vision_events.snapshot_path` 目前统一相对 `settings.storage_dir` 解析；但 compose 中 api 的 `STORAGE_DIR` 默认 `./var`，而 `VISION_STORAGE_DIR=/data/vision`，两者不同根。设计：

- `EventService.snapshot_file(row, storage_dir, vision_root=None)`：
  - 若 `row.payload.get("source") == "video_upload"` 且 `vision_root` 提供，则以 `vision_root` 为根；
  - 其他来源（edge-agent/MQTT）保持以 `storage_dir` 为根，行为不变。
- `GET /events/{id}/snapshot` 同时传入 `settings.vision_storage_root()`。
- 这样不需要改部署路径，也不需要把视觉文件搬进 `storage_dir`。

#### 5.1.4 清理后的降级

- `scripts/vision_cleanup.py` 与新的 DELETE 会删除作业目录（含 `evidence/`），事件行仍保留 `snapshot_path`。
- 读取端文件缺失时返回 404（既有行为）；前端 `<img>` 加载失败显示「快照已清理」，不伪造占位图。
- 不在清理时批量改事件行：避免扩大删除事务范围，也保留「曾经有截图」的事实。

#### 5.1.5 前端

- `web/src/api/events.ts` 增加 `fetchEventSnapshot(eventId): Promise<Blob>`，复用 `api` 的鉴权头。
- Events 页：
  - 「快照」列有图时显示 64×36 缩略图（objectURL，组件卸载时 revoke）；
  - 抽屉展示大图与「查看视觉任务」按钮。
- TaskDetail：
  - 视觉事件列表每行显示缩略图，点击后 `playerRef.seek(timestamp_ms / 1000)` 并选中该帧第一个检测；
  - 事件行提供「查看快照」链接（新窗口或对话框）。

### 5.2 视觉链路 Trace

#### 5.2.1 Trace 结构

在 `VisionResultService.ingest` 中创建一条 Trace（仅当 `task.trace_id` 为空时）。创建位置在 `_read_verified` **之前**：artifact 校验失败也要留下失败 Trace，而不是静默跳过。

```
vision.task.<task_uid>            source=vision_task, status=succeeded
├─ vision.upload        created_at → dispatched_at(或 started_at)
├─ vision.inference     started_at → finished_at（优先取远端 state）
├─ vision.events        ingest 内实测耗时
└─ vision.trigger       _trigger 实测耗时
```

- 根 span 与子 span 的 `span_type` 均为 `vision`；前端标签新增「视觉」。
- 时间来源按优先级：远端 `state.started_at/finished_at` → 本地 `task.started_at/finished_at` → 当前时间。全部是可核对的时间戳，不用假数据填充。
- span 输出：
  - upload：`video_filename`、`file_size_bytes`、`video_sha256`；
  - inference：`processed_frames`、`detection_count`、`inference_ms`、`model_version`、`device`；
  - events：本次新增数、任务累计数、事件类型集合；
  - trigger：`trigger_status`、`workflow_run_id`、`trigger_error`。
- Trace 关闭状态：任务 completed → `succeeded`；artifact 失败或触发异常 → `failed`（触发异常按既有语义不回退任务，但 Trace 记录失败）。
- 重放（任务已完成且已有 `trace_id`）不再创建 Trace；此时手动重触发只更新结果行的联动字段，不追加 span，避免同一任务出现多条同义 Trace。
- OBS 关闭/采样未命中时 `Tracer` 返回 `NullTrace`，`task.trace_id` 保持空，前端隐藏入口——不写假 Trace。

#### 5.2.2 Tracer 向后兼容扩展

`Tracer.start_trace`、`Tracer.start_span` 增加可选 `start_time: datetime | None = None`；`SpanHandle.finish`、`TraceHandle.close` 增加可选 `end_time`。默认值保持现有行为（`datetime.now(timezone.utc)` / 墙钟），writer 不需要改：它用 `start_time + duration_ms` 推导 `end_time`。

这是对受保护子系统的**纯增量**修改：未传参的既有调用路径行为不变，并由回归测试锁定。

#### 5.2.3 落库与展示

- 迁移 0008：`vision_tasks` 增加 `trace_id String(32) NULL`。
- `VisionTaskOut` 增加 `trace_id`；列表/详情都返回。
- TaskDetail「联动」区域改为三段入口：
  - 视觉链路 Trace（`trace_id`）；
  - 工作流运行（`workflow_run_id`，既有）；
  - Agent 研判 Trace（`agent_trace_id`，既有）。
- 视觉 Trace 的 trigger span `metadata` 写入 `workflow_run_id`，从 Trace 侧也能定位到工作流运行。
- 说明：工作流/Agent 是独立 Trace，本设计用链接串联，不把跨进程执行塞进同一棵树。

### 5.3 单任务删除

- 路由：`DELETE /api/v1/vision/tasks/{task_uid}`，`require_role("admin")`。
- 语义：
  1. 任务不存在 → 404 `task_not_found`；
  2. `status in (pending, running)` → 409 `task_running`（先取消再删除）；
  3. 已删除（`result.purged_at` 非空且作业目录不存在）→ 200 幂等，`deleted_files=0, already_purged=true`；
  4. 正常删除：删视频文件 + 删作业目录（artifact、证据截图），保留任务行与结果汇总，置 `result.purged_at`，写审计 `vision.cleanup`（`detail.actor/task_uid/deleted_files/purge_db=false`）。
- 复用 `VisionCleanupService`：抽出 `purge_task(task, actor=...)`，批量清理与在线删除共享同一实现。
- 前端：Records 行内「删除」（仅 admin），二次确认弹窗写明「将删除视频与截图，保留任务摘要」；成功后刷新列表，若当前在详情页则回到列表。
- 不做批量删除接口；批量仍走运维脚本。

### 5.4 事件中心 → 视觉任务深链

- URL 约定：`/vision/records/{task_uid}?frame={frame_id}&t={timestamp_ms}`。
- Events 页：
  - 当 `payload.source === "video_upload"` 且 `payload.task_uid` 存在时，抽屉显示「查看视觉任务」；
  - 跳转携带 `frame_id` 与 `timestamp_ms`。
- TaskDetail：
  - 读取 `t`（毫秒）与 `frame`；
  - 等结果帧加载完成且播放器可见后执行一次 `seek(t / 1000)`；
  - 选中该帧第一个检测（`detection_id`），高亮框与目标面板同步；
  - `t` 缺失时用 `frame` 在已加载帧中反查 `timestamp_ms`；
  - 只执行一次，避免用户手动拖动后被反复拉回。
- 帧级 JSON：
  - 当前帧面板增加「帧 JSON」按钮，打开抽屉展示 `JSON.stringify(currentFrame, null, 2)`；
  - 无当前帧时按钮禁用。

### 5.5 前端其余补齐

| 项 | 设计 |
| --- | --- |
| 时长校验 | 选择文件后用 `URL.createObjectURL` + `loadedmetadata` 读取时长；> 900 秒直接拦截并提示；元数据读取失败时放行，由服务端兜底并展示其错误 |
| 默认置信度 | `Detect.vue` 默认 0.6，滑块下限 0.05；文案注明「事件规则要求 person ≥ 0.6」 |
| 失败原因 | Records 增加「失败原因」列：`error_message` 优先，缺省 `error_code`，超长省略并 tooltip |
| 处理耗时 | Records 增加「处理耗时」列：`finished_at - created_at`，缺失显示「—」 |
| 服务不可用 | 上传/列表沿用后端 503 文案；Overview 已有 `reachable=false` 卡片；任务详情在 `video_missing/artifact_purged` 时给出明确说明（既有） |
| 状态命名 | 前端标签保持「识别中」；文档声明 API 值 `running` 等价于提示词的 `processing` |

### 5.6 默认置信度对齐

- `backend/app/core/config.py`：`vision_default_conf` 0.25 → 0.6。
- `vision-service/app/config.py`：`default_conf` 0.25 → 0.6。
- 事件阈值 `vision_event_conf` 保持 0.6。
- 影响：不显式传参的调用默认只看 ≥0.6 的框；显式传 0.25 的既有测试与调用不受影响（逐个核对断言）。

## 6. 数据模型与迁移

- 迁移 `0008_vision_trace.py`：
  - `ALTER TABLE vision_tasks ADD COLUMN trace_id VARCHAR(32) NULL`；
  - 无索引（按 trace_id 查询走 Trace 页，不从任务表反查）。
- 无其他表结构变更；`snapshot_path`、`purged_at` 已存在。
- 数据回填：不回填旧任务 `trace_id`；旧 artifact 无 `evidence`，事件 `has_snapshot` 继续为 false。

## 7. API 变更

| 方法 | 路径 | 变更 | 权限 |
| --- | --- | --- | --- |
| DELETE | `/api/v1/vision/tasks/{task_uid}` | 新增 | admin |
| GET | `/api/v1/vision/tasks/{task_uid}` | 响应增加 `trace_id` | 登录 |
| GET | `/api/v1/vision/tasks` | 列表项增加 `trace_id` | 登录 |
| GET | `/api/v1/events/{event_id}/snapshot` | 视觉事件按 vision 存储根解析 | 登录 |

`DELETE` 响应示例：

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "task_uid": "0f6c…",
    "deleted_files": 12,
    "already_purged": false,
    "purged_at": "2026-12-01T08:12:33Z",
    "audit_action": "vision.cleanup"
  },
  "trace_id": null
}
```

错误：`404 task_not_found`、`409 task_running`。

## 8. 验收标准

| 编号 | 验收 | 对应提示词测试项 |
| --- | --- | --- |
| AC1 | 真实视频上传后，artifact 含 `evidence` 路径，文件为可解码 JPEG 且画有框 | 1 |
| AC2 | 事件行 `snapshot_path` 指向存在的 JPEG，`GET /events/{id}/snapshot` 返回 `image/jpeg` | 1、5 |
| AC3 | 非法输入（格式/大小/时长）仍按既有错误码拒绝，不产生证据文件 | 2 |
| AC4 | vision-service 不可达时任务失败/降级语义不变，不产出占位截图 | 3 |
| AC5 | 重放同一 artifact 不新增事件、不覆盖 snapshot_path、不新建 Trace | 4、7 |
| AC6 | 签名视频 URL + Range 行为不回归 | 5 |
| AC7 | 跨租户访问任务、结果、截图均 404 | 6 |
| AC8 | 视觉事件触发既有工作流，trigger span 记录 `workflow_run_id` | 8 |
| AC9 | Vision Agent 能读到同一事件的 `task_uid/frame_id/bbox/confidence`（既有符号化测试） | 9 |
| AC10 | 任务详情可从 `trace_id` 打开视觉 Trace，并看到 upload/inference/events/trigger 四段 | 10 |
| AC11 | 前端：缩略图、深链跳帧、帧 JSON、时长校验、失败原因、删除任务 | 11 |
| AC12 | 节点/MQTT/Agent/Workflow/权限/Trace 既有测试全绿 | 12 |

## 9. 风险与取舍

| 风险 | 处理 |
| --- | --- |
| 改 `Tracer` 触碰受保护子系统 | 纯可选参数，默认行为不变；新增单测锁定未传参路径 |
| 追溯型 span 的写入时间晚于发生时间 | 仅是「入库时间」与「发生时间」不同；`start_time/duration` 全部取真实记录，文档说明 |
| 证据截图占磁盘 | 单任务上限 200 张、JPEG 80；随作业目录一起清理 |
| 事件快照指向已删文件 | 读取 404、前端显示「快照已清理」；不伪造占位图 |
| `STORAGE_DIR` 与 `VISION_STORAGE_DIR` 不同根 | 按事件来源选择解析根；不影响 edge-agent 快照 |
| 默认置信度改为 0.6 后低分框不可见 | 滑块可下调；事件规则本就是 0.6，默认行为更一致 |
| 旧任务无 trace/evidence | 不做回填；前端按空值隐藏入口 |

## 10. 测试策略

- **vision-service**：证据写入单测（阈值、上限、命名、原子写、失败降级）；真实权重可用的集成用例验证 JPEG 可解码；不可用时跳过并明确原因。
- **backend 单元**：Tracer 显式时间戳；证据路径正则；事件 payload 快照映射；状态等价文档断言不需要测试。
- **backend 集成**：artifact→事件 snapshot_path；`/events/{id}/snapshot` 双根解析；ingest 创建 Trace 且重放不重建；DELETE 语义（404/409/幂等/审计）；租户隔离。
- **前端**：深链 seek 只执行一次；帧 JSON 抽屉；上传时长拦截（mock `loadedmetadata`）；失败原因列；删除二次确认；快照缩略图 onerror 降级。
- **真实链路**：用真实视频跑一次上传→推理→事件→截图→Trace，记录证据到 `docs/evidence/vision/`。

## 11. 交付拆分

1. Tracer 可选时间戳 + 单测。
2. vision-service 证据写入 + artifact 字段 + 测试。
3. 后端事件快照接线 + 双根解析 + 测试。
4. 后端视觉 Trace + 迁移 0008 + 测试。
5. DELETE API + 清理服务复用 + 测试。
6. 前端证据展示、深链、帧 JSON。
7. 前端校验、失败原因、耗时、默认值、删除入口。
8. 文档与真实链路验收。

## 12. 不在本轮范围

- 摄像头/RTSP/WebRTC 实时流与 HLS 转码。
- 目标跟踪 `track_id`、区域绘制 UI。
- 对象存储与多 API 副本。
- 事件中心整体改版（仅增加视觉事件跳转与缩略图）。
- 状态值重命名与数据库回填。

## 13. 接口契约（测试锁定）

以下签名是实现必须满足的最小契约；测试按此编写。

### 13.1 vision-service

```python
# app/config.py
evidence_enabled: bool = True      # VISION_EVIDENCE_ENABLED
evidence_conf: float = 0.6         # VISION_EVIDENCE_CONF
evidence_max: int = 200            # VISION_EVIDENCE_MAX
evidence_quality: int = 80         # VISION_EVIDENCE_QUALITY

# app/evidence.py
class EvidenceStats:               # frozen dataclass
    written: int
    truncated: bool

class EvidenceWriter:
    def __init__(self, settings: Settings) -> None: ...
    @property
    def stats(self) -> EvidenceStats: ...
    def write(self, job_dir: Path, frame_id: int,
              frame: Any, detections: list[dict]) -> str | None: ...

# app/standardize.py
def make_frame(*, frame_id, timestamp_ms, inference_ms, detections,
               evidence: str | None = None) -> dict: ...

# app/inference.py
class YoloEngine:
    def __init__(self, registry, settings,
                 evidence_writer: EvidenceWriter | None = None) -> None: ...
```

- 作业目录 = `settings.jobs_dir / spec.task_uid`；writer 返回相对该目录的路径。
- 默认 `evidence_writer=None` 时：`settings.evidence_enabled` 为真则自建 `EvidenceWriter(settings)`，否则不写。
- 写成功时 `frames[i]["evidence"]` 为该相对路径；`artifact["summary"]["evidence"] = {"written": n, "truncated": bool, "conf": 0.6}`，仅在启用证据时出现。

### 13.2 主平台

```python
# app/observability/tracer.py
def start_trace(self, name, *, source="workflow_run", user_id=None,
                session_id=None, input=None, metadata=None,
                start_time: datetime | None = None): ...
def start_span(self, name, span_type, *, attempt=1, agent_id=None,
               agent_version=None, node_id=None, tool_id=None,
               version=None, start_time: datetime | None = None): ...

# app/observability/span.py
SpanHandle.finish(status="succeeded", *, end_time: datetime | None = None)
TraceHandle.close(status="succeeded", *, end_time: datetime | None = None)

# app/services/event_service.py
EventService.snapshot_file(row, storage_dir, vision_root=None) -> tuple[Path, str]

# app/api/v1/events.py
def get_vision_storage_dir() -> str:   # FastAPI 依赖，可被测试覆盖

# app/services/vision_event_service.py
# build_event_candidates 的候选项包含 snapshot_path: str | None
# generate 把 snapshot_path 写入 vision_events

# app/services/vision_cleanup_service.py
async def purge_task(self, task: VisionTask, *, actor: str) -> int: ...

# app/api/v1/vision.py
DELETE /api/v1/vision/tasks/{task_uid}   # admin
```

- Trace：`source="vision_task"`，根 span `vision.task.{task_uid}`，子 span `vision.upload` / `vision.inference` / `vision.events` / `vision.trigger`，`span_type="vision"`；`task.trace_id` 落库。
- 快照路径：`jobs/{task_uid}/{frame["evidence"]}`；`snapshot_path` 只接受 `evidence/frame-XXXXXXXX.jpg`。
- DELETE 响应：`{task_uid, deleted_files, already_purged, purged_at, audit_action}`；404/409(`task_running`)/403。
- `VisionTaskOut.trace_id: str | None`。
- `vision_default_conf` 默认 0.6；vision-service `default_conf` 默认 0.6。
