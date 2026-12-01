# 视觉中心前端接入设计（Vision Center Frontend Integration）

- 日期：2026-12-01
- 状态：待评审
- 关联：[视觉闭环补齐设计](./2026-12-01-vision-closed-loop-design.md)（后端契约来源）、[视觉中心规格](./2026-11-26-edgepilot-vision-spec.md)
- 输入：后端本轮已交付证据截图、事件快照、视觉链路 Trace、单任务删除、默认置信度 0.6；前端尚未接入

## 1. 背景与范围

后端 `feat/vision-closed-loop`（已合入 main）补齐了五条能力，但前端仍停留在旧交互：

| 后端能力 | 前端现状 |
| --- | --- |
| 事件 `snapshot_path` / `has_snapshot` 真实可用 | 事件页只显示「有/无」与路径文本，抽屉没有图片 |
| 快照按视频来源解析到 `VISION_STORAGE_DIR` | 前端从未调用 `GET /events/{id}/snapshot` |
| 任务返回 `trace_id`（视觉链路 Trace） | 任务详情只链接 Agent Trace 与工作流运行 |
| `DELETE /vision/tasks/{uid}`（admin） | 前端没有任何删除入口 |
| artifact 帧带 `evidence` 路径 | `VisionFrame` 类型没有该字段，也没有帧 JSON 查看器 |
| 默认置信度 0.6 | 上传页仍默认 0.25，且不校验 900 秒时长 |

本设计只做**既有页面的增量接入**：不改路由结构、不新增依赖、不改后端。

## 2. 代码事实（审计依据）

- `web/src/api/vision.ts:46` `VisionTask` 无 `trace_id`；`:29` `VisionFrame` 无 `evidence`；`:187` `VisionEvent` 无 `snapshot_path/has_snapshot`；`:273` `visionApi` 无删除方法。
- `web/src/api/events.ts` 只有 `getEvent(id)`，没有快照请求。
- `web/src/api/platform.ts:203` 已有 `responseType: 'blob'` 抓图与错误信封解析的现成写法（设备抓图）。
- `web/src/views/vision/Detect.vue:36` `confThreshold = ref(0.25)`；`validate()` 只校验后缀与 200MB，不读时长。
- `web/src/views/vision/Records.vue` 表格无「失败原因」「处理耗时」列，也没有操作列；行点击进入详情。
- `web/src/views/vision/TaskDetail.vue:58` 已持有 `playerRef`；`:63` 有 `selectedDetectionId`；`:366` 链接 Agent Trace；`:388` 链接工作流运行；不读取任何查询参数。
- `web/src/views/vision/TaskDetail.vue` 事件列表只有类型/时间/置信度/级别，没有缩略图与跳帧。
- `web/src/stores/vision.ts:170` 任务事件按 `page=1, size=20` 加载，缩略图请求量上界为 20。
- `web/src/views/Events.vue:228` 「快照」列是「有/无」；`:262` 抽屉只显示 `snapshot_path` 文本。
- `web/src/composables/` 目录尚不存在。
- 路由：`/vision/records/:taskUid`、`/observability/traces/:traceId` 已存在，无需改动。

## 3. 决策记录

| 编号 | 决策 | 选择 | 代价 |
| --- | --- | --- | --- |
| D1 | 快照展示范围 | 事件抽屉 + 任务详情事件列表显示缩略图；事件列表页保持「有/无」 | 列表页不能直接看图，需进抽屉 |
| D2 | 删除入口 | 记录页行内 + 任务详情头部，均仅 admin | 两处都要维护确认与错误文案 |
| D3 | 深链行为 | 自动 seek 到事件帧，并选中该帧第一个检测 | 用户手动拖动后需保证不被反复拉回（一次性） |
| D4 | 缩略图加载 | `IntersectionObserver` 懒加载、并发 ≤3、objectURL 统一回收 | 需要新增小 composable |
| D5 | 时长校验 | 前端读取 `loadedmetadata` 预检，失败放行交后端 | 元数据慢/不可读时前端不拦截 |

## 4. 目标与非目标

### 4.1 目标

- 视觉事件在事件中心与任务详情能看到**真实截图**，并能从事件跳回对应任务帧。
- 任务详情能打开视觉链路 Trace、查看帧级 JSON（含 `evidence`）。
- admin 能在记录页与详情页删除任务，语义与后端一致。
- 上传页默认 0.6，并在前端拦截 >900 秒的视频。

### 4.2 非目标

- 不改后端、不改路由、不新增第三方依赖。
- 不做目标级裁剪图、区域绘制、目标跟踪、实时流。
- 不做事件列表页的内联缩略图（D1）。
- 不改播放器的叠框算法与时间匹配逻辑（已满足需求）。

## 5. 前端消费的接口契约

| 方法 | 路径 | 关键字段 / 语义 |
| --- | --- | --- |
| GET | `/api/v1/vision/tasks` | 每项新增 `trace_id: string \| null` |
| GET | `/api/v1/vision/tasks/{uid}` | 新增 `trace_id` |
| GET | `/api/v1/vision/tasks/{uid}/results` | `frames[i].evidence?: string \| null` |
| GET | `/api/v1/vision/tasks/{uid}/events` | 每项 `snapshot_path`、`has_snapshot` |
| GET | `/api/v1/events/{id}/snapshot` | 需 JWT；200 返回 `image/jpeg`；404 无快照/已清理 |
| DELETE | `/api/v1/vision/tasks/{uid}` | admin；200 `{task_uid, deleted_files, already_purged, purged_at, audit_action}`；409 `task_running`；404 |
| POST | `/api/v1/vision/tasks/{uid}/retry` | 重试清空 `trace_id`，成功后产生新 Trace |

事件深链所需 payload 键：`source === "video_upload"`、`task_uid`、`frame_id`、`timestamp_ms`。

## 6. 设计

### 6.1 API 层与类型

`web/src/api/vision.ts` 增加：

```ts
export interface VisionTask {
  // ...existing
  trace_id: string | null
}

export interface VisionFrame {
  // ...existing
  evidence?: string | null
}

export interface VisionEvent {
  // ...existing
  snapshot_path: string | null
  has_snapshot: boolean
}

export interface VisionDeleteResult {
  task_uid: string
  deleted_files: number
  already_purged: boolean
  purged_at: string | null
  audit_action: string
}

// visionApi
deleteTask(taskUid: string): Promise<VisionDeleteResult>
```

`web/src/api/events.ts` 增加：

```ts
export function getEventSnapshot(eventId: number): Promise<Blob>
```

- 使用 `api.get<Blob>(..., { responseType: 'blob' })`，保证 JWT 头随请求发送。
- 后端错误体在 blob 模式下也是 Blob；调用方按 `ApiError.data instanceof Blob` 解析 `{code,message,data}`，与 `platformApiExtra.capture` 一致。

`web/src/utils/vision.ts` 增加纯函数：

```ts
export function isUploadEvent(payload: Record<string, unknown> | null): boolean
export function eventTaskQuery(event: {
  payload: Record<string, unknown> | null
}): { task_uid: string; frame: number | null; t: number | null } | null
```

- `eventTaskQuery` 只读取字符串 `task_uid` 与有限数字 `frame_id/timestamp_ms`，其他类型一律忽略。

### 6.2 快照获取（鉴权 Blob）

新增 `web/src/composables/useEventSnapshots.ts`：

```ts
type SnapshotState = 'idle' | 'loading' | 'ready' | 'missing' | 'forbidden' | 'error'

interface EventSnapshots {
  url(id: number): string | null
  state(id: number): SnapshotState
  ensure(id: number, enabled: boolean): void
  reset(): void
}
```

行为：
- `ensure(id, true)`：已缓存/加载中直接返回；否则入队，**并发上限 3**。
- 成功：`URL.createObjectURL(blob)` 存入 `Map<number, string>`，state=`ready`。
- 404：state=`missing`（「快照已清理」）；403：state=`forbidden`（「无权限」）；其他：state=`error`（「加载失败」）。
- `onBeforeUnmount` / `reset()`：遍历 Map `revokeObjectURL`，清空 pending 与错误缓存。
- 失败的 id 不自动重试，避免列表滚动造成请求风暴。

### 6.3 记录页 `Records.vue`

**新增列**

| 列 | 内容 | 约定 |
| --- | --- | --- |
| 失败原因 | `error_message \|\| error_code \|\| '—'` | 超长省略 + tooltip；成功任务显示「—」 |
| 处理耗时 | `finished_at - created_at` | 终态显示毫秒格式化；运行中/缺失显示「—」 |
| 操作 | 「删除」按钮 | 仅 `auth.role === 'admin'` 渲染 |

**删除流程**

1. `ElMessageBox.confirm`：标题「删除任务」，正文「将删除视频、结果文件与截图，保留任务摘要与事件记录。」
2. 调 `visionApi.deleteTask(uid)`；按钮进入行级 busy，防重复点击。
3. 错误映射：409 `task_running` → 「任务运行中，请先取消」；404 → 「任务不存在或已删除」；403 → 「无权限」。
4. 成功：`ElMessage.success('已删除 N 个文件')`，停留当前页并 `load()`；若当前页删空且页码 >1，回退一页。

### 6.4 任务详情 `TaskDetail.vue`

**视觉链路 Trace**

- 联动区新增一项「视觉 Trace」：`task.trace_id` 有值时链接 `/observability/traces/{trace_id}`，否则「—」。
- 与「Agent Trace」「工作流运行」并列，三段入口互不替代。

**事件缩略图**

- 事件列表每行在 `has_snapshot` 时渲染缩略图槽位；进入视口后 `snapshots.ensure(id, true)`。
- 点击行：
  1. 取 `payload.timestamp_ms`（缺失时用 `frame_id` 在 `store.frames` 反查）；
  2. `playerRef.seek(ms / 1000)`；
  3. 选中该帧第一个 `detection_id`（没有检测则清空选中）；
  4. 视频缺失/结果已清理时只显示既有提示，不 seek。
- 缩略图失败：`missing` 显示「已清理」，`forbidden` 显示「无权限」，`error` 显示「加载失败」，均不弹全局错误。

**帧 JSON 抽屉**

- 「视频与检测框」面板头部增加「帧 JSON」按钮；`currentFrame` 为空时禁用。
- 抽屉内容：`JSON.stringify(currentFrame, null, 2)`，包含 `evidence` 与全部检测框；只读，不提供下载。

**深链**

- URL：`/vision/records/{task_uid}?frame={frame_id}&t={timestamp_ms}`。
- 解析：`t` 必须是有限非负数，`frame` 必须是有限整数；非法值忽略。
- 触发条件：`store.frames.length > 0` 且 `playerVisible` 为真；用 `hasJumped` 标记保证**只执行一次**。
- 定位：优先 `t/1000`；没有 `t` 时用 `frame` 反查 `timestamp_ms`。
- 目标帧不在已加载窗口：仍按 `t` seek，并提示「目标帧不在当前加载窗口」；不伪造检测框。
- 用户手动拖动后不再次拉回。

**删除**

- 头部操作区（取消/重试/研判旁）增加「删除」，仅 admin。
- 确认文案与 Records 一致；成功后 `router.push({ name: 'vision-records' })`。
- 409/404 处理与 Records 相同。

### 6.5 事件中心 `Events.vue`

- 「快照」列保持「有/无」。
- 抽屉「快照路径」区域改为：
  - `has_snapshot`：懒加载大图（`useEventSnapshots`），显示 `snapshot_path` 文本作为辅助；
  - 无快照：「无快照」；
  - 404：「快照已清理」。
- 上传事件（`isUploadEvent(payload)` 且 `task_uid` 存在）在抽屉显示「查看视觉任务」按钮：
  - 目标 `/vision/records/{task_uid}?frame={frame_id}&t={timestamp_ms}`；
  - 缺少 `frame_id/timestamp_ms` 时只带 `task_uid`。

### 6.6 上传页 `Detect.vue`

- `confThreshold` 默认 0.6；滑块下限 0.05；旁注「事件规则要求 person ≥ 0.6，低于阈值的框不会产生事件」。
- 时长预检：
  - 选择文件后创建 `HTMLVideoElement` + `URL.createObjectURL`；
  - `loadedmetadata` 读取 `duration`，`> 900` 秒则 `fileError` 并禁止提交；
  - 3 秒内未触发元数据事件或读取失败：清理资源并放行，由后端 `422 video_too_long` 兜底；
  - 展示「时长 X 秒」辅助信息；切换文件时释放旧 objectURL。
- 不改变 200MB 与后缀校验。

### 6.7 状态与错误

| 场景 | 表现 |
| --- | --- |
| 快照加载中 | 骨架/占位，不显示破图 |
| 快照 404 | 「快照已清理」 |
| 快照 403 | 「无权限」 |
| 删除 409 | 「任务运行中，请先取消」 |
| 删除 404 | 「任务不存在或已删除」 |
| 深链目标帧未加载 | 提示条 + 仍按时间 seek |
| 后端 503/不可用 | 沿用既有 `ApiError.message` 与 `AsyncState` |

### 6.8 性能与资源

- 缩略图并发 ≤3，进入视口才请求；失败不重试。
- objectURL 在页面卸载时统一回收（`onBeforeUnmount`）；事件抽屉关闭只隐藏图片，不清缓存，避免反复打开重复下载。
- 深链只 seek 一次，避免 `timeupdate` 循环。
- 不引入新依赖，不新增全局状态。

## 7. 测试策略（vitest）

| 文件 | 用例 |
| --- | --- |
| `web/tests/test_vision_api.spec.ts` | `deleteTask` 方法与路径；`getEventSnapshot` 使用 blob |
| `web/tests/test_vision_pages.spec.ts` | Records：失败原因/耗时列、viewer 无删除、admin 确认后调用、409 文案；Detect：默认 0.6、>900 秒拦截、元数据失败放行；TaskDetail：trace 链接、深链只 seek 一次、选中首个检测、帧 JSON 抽屉、快照 404 降级、删除后跳转 |
| `web/tests/test_events_vision.spec.ts`（新） | 上传事件显示「查看视觉任务」且 URL 正确；有快照渲染 Blob URL；无快照与 404 文案 |
| `web/tests/test_vision_utils.spec.ts` | `isUploadEvent` / `eventTaskQuery` 的类型与缺省处理 |

约束：测试不得依赖真实网络；Blob 用 `new Blob([...])`，objectURL 用 stub 计数验证回收。

## 8. 验收标准

| 编号 | 验收 |
| --- | --- |
| AC1 | 事件抽屉能看到上传视频的真实截图；无快照/已清理有明确文案 |
| AC2 | 事件「查看视觉任务」跳到对应任务并定位到事件帧，选中该帧首个检测 |
| AC3 | 任务详情显示视觉 Trace 链接，可打开对应 Trace |
| AC4 | 帧 JSON 抽屉展示 `evidence` 与全部检测框 |
| AC5 | Records 显示失败原因与处理耗时；admin 可删除，viewer/operator 不可见 |
| AC6 | 详情页 admin 可删除并回到记录页 |
| AC7 | 上传页默认 0.6，>900 秒被前端拦截，元数据失败时可提交 |
| AC8 | `npm test` 与 `npm run build` 全绿，无新增依赖、无路由变更 |

## 9. 风险与取舍

| 风险 | 处理 |
| --- | --- |
| 快照需鉴权，`<img src>` 直连会 401 | 统一走 Blob + objectURL |
| 缩略图请求量大 | 仅详情事件（≤20/页）+ 懒加载 + 并发 3 |
| 深链把用户拖动拉回 | `hasJumped` 一次性标记 |
| 删除误触 | admin 限定 + 二次确认 + 明确文案 |
| 前端时长预检失败误拦 | 3 秒超时后放行，由后端兜底 |
| 事件 payload 结构变化 | `eventTaskQuery` 只接受已知类型，缺失即不显示跳转 |
| 删除后快照指针仍存在 | 前端按 404 显示「快照已清理」，不伪造图片 |

## 10. 交付切片

1. **S1**：API 类型/函数、工具函数、`useEventSnapshots`。
2. **S2**：Records 列与删除；Detect 默认值与时长预检。
3. **S3**：TaskDetail 视觉 Trace、事件缩略图/跳帧、帧 JSON、深链、删除。
4. **S4**：Events 快照大图与跳转；README 边界文案；`npm test` + `npm run build`。

## 11. 不在范围

- 事件列表页内联缩略图。
- 快照下载、批量删除、目标级裁剪图。
- 视觉页面的整体改版或设计系统调整。
- 任何后端、迁移、Docker 改动。
