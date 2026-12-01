# 视觉中心前端接入实施计划（Vision Center Frontend Integration）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把后端已交付的证据截图、事件快照、视觉 Trace、单任务删除与默认置信度 0.6 接入现有 Vision 页面与事件中心。

**Architecture:** 只改前端既有页面与 API 客户端；新增一个快照 composable 与一个缩略图组件，统一处理鉴权 Blob、并发、缓存与 objectURL 回收；深链定位用纯函数解析，组件只负责一次性 seek。

**Tech Stack:** Vue 3 `<script setup>`、TypeScript、Element Plus、Pinia、vue-router、Vitest、@vue/test-utils。

**Spec:** `docs/specs/2026-12-01-vision-frontend-design.md`

## Global Constraints

- 不改后端、不改路由、不新增第三方依赖。
- 所有新增注释用中文，风格与现有文件一致。
- 快照接口需要 JWT：一律 `api.get(..., { responseType: 'blob' })`，禁止 `<img src>` 直连。
- objectURL 必须回收；失败不自动重试。
- 删除入口仅 `admin`；viewer/operator 不渲染按钮。
- 深链 seek 只执行一次，用户手动拖动后不再拉回。
- 事件列表页不做内联缩略图；任务详情事件每页最多 20 条。
- 每个任务结束必须提交，提交信息使用任务内给出的原文。

### 本机执行环境

```bash
cd web
npm test -- --run
npm run build
```

单文件调试：

```bash
cd web
npx vitest run tests/test_vision_pages.spec.ts
```

## 文件结构

| 文件 | 责任 | 动作 |
| --- | --- | --- |
| `web/src/api/vision.ts` | 新增字段、删除接口 | 修改 |
| `web/src/api/events.ts` | 快照 Blob 请求 | 修改 |
| `web/src/utils/vision.ts` | 事件 payload 解析、深链解析、时长读取 | 修改 |
| `web/src/composables/useEventSnapshots.ts` | 快照缓存/并发/回收 | 新建 |
| `web/src/components/vision/EventThumb.vue` | 视口懒加载缩略图 | 新建 |
| `web/src/views/vision/Detect.vue` | 默认 0.6、时长预检 | 修改 |
| `web/src/views/vision/Records.vue` | 失败原因/耗时/删除 | 修改 |
| `web/src/views/vision/TaskDetail.vue` | Trace/缩略图/JSON/深链/删除 | 修改 |
| `web/src/views/Events.vue` | 抽屉快照与跳转 | 修改 |
| `web/tests/test_vision_api.spec.ts` | API 契约 | 修改 |
| `web/tests/test_vision_utils.spec.ts` | 纯函数 | 修改 |
| `web/tests/test_event_snapshots.spec.ts` | composable | 新建 |
| `web/tests/test_event_thumb.spec.ts` | 缩略图组件边界 | 新建 |
| `web/tests/test_vision_pages.spec.ts` | 页面行为 | 修改 |
| `web/tests/test_events_vision.spec.ts` | 事件页接入 | 新建 |

AC 覆盖：AC1 → Task 2/6/7；AC2 → Task 1/5/7；AC3/AC4 → Task 5；AC5/AC6 → Task 4/6；AC7 → Task 3；AC8 → Task 8。

---

### Task 1: API 类型、删除接口与纯函数

**Files:**
- Modify: `web/src/api/vision.ts:29-34,46-74,187-196,273-360`
- Modify: `web/src/api/events.ts`
- Modify: `web/src/utils/vision.ts`
- Test: `web/tests/test_vision_api.spec.ts`、`web/tests/test_vision_utils.spec.ts`

**Interfaces:**
- Produces: `VisionTask.trace_id`、`VisionFrame.evidence`、`VisionEvent.snapshot_path/has_snapshot`、`visionApi.deleteTask`、`getEventSnapshot`、`isUploadEvent`、`eventTaskQuery`、`resolveEventJump`、`readVideoDuration`

- [ ] **Step 1: 写失败测试（API）**

`web/tests/test_vision_api.spec.ts` 顶部 mock 增加 `delete`：

```ts
vi.mock('@/api/http', () => ({
  api: {
    get: vi.fn(),
    post: vi.fn(),
    delete: vi.fn(),
  },
}))
```

`beforeEach` 增加：

```ts
vi.mocked(api.delete).mockResolvedValue({} as never)
```

文件末尾追加：

```ts
describe('visionApi 删除与事件快照', () => {
  it('DELETE 使用任务路径', async () => {
    await visionApi.deleteTask('task-1')
    expect(api.delete).toHaveBeenCalledWith('/vision/tasks/task-1')
  })

  it('事件快照走 blob 请求', async () => {
    const { getEventSnapshot } = await import('@/api/events')
    vi.mocked(api.get).mockResolvedValue(new Blob(['x']) as never)
    await getEventSnapshot(9)
    expect(api.get).toHaveBeenCalledWith('/events/9/snapshot', { responseType: 'blob' })
  })
})
```

- [ ] **Step 2: 写失败测试（纯函数）**

`web/tests/test_vision_utils.spec.ts` 末尾追加：

```ts
describe('事件深链与 payload 解析', () => {
  it('只识别 video_upload 且 task_uid 有效的事件', () => {
    expect(isUploadEvent({ source: 'video_upload', task_uid: 't1' })).toBe(true)
    expect(isUploadEvent({ source: 'mqtt', task_uid: 't1' })).toBe(false)
    expect(isUploadEvent(null)).toBe(false)
    expect(eventTaskQuery({ payload: { source: 'video_upload' } })).toBeNull()
    expect(eventTaskQuery({ payload: { source: 'video_upload', task_uid: 't1', frame_id: 7, timestamp_ms: 280 } }))
      .toEqual({ task_uid: 't1', frame: 7, t: 280 })
  })

  it('优先按 t 定位，缺失时按 frame 反查', () => {
    const frames = [
      { frame_id: 0, timestamp_ms: 0, detections: [{ detection_id: '0-0' }] },
      { frame_id: 7, timestamp_ms: 280, detections: [{ detection_id: '7-0' }, { detection_id: '7-1' }] },
    ]
    expect(resolveEventJump({ t: '280' }, frames)).toEqual({
      timestampMs: 280,
      detectionId: '7-0',
    })
    expect(resolveEventJump({ frame: '7' }, frames)).toEqual({
      timestampMs: 280,
      detectionId: '7-0',
    })
    expect(resolveEventJump({ t: 'abc' }, frames)).toBeNull()
    expect(resolveEventJump({}, frames)).toBeNull()
  })
})
```

- [ ] **Step 3: 运行测试确认红**

```bash
cd web
npx vitest run tests/test_vision_api.spec.ts tests/test_vision_utils.spec.ts
```
Expected: 新增用例失败（`deleteTask` 不存在、`getEventSnapshot` 不存在、工具函数未导出）。

- [ ] **Step 4: 补类型与删除接口**

`web/src/api/vision.ts`：

```ts
export interface VisionFrame {
  frame_id: number
  timestamp_ms: number
  inference_ms?: number | null
  detections: VisionDetection[]
  evidence?: string | null
}

export interface VisionTask {
  // ...existing
  trace_id: string | null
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
```

`visionApi` 末尾（`analyzeEvent` 之前）增加：

```ts
  /** 删除任务文件并保留摘要；仅 admin。 */
  deleteTask(taskUid: string): Promise<VisionDeleteResult> {
    return api.delete<VisionDeleteResult>(taskPath(taskUid))
  },
```

- [ ] **Step 5: 事件快照请求**

`web/src/api/events.ts` 末尾：

```ts
/**
 * 读取事件快照；必须带 JWT，因此走 API 客户端而不是 <img src>。
 * 404 表示无快照或已清理，由调用方映射文案。
 */
export function getEventSnapshot(eventId: number): Promise<Blob> {
  return api.get<Blob>(`/events/${encodeURIComponent(String(eventId))}/snapshot`, {
    responseType: 'blob',
  })
}
```

- [ ] **Step 6: 纯函数**

`web/src/utils/vision.ts` 末尾追加：

```ts
/** 事件是否由上传视频产生；只有这类事件能跳回视觉任务。 */
export function isUploadEvent(
  payload: Record<string, unknown> | null | undefined,
): boolean {
  return payload?.source === 'video_upload'
}

export interface EventTaskTarget {
  task_uid: string
  frame: number | null
  t: number | null
}

function finiteNumber(value: unknown): number | null {
  const parsed = typeof value === 'string' ? Number(value) : value
  return typeof parsed === 'number' && Number.isFinite(parsed) ? parsed : null
}

/** 从事件 payload 提取视觉任务深链参数；缺失或类型不符返回 null。 */
export function eventTaskQuery(event: {
  payload: Record<string, unknown> | null
}): EventTaskTarget | null {
  const payload = event.payload
  if (!isUploadEvent(payload)) {
    return null
  }
  const uid = payload?.task_uid
  if (typeof uid !== 'string' || uid.trim() === '') {
    return null
  }
  return {
    task_uid: uid,
    frame: finiteNumber(payload?.frame_id),
    t: finiteNumber(payload?.timestamp_ms),
  }
}

export interface JumpTarget {
  timestampMs: number
  detectionId: string | null
}

/** 解析深链目标：优先 t，其次 frame；无效输入返回 null，不伪造目标。 */
export function resolveEventJump(
  query: Record<string, unknown>,
  frames: readonly {
    frame_id: number
    timestamp_ms: number
    detections?: readonly { detection_id: string }[]
  }[],
): JumpTarget | null {
  const t = finiteNumber(query.t)
  if (t !== null && t >= 0) {
    const frame = findFrameAt(frames, t)
    return {
      timestampMs: t,
      detectionId: frame?.detections?.[0]?.detection_id ?? null,
    }
  }
  const frameId = finiteNumber(query.frame)
  if (frameId === null) {
    return null
  }
  const frame = frames.find((item) => item.frame_id === frameId)
  if (!frame) {
    return null
  }
  return {
    timestampMs: frame.timestamp_ms,
    detectionId: frame.detections?.[0]?.detection_id ?? null,
  }
}

/** 读取本地视频时长（秒）；元数据超时/失败返回 null，由后端兜底。 */
export function readVideoDuration(file: File, timeoutMs = 3000): Promise<number | null> {
  return new Promise((resolve) => {
    const url = URL.createObjectURL(file)
    const video = document.createElement('video')
    let settled = false

    const finish = (value: number | null) => {
      if (settled) {
        return
      }
      settled = true
      video.onloadedmetadata = null
      video.onerror = null
      video.removeAttribute('src')
      video.load()
      URL.revokeObjectURL(url)
      resolve(value)
    }

    const timer = setTimeout(() => finish(null), timeoutMs)
    video.preload = 'metadata'
    video.onloadedmetadata = () => {
      clearTimeout(timer)
      finish(Number.isFinite(video.duration) ? video.duration : null)
    }
    video.onerror = () => {
      clearTimeout(timer)
      finish(null)
    }
    video.src = url
  })
}
```

- [ ] **Step 7: 运行测试确认绿**

```bash
cd web
npx vitest run tests/test_vision_api.spec.ts tests/test_vision_utils.spec.ts
```
Expected: 全绿。

- [ ] **Step 8: 提交**

```bash
git add web/src/api/vision.ts web/src/api/events.ts web/src/utils/vision.ts \
  web/tests/test_vision_api.spec.ts web/tests/test_vision_utils.spec.ts
git commit -m "feat(web): 接入视觉删除/快照接口与深链解析"
```

---

### Task 2: 快照 composable 与缩略图组件

**Files:**
- Create: `web/src/composables/useEventSnapshots.ts`
- Create: `web/src/components/vision/EventThumb.vue`
- Test: `web/tests/test_event_snapshots.spec.ts`

**Interfaces:**
- Consumes: Task 1 的 `getEventSnapshot`
- Produces: `useEventSnapshots(): { url, state, ensure }`；`EventThumb` 组件（props：`eventId`、`hasSnapshot`、`snapshots`）

- [ ] **Step 1: 写失败测试**

`web/tests/test_event_snapshots.spec.ts`：

```ts
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { effectScope } from 'vue'

vi.mock('@/api/events', () => ({
  getEventSnapshot: vi.fn(),
}))

import { ApiError } from '@/api/http'
import { getEventSnapshot } from '@/api/events'
import { useEventSnapshots } from '@/composables/useEventSnapshots'

const created: string[] = []
const revoked: string[] = []

beforeEach(() => {
  vi.clearAllMocks()
  created.length = 0
  revoked.length = 0
  vi.stubGlobal('URL', {
    createObjectURL: vi.fn(() => {
      const url = `blob:${created.length + 1}`
      created.push(url)
      return url
    }),
    revokeObjectURL: vi.fn((url: string) => revoked.push(url)),
  })
})

afterEach(() => {
  vi.unstubAllGlobals()
})

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

describe('useEventSnapshots', () => {
  it('成功缓存 URL，并在作用域销毁时回收', async () => {
    vi.mocked(getEventSnapshot).mockResolvedValue(new Blob(['x']))
    const scope = effectScope()
    const snapshots = scope.run(() => useEventSnapshots())!

    snapshots.ensure(1, true)
    await vi.waitFor(() => expect(snapshots.state(1)).toBe('ready'))
    expect(snapshots.url(1)).toBe('blob:1')

    snapshots.ensure(1, true)
    expect(getEventSnapshot).toHaveBeenCalledTimes(1)

    scope.stop()
    expect(revoked).toEqual(['blob:1'])
  })

  it('404 保留为 missing，500 为 error，不重试', async () => {
    vi.mocked(getEventSnapshot)
      .mockRejectedValueOnce(new ApiError(404, 404, '快照不存在'))
      .mockRejectedValueOnce(new ApiError(500, 500, 'boom'))
    const scope = effectScope()
    const snapshots = scope.run(() => useEventSnapshots())!

    snapshots.ensure(2, true)
    snapshots.ensure(3, true)
    await vi.waitFor(() => {
      expect(snapshots.state(2)).toBe('missing')
      expect(snapshots.state(3)).toBe('error')
    })
    snapshots.ensure(2, true)
    expect(getEventSnapshot).toHaveBeenCalledTimes(2)
    scope.stop()
  })

  it('并发不超过 3', async () => {
    const gates = [deferred<Blob>(), deferred<Blob>(), deferred<Blob>(), deferred<Blob>()]
    let call = 0
    vi.mocked(getEventSnapshot).mockImplementation(() => gates[call++].promise)
    const scope = effectScope()
    const snapshots = scope.run(() => useEventSnapshots())!

    for (const id of [10, 11, 12, 13]) {
      snapshots.ensure(id, true)
    }
    expect(getEventSnapshot).toHaveBeenCalledTimes(3)

    gates[0].resolve(new Blob(['a']))
    await vi.waitFor(() => expect(getEventSnapshot).toHaveBeenCalledTimes(4))
    gates[1].resolve(new Blob(['b']))
    gates[2].resolve(new Blob(['c']))
    gates[3].resolve(new Blob(['d']))
    await vi.waitFor(() => expect(snapshots.state(13)).toBe('ready'))
    scope.stop()
  })
})
```

- [ ] **Step 2: 运行确认红**

```bash
cd web
npx vitest run tests/test_event_snapshots.spec.ts
```
Expected: 模块不存在。

- [ ] **Step 3: 实现 composable**

`web/src/composables/useEventSnapshots.ts`：

```ts
/**
 * 事件快照 URL 池：鉴权 Blob → objectURL，缓存、限流、回收。
 *
 * 关键节点：
 * 1. 快照接口需要 JWT，不能把接口地址直接交给 <img>；
 * 2. 同一 id 只请求一次，失败不自动重试，避免列表滚动造成请求风暴；
 * 3. 作用域销毁（组件卸载）时统一 revoke，避免内存泄漏。
 */

import { onScopeDispose, reactive } from 'vue'

import { getEventSnapshot } from '@/api/events'
import { ApiError } from '@/api/http'

export type SnapshotState =
  | 'idle'
  | 'loading'
  | 'ready'
  | 'missing'
  | 'forbidden'
  | 'error'

export interface EventSnapshots {
  url: (id: number) => string | null
  state: (id: number) => SnapshotState
  ensure: (id: number, enabled: boolean) => void
  reset: () => void
}

const MAX_CONCURRENT = 3
/** 失败态不重试：这些状态再次 ensure 直接返回。 */
const SETTLED = new Set<SnapshotState>(['ready', 'missing', 'forbidden', 'error'])

export function useEventSnapshots(maxConcurrent = MAX_CONCURRENT): EventSnapshots {
  const urls = new Map<number, string>()
  const states = reactive(new Map<number, SnapshotState>())
  const queue: number[] = []
  const pending = new Set<number>()
  let active = 0

  function url(id: number): string | null {
    return urls.get(id) ?? null
  }

  function state(id: number): SnapshotState {
    return states.get(id) ?? 'idle'
  }

  function markError(id: number, cause: unknown): void {
    if (cause instanceof ApiError && cause.status === 404) {
      states.set(id, 'missing')
      return
    }
    if (cause instanceof ApiError && cause.status === 403) {
      states.set(id, 'forbidden')
      return
    }
    states.set(id, 'error')
  }

  function pump(): void {
    while (active < maxConcurrent && queue.length > 0) {
      const id = queue.shift()!
      active += 1
      getEventSnapshot(id)
        .then((blob) => {
          urls.set(id, URL.createObjectURL(blob))
          states.set(id, 'ready')
        })
        .catch((cause: unknown) => {
          markError(id, cause)
        })
        .finally(() => {
          active -= 1
          pending.delete(id)
          pump()
        })
    }
  }

  function ensure(id: number, enabled: boolean): void {
    if (!enabled || !Number.isFinite(id) || id <= 0) {
      return
    }
    if (SETTLED.has(state(id)) || states.get(id) === 'loading' || pending.has(id)) {
      return
    }
    pending.add(id)
    states.set(id, 'loading')
    queue.push(id)
    pump()
  }

  function reset(): void {
    for (const value of urls.values()) {
      URL.revokeObjectURL(value)
    }
    urls.clear()
    states.clear()
    queue.length = 0
    pending.clear()
  }

  onScopeDispose(reset)

  return { url, state, ensure, reset }
}
```

- [ ] **Step 4: 实现缩略图组件**

`web/src/components/vision/EventThumb.vue`：

```vue
<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'

import type { EventSnapshots } from '@/composables/useEventSnapshots'

/**
 * 视口内才请求快照；IntersectionObserver 缺失时直接加载。
 * 快照由页面级 composable 统一缓存，本组件不持有 URL。
 */
const props = defineProps<{
  eventId: number
  hasSnapshot: boolean
  snapshots: EventSnapshots
}>()

const host = ref<HTMLElement | null>(null)
let observer: IntersectionObserver | null = null

function request(): void {
  props.snapshots.ensure(props.eventId, props.hasSnapshot)
  observer?.disconnect()
  observer = null
}

onMounted(() => {
  if (!props.hasSnapshot) {
    return
  }
  if (typeof IntersectionObserver === 'undefined') {
    request()
    return
  }
  observer = new IntersectionObserver(
    (entries) => {
      if (entries.some((entry) => entry.isIntersecting)) {
        request()
      }
    },
    { rootMargin: '120px' },
  )
  if (host.value) {
    observer.observe(host.value)
  }
})

onBeforeUnmount(() => {
  observer?.disconnect()
  observer = null
})

const FALLBACK: Record<string, string> = {
  missing: '已清理',
  forbidden: '无权限',
  error: '加载失败',
}
</script>

<template>
  <div ref="host" class="event-thumb">
    <img
      v-if="snapshots.state(eventId) === 'ready'"
      class="event-thumb__image"
      :src="snapshots.url(eventId) ?? ''"
      alt="事件快照"
    />
    <span v-else class="event-thumb__fallback">
      {{ hasSnapshot ? FALLBACK[snapshots.state(eventId)] ?? '加载中' : '无快照' }}
    </span>
  </div>
</template>

<style scoped>
.event-thumb {
  display: grid;
  width: 72px;
  height: 44px;
  place-items: center;
  overflow: hidden;
  border: 1px solid var(--ep-rule-soft);
  border-radius: 4px;
  background: var(--ep-surface-2);
}

.event-thumb__image {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.event-thumb__fallback {
  color: var(--ep-ink-4);
  font-size: 11px;
}
</style>
```

- [ ] **Step 5: 运行测试与构建**

```bash
cd web
npx vitest run tests/test_event_snapshots.spec.ts
npm run build
```
Expected: 3 passed；构建通过。

- [ ] **Step 6: 提交**

```bash
git add web/src/composables/useEventSnapshots.ts \
  web/src/components/vision/EventThumb.vue \
  web/tests/test_event_snapshots.spec.ts
git commit -m "feat(web): 新增事件快照缓存与懒加载缩略图"
```

---

### Task 3: 上传页默认 0.6 与 900 秒预检

**Files:**
- Modify: `web/src/views/vision/Detect.vue:36-85,150-175`
- Test: `web/tests/test_vision_pages.spec.ts`

**Interfaces:**
- Consumes: Task 1 的 `readVideoDuration`
- Produces: 上传表单默认 `conf_threshold=0.6`；>900 秒前端拦截

- [ ] **Step 1: 写失败测试**

在 `web/tests/test_vision_pages.spec.ts` 的 `识别页上传` 块追加：

```ts
  it('默认置信度为 0.6', async () => {
    const wrapper = await mountPage(Detect, '/vision/detect')
    const file = new File([new Uint8Array(32)], 'gate.mp4', { type: 'video/mp4' })
    const input = wrapper.find('input[type="file"]')
    Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
    await input.trigger('change')
    await wrapper.find('[data-test="upload"]').trigger('click')
    await flushPromises()

    const payload = vi.mocked(visionApi.createTask).mock.calls[0]?.[0] as FormData
    expect(payload.get('conf_threshold')).toBe('0.6')
  })

  it('超过 900 秒时前端拦截且不提交', async () => {
    vi.mocked(readVideoDuration).mockResolvedValueOnce(901)
    const wrapper = await mountPage(Detect, '/vision/detect')
    const file = new File([new Uint8Array(32)], 'long.mp4', { type: 'video/mp4' })
    const input = wrapper.find('input[type="file"]')
    Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
    await input.trigger('change')
    await flushPromises()

    await wrapper.find('[data-test="upload"]').trigger('click')
    await flushPromises()

    expect(visionApi.createTask).not.toHaveBeenCalled()
    expect(document.body.textContent ?? '').toContain('900')
  })
```

测试文件顶部增加模块 mock（保留原实现，只替换时长读取）：

```ts
vi.mock('@/utils/vision', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/utils/vision')>()
  return { ...actual, readVideoDuration: vi.fn().mockResolvedValue(20) }
})
```

并导入：

```ts
import { readVideoDuration } from '@/utils/vision'
```

- [ ] **Step 2: 运行确认红**

```bash
cd web
npx vitest run tests/test_vision_pages.spec.ts -t "默认置信度|900"
```
Expected: 0.6 失败（实际 0.25）；900 秒用例失败（未拦截）。

- [ ] **Step 3: 修改 Detect**

导入：

```ts
import { readVideoDuration } from '@/utils/vision'
```

状态：

```ts
const confThreshold = ref(0.6)
const durationSeconds = ref<number | null>(null)
const probingDuration = ref(false)
```

`handleFileChange` 改为异步预检：

```ts
let durationProbe: Promise<number | null> | null = null

async function handleFileChange(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement | null
  selectedFile.value = input?.files?.[0] ?? null
  fileError.value = null
  submitError.value = null
  durationSeconds.value = null
  durationProbe = null

  if (!selectedFile.value) {
    return
  }
  probingDuration.value = true
  durationProbe = readVideoDuration(selectedFile.value)
  try {
    durationSeconds.value = await durationProbe
  } finally {
    probingDuration.value = false
  }
}
```

`handleUpload` 开头等待未完成的探测：

```ts
async function handleUpload(): Promise<void> {
  if (submitting.value || !canUpload.value) {
    return
  }
  // 元数据探测尚未结束时先等它，避免 >900 秒的视频抢跑提交。
  if (durationProbe !== null && durationSeconds.value === null) {
    durationSeconds.value = await durationProbe
  }
  // ...existing validate/submit
}
```

`validate` 增加时长拦截（放在大小校验之后）：

```ts
  if (durationSeconds.value !== null && durationSeconds.value > 900) {
    return `视频时长 ${Math.round(durationSeconds.value)} 秒，超过 900 秒上限`
  }
```

模板：在置信度滑块下方增加阈值说明；在文件信息处显示时长：

```vue
          <p class="vision-detect__hint">
            事件规则要求 person ≥ 0.6；低于阈值的框仍可显示，但不会产生事件。
          </p>
          <p v-if="probingDuration" class="vision-detect__hint">正在读取视频元数据…</p>
          <p v-else-if="durationSeconds !== null" class="vision-detect__hint">
            视频时长约 {{ Math.round(durationSeconds) }} 秒
          </p>
```

- [ ] **Step 4: 运行测试**

```bash
cd web
npx vitest run tests/test_vision_pages.spec.ts
```
Expected: 全绿（含原有上传用例）。

- [ ] **Step 5: 提交**

```bash
git add web/src/views/vision/Detect.vue web/tests/test_vision_pages.spec.ts
git commit -m "feat(web): 上传页默认置信度 0.6 与 900 秒预检"
```

---

### Task 4: 记录页失败原因、处理耗时与删除

**Files:**
- Modify: `web/src/views/vision/Records.vue:1-12,236-270`
- Test: `web/tests/test_vision_pages.spec.ts`

**Interfaces:**
- Consumes: Task 1 的 `deleteTask`
- Produces: 新列与 admin 删除

- [ ] **Step 1: 写失败测试**

`test_vision_pages.spec.ts` 的 `识别记录页` 块追加：

```ts
  it('展示失败原因与处理耗时', async () => {
    vi.mocked(visionApi.tasks).mockResolvedValue({
      items: [
        {
          ...(makeTasksResponse().items[0] as object),
          status: 'failed',
          error_code: 'inference_failed',
          error_message: '推理失败: GPU oom',
          created_at: '2026-12-01T00:00:00+00:00',
          finished_at: '2026-12-01T00:00:31+00:00',
        },
      ],
      total: 1,
    } as never)
    const wrapper = await mountPage(Records, '/vision/records')
    const text = wrapper.text()
    expect(text).toContain('推理失败: GPU oom')
    expect(text).toContain('31.0 秒')
  })

  it('admin 可以删除，viewer 看不到删除按钮', async () => {
    authState.role = 'admin'
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    vi.mocked(visionApi.deleteTask).mockResolvedValue({
      task_uid: 'task-1',
      deleted_files: 3,
      already_purged: false,
      purged_at: '2026-12-01T00:00:00+00:00',
      audit_action: 'vision.cleanup',
    })
    const wrapper = await mountPage(Records, '/vision/records')
    const button = wrapper.find('[data-test="delete-task"]')
    expect(button.exists()).toBe(true)
    await button.trigger('click')
    await flushPromises()
    expect(confirm).toHaveBeenCalled()
    expect(visionApi.deleteTask).toHaveBeenCalledWith('task-1')

    authState.role = 'viewer'
    const viewerWrapper = await mountPage(Records, '/vision/records')
    expect(viewerWrapper.find('[data-test="delete-task"]').exists()).toBe(false)
  })
```

测试文件导入：

```ts
import { ElMessageBox } from 'element-plus'
```

`vi.mock('@/api/vision')` 的 `visionApi` 对象中增加 `deleteTask: vi.fn()`；`beforeEach` 增加默认实现。

同一文件的 `beforeEach` 增加 objectURL stub（EventThumb 需要；只补静态方法，不替换 URL 构造器）：

```ts
Object.defineProperty(URL, 'createObjectURL', {
  value: vi.fn(() => 'blob:thumb'),
  configurable: true,
})
Object.defineProperty(URL, 'revokeObjectURL', {
  value: vi.fn(),
  configurable: true,
})
```

- [ ] **Step 2: 运行确认红**

```bash
cd web
npx vitest run tests/test_vision_pages.spec.ts -t "失败原因|删除"
```
Expected: 列不存在 / `deleteTask` 不存在。

- [ ] **Step 3: 修改 Records**

导入：

```ts
import { ElMessage, ElMessageBox } from 'element-plus'

import { useAuthStore } from '@/stores/auth'
```

状态与判断：

```ts
const auth = useAuthStore()
const isAdmin = computed(() => auth.role === 'admin')
const deletingUid = ref<string | null>(null)
```

展示函数：

```ts
function failureText(row: VisionTask): string {
  return row.error_message?.trim() || row.error_code || '—'
}

function processedDurationText(row: VisionTask): string {
  if (!row.finished_at || !row.created_at) {
    return '—'
  }
  const start = Date.parse(row.created_at)
  const end = Date.parse(row.finished_at)
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) {
    return '—'
  }
  return formatDurationMs(end - start)
}

async function handleDelete(row: VisionTask): Promise<void> {
  if (!isAdmin.value || deletingUid.value !== null) {
    return
  }
  try {
    await ElMessageBox.confirm(
      '将删除视频、结果文件与截图，保留任务摘要与事件记录。',
      '删除任务',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }

  deletingUid.value = row.task_uid
  try {
    const result = await visionApi.deleteTask(row.task_uid)
    ElMessage.success(`已删除 ${result.deleted_files} 个文件`)
    if (items.value.length === 1 && page.value > 1) {
      page.value -= 1
    }
    await load()
  } catch (cause) {
    const message = errorToMessage(cause)
    ElMessage.error(
      message.includes('运行中') ? '任务运行中，请先取消' : message,
    )
  } finally {
    deletingUid.value = null
  }
}
```

表格列（放到「模型版本」之后、「创建时间」之前）：

```vue
        <el-table-column label="失败原因" min-width="160">
          <template #default="{ row }">
            <el-tooltip :content="failureText(row)" placement="top">
              <span class="vision-records__muted vision-records__ellipsis">
                {{ failureText(row) }}
              </span>
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column label="处理耗时" width="110">
          <template #default="{ row }">{{ processedDurationText(row) }}</template>
        </el-table-column>
        <el-table-column v-if="isAdmin" label="操作" width="90">
          <template #default="{ row }">
            <el-button
              link
              type="danger"
              size="small"
              data-test="delete-task"
              :loading="deletingUid === row.task_uid"
              @click.stop="handleDelete(row)"
            >
              删除
            </el-button>
          </template>
        </el-table-column>
```

- [ ] **Step 4: 运行测试**

```bash
cd web
npx vitest run tests/test_vision_pages.spec.ts
```
Expected: 全绿。

- [ ] **Step 5: 提交**

```bash
git add web/src/views/vision/Records.vue web/tests/test_vision_pages.spec.ts
git commit -m "feat(web): 记录页增加失败原因、处理耗时与删除"
```

---

### Task 5: 任务详情视觉 Trace、帧 JSON 与深链

**Files:**
- Modify: `web/src/views/vision/TaskDetail.vue:1-20,120-220,355-395`
- Test: `web/tests/test_vision_pages.spec.ts`

**Interfaces:**
- Consumes: Task 1 的 `resolveEventJump`；后端 `task.trace_id`
- Produces: 视觉 Trace 链接、帧 JSON 抽屉、一次性深链定位

- [ ] **Step 1: 写失败测试**

`test_vision_pages.spec.ts` 的任务详情块追加：

```ts
  it('展示视觉 Trace 链接与帧 JSON 抽屉', async () => {
    vi.mocked(visionApi.task).mockResolvedValue({
      ...TASK_DETAIL,
      trace_id: 'f'.repeat(32),
    } as never)
    const wrapper = await mountPage(TaskDetail, '/vision/records/task-1', {
      VisionPlayer: VisionPlayerStub,
    })
    await flushPromises()

    expect(wrapper.find(`a[href*="/observability/traces/${'f'.repeat(32)}"]`).exists()).toBe(true)

    const jsonButton = findButtonByText(wrapper, '帧 JSON')
    expect(jsonButton).toBeTruthy()
    await jsonButton?.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('"evidence"')
  })

  it('带 ?t= 时只 seek 一次', async () => {
    seekSpy.mockClear()
    const wrapper = await mountPage(
      TaskDetail,
      '/vision/records/task-1?t=280',
      { VisionPlayer: VisionPlayerStub },
    )
    const player = wrapper.findComponent(VisionPlayerStub)
    expect(player.props('frames').length).toBeGreaterThan(0)
    expect(seekSpy).toHaveBeenCalledTimes(1)
    expect(seekSpy).toHaveBeenCalledWith(0.28)
  })
```

为可测试性，在测试文件里定义 stub：

```ts
import { defineComponent, h } from 'vue'

const seekSpy = vi.hoisted(() => vi.fn())

const VisionPlayerStub = defineComponent({
  name: 'VisionPlayer',
  props: { frames: { type: Array, default: () => [] }, selectedId: { type: String, default: null } },
  setup(props, { emit, expose }) {
    expose({ seek: seekSpy })
    onMounted(() => {
      const frames = props.frames as Array<{ frame_id: number; timestamp_ms: number; detections: unknown[] }>
      emit('frame-change', frames[0] ?? null)
    })
    return () => h('div', { 'data-test': 'vision-player' })
  },
})
```

同时给 `TASK_RESULTS.frames[0]` 的字面量补上：

```ts
evidence: 'evidence/frame-00000000.jpg',
```

测试文件顶部同时需要：

```ts
import { defineComponent, h, onMounted } from 'vue'

vi.mock('@/api/events', () => ({
  getEventSnapshot: vi.fn().mockResolvedValue(new Blob(['x'])),
}))
```

并把 `mountPage` 增加可选 stub 参数：

```ts
async function mountPage(
  component: Component,
  path: string,
  stubs: Record<string, Component> = {},
) {
  // ...existing
  const wrapper = mount(component, {
    attachTo: document.body,
    global: {
      plugins: [ElementPlus, pinia, testRouter],
      stubs,
    },
  })
  // ...
}
```

该用例调用时传 `{ VisionPlayer: VisionPlayerStub }`；`beforeEach` 里 `seekSpy.mockClear()`。

- [ ] **Step 2: 运行确认红**

```bash
cd web
npx vitest run tests/test_vision_pages.spec.ts -t "视觉 Trace|seek"
```
Expected: 无 trace 链接、无「帧 JSON」按钮、seek 未调用。

- [ ] **Step 3: 修改 TaskDetail**

导入：

```ts
import { resolveEventJump } from '@/utils/vision'
```

状态：

```ts
const jsonVisible = ref(false)
const hasJumped = ref(false)
```

Trace 链接：在「Agent 错误」之后增加：

```vue
                <el-descriptions-item label="视觉 Trace">
                  <router-link
                    v-if="task.trace_id"
                    class="task-detail__mono task-detail__trace-link"
                    :to="`/observability/traces/${task.trace_id}`"
                  >
                    {{ task.trace_id }}
                  </router-link>
                  <span v-else class="task-detail__mono">—</span>
                </el-descriptions-item>
```

帧 JSON 按钮：在「视频与检测框」卡片 header：

```vue
            <template #header>
              <div class="task-detail__panel-head">
                <h3 class="task-detail__panel-title">视频与检测框</h3>
                <el-button
                  link
                  type="primary"
                  size="small"
                  data-test="frame-json"
                  :disabled="currentFrame === null"
                  @click="jsonVisible = true"
                >
                  帧 JSON
                </el-button>
              </div>
            </template>
```

抽屉（放在 `</section>` 前）：

```vue
    <el-drawer v-model="jsonVisible" title="当前帧 JSON" size="520px">
      <pre class="task-detail__json">{{ frameJson }}</pre>
    </el-drawer>
```

脚本计算属性：

```ts
const frameJson = computed(() =>
  currentFrame.value === null ? '' : JSON.stringify(currentFrame.value, null, 2),
)
```

深链函数：

```ts
/**
 * 事件深链只执行一次：数据与播放器就绪后 seek，并选中该帧首个检测。
 * 用户手动拖动后不再拉回；目标帧不在加载窗口时仍按时间定位。
 */
function applyDeepLink(): void {
  if (hasJumped.value || !playerVisible.value || store.frames.length === 0) {
    return
  }
  const target = resolveEventJump(route.query, store.frames)
  if (!target) {
    return
  }
  hasJumped.value = true
  playerRef.value?.seek(target.timestampMs / 1000)
  selectedDetectionId.value = target.detectionId
}

watch([() => store.frames.length, playerVisible], applyDeepLink, {
  immediate: true,
  flush: 'post',
})
```

`load()` 中重置：

```ts
  hasJumped.value = false
```

- [ ] **Step 4: 运行测试**

```bash
cd web
npx vitest run tests/test_vision_pages.spec.ts
```
Expected: 全绿。

- [ ] **Step 5: 提交**

```bash
git add web/src/views/vision/TaskDetail.vue web/tests/test_vision_pages.spec.ts
git commit -m "feat(web): 任务详情接入视觉 Trace、帧 JSON 与深链"
```

---

### Task 6: 任务详情事件缩略图与删除

**Files:**
- Modify: `web/src/views/vision/TaskDetail.vue:1-70,395-440`
- Test: `web/tests/test_vision_pages.spec.ts`、`web/tests/test_event_snapshots.spec.ts`

**Interfaces:**
- Consumes: Task 2 的 `EventThumb` / `useEventSnapshots`；Task 1 的 `deleteTask`
- Produces: 事件缩略图、点击跳帧、详情页删除

- [ ] **Step 1: 写失败测试**

先把 `EVENT_ROW` 夹具补齐快照与时间：

```ts
const EVENT_ROW = {
  // ...existing
  snapshot_path: 'jobs/task-1/evidence/frame-00000000.jpg',
  has_snapshot: true,
  payload: { task_uid: 'task-1', class_name: 'person', timestamp_ms: 280 },
}
```

任务详情块追加：

```ts
  it('事件行渲染缩略图并支持点击定位', async () => {
    const wrapper = await mountPage(TaskDetail, '/vision/records/task-1', {
      VisionPlayer: VisionPlayerStub,
    })
    await flushPromises()

    const thumb = wrapper.findComponent(EventThumb)
    expect(thumb.exists()).toBe(true)
    await wrapper.find('[data-test="event-row"]').trigger('click')
    expect(seekSpy).toHaveBeenCalledTimes(1)
  })

  it('admin 可在详情页删除并返回记录页', async () => {
    authState.role = 'admin'
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    vi.mocked(visionApi.deleteTask).mockResolvedValue({
      task_uid: 'task-1',
      deleted_files: 2,
      already_purged: false,
      purged_at: null,
      audit_action: 'vision.cleanup',
    })
    const wrapper = await mountPage(TaskDetail, '/vision/records/task-1')
    const button = wrapper.find('[data-test="delete-task"]')
    expect(button.exists()).toBe(true)
    await button.trigger('click')
    await flushPromises()
    expect(visionApi.deleteTask).toHaveBeenCalledWith('task-1')
  })
```

导入 `EventThumb` 与 `ElMessageBox`。

- [ ] **Step 2: 运行确认红**

```bash
cd web
npx vitest run tests/test_vision_pages.spec.ts -t "缩略图|详情页删除"
```
Expected: 组件不存在 / 按钮不存在。

- [ ] **Step 3: 修改 TaskDetail**

导入：

```ts
import { useRouter } from 'vue-router'

import EventThumb from '@/components/vision/EventThumb.vue'
import { useEventSnapshots } from '@/composables/useEventSnapshots'
```

实例与状态：

```ts
const router = useRouter()
const snapshots = useEventSnapshots()
const isAdmin = computed(() => auth.role === 'admin')
const deleting = ref(false)
```

事件列表模板替换为：

```vue
          <ul v-else class="task-detail__event-list">
            <li
              v-for="event in store.events"
              :key="event.id"
              class="task-detail__event"
              data-test="event-row"
              @click="jumpToEvent(event)"
            >
              <EventThumb
                :event-id="event.id"
                :has-snapshot="event.has_snapshot"
                :snapshots="snapshots"
              />
              <div class="task-detail__event-main">
                <el-tag size="small" effect="light">{{ event.event_type }}</el-tag>
                <span class="task-detail__event-time">
                  {{ formatDateTime(event.occurred_at) }}
                </span>
                <span v-if="event.confidence !== null" class="task-detail__event-meta">
                  置信度 {{ formatConfidence(event.confidence) }}
                </span>
                <span v-if="event.severity" class="task-detail__event-meta">
                  级别 {{ event.severity }}
                </span>
              </div>
            </li>
          </ul>
```

事件行改为横向布局，缩略图在左：

```css
.task-detail__event {
  display: flex;
  align-items: center;
  gap: 10px;
}

.task-detail__event-main {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
```

跳帧函数：

```ts
function eventTimestamp(event: { payload: Record<string, unknown> | null }): number | null {
  const payload = event.payload ?? {}
  const raw = payload.timestamp_ms
  const value = typeof raw === 'number' ? raw : Number(raw)
  return Number.isFinite(value) && value >= 0 ? value : null
}

function jumpToEvent(event: {
  payload: Record<string, unknown> | null
}): void {
  const timestamp = eventTimestamp(event)
  if (timestamp === null) {
    return
  }
  playerRef.value?.seek(timestamp / 1000)
}
```

删除按钮加入 `task-detail__actions`（研判之后）：

```vue
        <el-button
          v-if="isAdmin"
          type="danger"
          plain
          :loading="deleting"
          data-test="delete-task"
          @click="handleDelete"
        >
          删除
        </el-button>
```

删除函数：

```ts
async function handleDelete(): Promise<void> {
  if (!isAdmin.value || deleting.value) {
    return
  }
  try {
    await ElMessageBox.confirm(
      '将删除视频、结果文件与截图，保留任务摘要与事件记录。',
      '删除任务',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  deleting.value = true
  try {
    await visionApi.deleteTask(uid.value)
    ElMessage.success('任务文件已删除')
    await router.push({ name: 'vision-records' })
  } catch (cause) {
    actionError.value = errorToMessage(cause)
  } finally {
    deleting.value = false
  }
}
```

导入 `ElMessage, ElMessageBox`。

- [ ] **Step 4: 运行测试**

```bash
cd web
npx vitest run tests/test_vision_pages.spec.ts tests/test_event_snapshots.spec.ts
```
Expected: 全绿。

- [ ] **Step 5: 提交**

```bash
git add web/src/views/vision/TaskDetail.vue web/tests/test_vision_pages.spec.ts
git commit -m "feat(web): 任务详情事件缩略图与删除入口"
```

---

### Task 7: 事件中心快照与视觉任务跳转

**Files:**
- Modify: `web/src/views/Events.vue:1-10,95-110,262-290`
- Test: `web/tests/test_events_vision.spec.ts`

**Interfaces:**
- Consumes: Task 1 的 `eventTaskQuery`；Task 2 的 `useEventSnapshots`
- Produces: 抽屉快照大图与「查看视觉任务」

- [ ] **Step 1: 写失败测试**

`web/tests/test_events_vision.spec.ts`：

```ts
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createMemoryHistory, createRouter } from 'vue-router'

vi.mock('@/api/platform', () => ({
  platformApiExtra: { events: vi.fn() },
}))

vi.mock('@/api/events', () => ({
  getEventSnapshot: vi.fn(),
}))

import { getEventSnapshot } from '@/api/events'
import { platformApiExtra } from '@/api/platform'
import Events from '@/views/Events.vue'

enableAutoUnmount(afterEach)

const EVENT = {
  id: 9,
  node_id: null,
  device_id: null,
  event_type: 'vision.detection',
  severity: 'medium',
  occurred_at: '2026-12-01T00:00:00+00:00',
  received_at: null,
  confidence: 0.9,
  track_id: null,
  snapshot_path: 'jobs/u1/evidence/frame-00000138.jpg',
  has_snapshot: true,
  bbox: null,
  model_version: null,
  payload: { source: 'video_upload', task_uid: 'u1', frame_id: 138, timestamp_ms: 5520 },
  dedup_key: 'k1',
  status: 'new',
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(platformApiExtra.events).mockResolvedValue({ items: [EVENT], total: 1 } as never)
  vi.mocked(getEventSnapshot).mockResolvedValue(new Blob(['x']))
  vi.stubGlobal('URL', {
    createObjectURL: vi.fn(() => 'blob:snap'),
    revokeObjectURL: vi.fn(),
  })
})

afterEach(() => vi.unstubAllGlobals())

async function mountEvents() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/events', name: 'events', component: Events },
      { path: '/vision/records/:taskUid', name: 'vision-task-detail', component: { template: '<div/>' } },
      { path: '/:pathMatch(.*)*', component: { template: '<div/>' } },
    ],
  })
  await router.push('/events')
  await router.isReady()
  const wrapper = mount(Events, { attachTo: document.body, global: { plugins: [ElementPlus, router] } })
  await flushPromises()
  return { wrapper, router }
}

describe('事件中心视觉接入', () => {
  it('抽屉显示快照并提供视觉任务跳转', async () => {
    const { wrapper, router } = await mountEvents()
    await wrapper.find('[data-test="events-table"] tbody tr').trigger('click')
    await flushPromises()

    expect(wrapper.find('img[alt="事件快照"]').exists()).toBe(true)
    const jump = wrapper.find('[data-test="view-vision-task"]')
    expect(jump.exists()).toBe(true)
    await jump.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe(
      '/vision/records/u1?frame=138&t=5520',
    )
  })

  it('非上传事件不显示跳转', async () => {
    vi.mocked(platformApiExtra.events).mockResolvedValue({
      items: [{ ...EVENT, payload: { source: 'mqtt' } }],
      total: 1,
    } as never)
    const { wrapper } = await mountEvents()
    await wrapper.find('[data-test="events-table"] tbody tr').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="view-vision-task"]').exists()).toBe(false)
  })
})
```

- [ ] **Step 2: 运行确认红**

```bash
cd web
npx vitest run tests/test_events_vision.spec.ts
```
Expected: 无图片、无跳转按钮。

- [ ] **Step 3: 修改 Events**

导入：把现有 `import { computed, onMounted, ref } from 'vue'` 改为包含 `watch`，并新增 router 与工具导入。

```ts
import { computed, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'

import { useEventSnapshots } from '@/composables/useEventSnapshots'
import { eventTaskQuery } from '@/utils/vision'
```

状态：

```ts
const router = useRouter()
const snapshots = useEventSnapshots()
const jumpTarget = computed(() =>
  selected.value ? eventTaskQuery(selected.value) : null,
)

watch([() => selected.value?.id, () => drawerVisible.value], ([, visible]) => {
  if (visible && selected.value?.has_snapshot) {
    snapshots.ensure(selected.value.id, true)
  }
})

function jumpToTask(): void {
  const target = jumpTarget.value
  if (!target) {
    return
  }
  void router.push({
    name: 'vision-task-detail',
    params: { taskUid: target.task_uid },
    query: {
      ...(target.frame !== null ? { frame: String(target.frame) } : {}),
      ...(target.t !== null ? { t: String(target.t) } : {}),
    },
  })
}
```

模板抽屉：替换「快照路径」一项并追加图片与按钮：

```vue
          <dt>快照</dt>
          <dd>
            <template v-if="selected.has_snapshot">
              <img
                v-if="snapshots.state(selected.id) === 'ready'"
                class="events-page__snapshot"
                :src="snapshots.url(selected.id) ?? ''"
                alt="事件快照"
              />
              <span v-else class="events-page__muted">
                {{ snapshots.state(selected.id) === 'missing'
                  ? '快照已清理'
                  : snapshots.state(selected.id) === 'forbidden'
                    ? '无权限查看快照'
                    : '快照加载中…' }}
              </span>
            </template>
            <span v-else class="events-page__muted">无快照</span>
            <code v-if="selected.snapshot_path" class="events-page__code">
              {{ selected.snapshot_path }}
            </code>
          </dd>
```

在 payload 之前插入跳转按钮：

```vue
        <el-button
          v-if="jumpTarget"
          class="events-page__jump"
          type="primary"
          plain
          size="small"
          data-test="view-vision-task"
          @click="jumpToTask"
        >
          查看视觉任务
        </el-button>
```

样式：

```css
.events-page__snapshot {
  display: block;
  max-width: 100%;
  max-height: 240px;
  margin: 6px 0;
  border-radius: 4px;
}

.events-page__jump {
  margin: 12px 0;
}
```

- [ ] **Step 4: 运行测试**

```bash
cd web
npx vitest run tests/test_events_vision.spec.ts
```
Expected: 2 passed。

- [ ] **Step 5: 提交**

```bash
git add web/src/views/Events.vue web/tests/test_events_vision.spec.ts
git commit -m "feat(web): 事件中心接入快照与视觉任务跳转"
```

---

### Task 8: 文档边界与全量验证

**Files:**
- Modify: `README.md`、`README.en.md`
- Modify: `docs/specs/2026-11-26-edgepilot-vision-delivery.md` §10.2
- Test: 全量前端

- [ ] **Step 1: 更新文档**

`README.md` / `README.en.md` 的 Vision 边界：
- 删除「上传 UI 仍发送 0.25」的表述，改为「上传页默认 0.6，可下调查看低分框」。
- 把「前端未接快照缩略图/视觉 Trace/删除/帧 JSON」改为已接，并注明：事件列表页仅显示有无快照，图片在抽屉与任务详情中展示。
- 更新 Tests 段的前端用例数（以实际运行为准）。

`docs/specs/2026-11-26-edgepilot-vision-delivery.md` §10.2：
- 删除前端四项「不实现」条目，改为「2026-12-01 已接入：缩略图、深链、删除、帧 JSON、视觉 Trace 入口」。

- [ ] **Step 2: 全量测试与构建**

```bash
cd web
npm test -- --run
npm run build
```
Expected: 全部通过；构建成功。

- [ ] **Step 3: 提交**

```bash
git add README.md README.en.md docs/specs/2026-11-26-edgepilot-vision-delivery.md
git commit -m "docs(vision): 同步前端接入后的能力与边界"
```


## 边界测试补充（不重复各任务已列用例）

以下用例按接缝追加到对应测试文件；它们补齐各任务 Step 1 未覆盖的边界，不替代已有用例。执行时把这些用例并入对应 Task 的 Step 1，再进入红→绿循环。

### T1. `web/tests/test_vision_utils.spec.ts`

```ts
describe('resolveEventJump 边界', () => {
  const frames = [
    { frame_id: 0, timestamp_ms: 0, detections: [{ detection_id: '0-0' }] },
    { frame_id: 7, timestamp_ms: 280, detections: [] },
  ]

  it('t=0 命中首帧；负 t 与非法 t 视为无目标', () => {
    expect(resolveEventJump({ t: 0 }, frames)).toEqual({
      timestampMs: 0,
      detectionId: '0-0',
    })
    expect(resolveEventJump({ t: -1 }, frames)).toBeNull()
    expect(resolveEventJump({ t: 'abc' }, frames)).toBeNull()
  })

  it('frame 命中但无检测时 detectionId 为 null', () => {
    expect(resolveEventJump({ frame: 7 }, frames)).toEqual({
      timestampMs: 280,
      detectionId: null,
    })
  })

  it('t 有效但没有帧时仍返回定位点；未知 frame 返回 null', () => {
    expect(resolveEventJump({ t: 100 }, [])).toEqual({
      timestampMs: 100,
      detectionId: null,
    })
    expect(resolveEventJump({ frame: 99 }, frames)).toBeNull()
  })
})

describe('readVideoDuration', () => {
  const createObjectURL = vi.fn(() => 'blob:video')
  const revokeObjectURL = vi.fn()

  beforeEach(() => {
    Object.defineProperty(URL, 'createObjectURL', {
      value: createObjectURL,
      configurable: true,
    })
    Object.defineProperty(URL, 'revokeObjectURL', {
      value: revokeObjectURL,
      configurable: true,
    })
    createObjectURL.mockClear()
    revokeObjectURL.mockClear()
  })

  function installVideo(duration: number, fail = false) {
    const video = {
      preload: '',
      duration,
      onloadedmetadata: null as null | (() => void),
      onerror: null as null | (() => void),
      removeAttribute: vi.fn(),
      load: vi.fn(),
    }
    Object.defineProperty(video, 'src', {
      configurable: true,
      set() {
        queueMicrotask(() => {
          if (fail) {
            video.onerror?.()
          } else {
            video.onloadedmetadata?.()
          }
        })
      },
    })
    const spy = vi
      .spyOn(document, 'createElement')
      .mockReturnValue(video as unknown as HTMLElement)
    return { video, spy }
  }

  it('读到时长并回收 objectURL', async () => {
    const { spy } = installVideo(12.5)
    await expect(readVideoDuration(new File(['x'], 'a.mp4'))).resolves.toBeCloseTo(12.5)
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:video')
    spy.mockRestore()
  })

  it('元数据错误返回 null', async () => {
    const { spy } = installVideo(0, true)
    await expect(readVideoDuration(new File(['x'], 'a.mp4'))).resolves.toBeNull()
    spy.mockRestore()
  })

  it('超时返回 null 并回收', async () => {
    vi.useFakeTimers()
    const video = {
      preload: '',
      duration: Number.NaN,
      onloadedmetadata: null,
      onerror: null,
      removeAttribute: vi.fn(),
      load: vi.fn(),
    }
    const spy = vi
      .spyOn(document, 'createElement')
      .mockReturnValue(video as unknown as HTMLElement)
    const promise = readVideoDuration(new File(['x'], 'a.mp4'), 3000)
    await vi.advanceTimersByTimeAsync(3000)
    await expect(promise).resolves.toBeNull()
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:video')
    spy.mockRestore()
    vi.useRealTimers()
  })
})
```

### T2. `web/tests/test_event_snapshots.spec.ts`

```ts
  it('403 记为 forbidden；enabled=false 不发请求', async () => {
    vi.mocked(getEventSnapshot).mockRejectedValueOnce(
      new ApiError(403, 403, 'forbidden'),
    )
    const scope = effectScope()
    const snapshots = scope.run(() => useEventSnapshots())!

    snapshots.ensure(20, false)
    expect(getEventSnapshot).not.toHaveBeenCalled()

    snapshots.ensure(21, true)
    await vi.waitFor(() => expect(snapshots.state(21)).toBe('forbidden'))
    scope.stop()
  })

  it('reset 清空缓存并允许重新加载', async () => {
    vi.mocked(getEventSnapshot).mockResolvedValue(new Blob(['x']))
    const scope = effectScope()
    const snapshots = scope.run(() => useEventSnapshots())!

    snapshots.ensure(30, true)
    await vi.waitFor(() => expect(snapshots.state(30)).toBe('ready'))
    snapshots.reset()
    expect(snapshots.state(30)).toBe('idle')
    expect(snapshots.url(30)).toBeNull()

    snapshots.ensure(30, true)
    await vi.waitFor(() => expect(snapshots.state(30)).toBe('ready'))
    expect(getEventSnapshot).toHaveBeenCalledTimes(2)
    scope.stop()
  })

  it('乱序完成时 URL 仍按 id 归位', async () => {
    const first = deferred<Blob>()
    const second = deferred<Blob>()
    vi.mocked(getEventSnapshot)
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise)
    const scope = effectScope()
    const snapshots = scope.run(() => useEventSnapshots())!

    snapshots.ensure(40, true)
    snapshots.ensure(41, true)
    second.resolve(new Blob(['b']))
    await vi.waitFor(() => expect(snapshots.state(41)).toBe('ready'))
    first.resolve(new Blob(['a']))
    await vi.waitFor(() => expect(snapshots.state(40)).toBe('ready'))

    expect(snapshots.url(40)).not.toBe(snapshots.url(41))
    scope.stop()
  })
```

### T3. `web/tests/test_event_thumb.spec.ts`（新）

```ts
import { describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'

import EventThumb from '@/components/vision/EventThumb.vue'
import type { EventSnapshots } from '@/composables/useEventSnapshots'

function makeSnapshots(overrides: Partial<EventSnapshots> = {}): EventSnapshots {
  return {
    url: vi.fn(() => null),
    state: vi.fn(() => 'idle'),
    ensure: vi.fn(),
    reset: vi.fn(),
    ...overrides,
  }
}

describe('EventThumb', () => {
  it('无快照不发请求，显示明确文案', () => {
    const snapshots = makeSnapshots()
    const wrapper = mount(EventThumb, {
      props: { eventId: 1, hasSnapshot: false, snapshots },
    })
    expect(snapshots.ensure).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('无快照')
  })

  it('ready 时渲染 blob 图片', () => {
    const snapshots = makeSnapshots({
      state: vi.fn((_: number) => 'ready' as const),
      url: vi.fn(() => 'blob:thumb'),
    })
    const wrapper = mount(EventThumb, {
      props: { eventId: 2, hasSnapshot: true, snapshots },
    })
    const img = wrapper.find('img')
    expect(img.attributes('src')).toBe('blob:thumb')
    expect(img.attributes('alt')).toBe('事件快照')
  })

  it.each([
    ['missing', '已清理'],
    ['forbidden', '无权限'],
    ['error', '加载失败'],
  ])('%s 显示降级文案', (state, text) => {
    const snapshots = makeSnapshots({ state: vi.fn(() => state as never) })
    const wrapper = mount(EventThumb, {
      props: { eventId: 3, hasSnapshot: true, snapshots },
    })
    expect(wrapper.text()).toContain(text)
  })

  it('无 IntersectionObserver 时立即请求', () => {
    const snapshots = makeSnapshots()
    const original = globalThis.IntersectionObserver
    // jsdom 默认没有 IntersectionObserver；显式删掉避免环境差异。
    // @ts-expect-error 测试环境允许删除
    delete globalThis.IntersectionObserver
    mount(EventThumb, {
      props: { eventId: 4, hasSnapshot: true, snapshots },
    })
    expect(snapshots.ensure).toHaveBeenCalledWith(4, true)
    globalThis.IntersectionObserver = original
  })
})
```

### T4. `web/tests/test_vision_pages.spec.ts` — Detect

```ts
  it('元数据读取失败仍允许提交', async () => {
    vi.mocked(readVideoDuration).mockResolvedValueOnce(null)
    const wrapper = await mountPage(Detect, '/vision/detect')
    const file = new File([new Uint8Array(32)], 'gate.mp4', { type: 'video/mp4' })
    const input = wrapper.find('input[type="file"]')
    Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
    await input.trigger('change')
    await wrapper.find('[data-test="upload"]').trigger('click')
    await flushPromises()
    expect(visionApi.createTask).toHaveBeenCalledTimes(1)
  })

  it('恰好 900 秒放行', async () => {
    vi.mocked(readVideoDuration).mockResolvedValueOnce(900)
    const wrapper = await mountPage(Detect, '/vision/detect')
    const file = new File([new Uint8Array(32)], 'edge.mp4', { type: 'video/mp4' })
    const input = wrapper.find('input[type="file"]')
    Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
    await input.trigger('change')
    await wrapper.find('[data-test="upload"]').trigger('click')
    await flushPromises()
    expect(visionApi.createTask).toHaveBeenCalledTimes(1)
  })

  it('换文件后清空上一份的时长错误', async () => {
    vi.mocked(readVideoDuration).mockResolvedValueOnce(901).mockResolvedValueOnce(20)
    const wrapper = await mountPage(Detect, '/vision/detect')
    const input = wrapper.find('input[type="file"]')
    const longFile = new File([new Uint8Array(32)], 'long.mp4', { type: 'video/mp4' })
    Object.defineProperty(input.element, 'files', { value: [longFile], configurable: true })
    await input.trigger('change')
    await wrapper.find('[data-test="upload"]').trigger('click')
    await flushPromises()
    expect(document.body.textContent ?? '').toContain('900')

    const shortFile = new File([new Uint8Array(32)], 'short.mp4', { type: 'video/mp4' })
    Object.defineProperty(input.element, 'files', { value: [shortFile], configurable: true })
    await input.trigger('change')
    await flushPromises()
    expect(document.body.textContent ?? '').not.toContain('超过 900 秒')
  })
```

### T5. `web/tests/test_vision_pages.spec.ts` — Records

```ts
  it('失败原因为空时回退 error_code，耗时缺失显示 —', async () => {
    vi.mocked(visionApi.tasks).mockResolvedValue({
      items: [
        {
          ...(makeTasksResponse().items[0] as object),
          status: 'failed',
          error_code: 'inference_failed',
          error_message: null,
          created_at: '2026-12-01T00:00:00+00:00',
          finished_at: null,
        },
      ],
      total: 1,
    } as never)
    const wrapper = await mountPage(Records, '/vision/records')
    expect(wrapper.text()).toContain('inference_failed')
    expect(wrapper.text()).toContain('—')
  })

  it('删除 409 显示运行中提示', async () => {
    authState.role = 'admin'
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    const errorSpy = vi.spyOn(ElMessage, 'error').mockImplementation(() => undefined as never)
    vi.mocked(visionApi.deleteTask).mockRejectedValueOnce(
      new ApiError(409, 409, '任务运行中，请先取消'),
    )
    const wrapper = await mountPage(Records, '/vision/records')
    await wrapper.find('[data-test="delete-task"]').trigger('click')
    await flushPromises()
    expect(errorSpy).toHaveBeenCalledWith('任务运行中，请先取消')
  })

  it('删除请求未完成时重复点击只发一次', async () => {
    authState.role = 'admin'
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    let resolveDelete!: (value: unknown) => void
    vi.mocked(visionApi.deleteTask).mockReturnValueOnce(
      new Promise((resolve) => {
        resolveDelete = resolve
      }) as never,
    )
    const wrapper = await mountPage(Records, '/vision/records')
    const button = wrapper.find('[data-test="delete-task"]')
    await button.trigger('click')
    await flushPromises()
    await button.trigger('click')
    await flushPromises()
    expect(visionApi.deleteTask).toHaveBeenCalledTimes(1)
    resolveDelete({
      task_uid: 'task-1',
      deleted_files: 1,
      already_purged: false,
      purged_at: null,
      audit_action: 'vision.cleanup',
    })
    await flushPromises()
  })
```

测试文件需导入 `ElMessage`：

```ts
import { ElMessage, ElMessageBox } from 'element-plus'
```

### T6. `web/tests/test_vision_pages.spec.ts` — TaskDetail

```ts
  it('?frame= 回退时按帧时间 seek', async () => {
    seekSpy.mockClear()
    await mountPage(TaskDetail, '/vision/records/task-1?frame=0', {
      VisionPlayer: VisionPlayerStub,
    })
    expect(seekSpy).toHaveBeenCalledWith(0)
  })

  it('非法 t 不 seek', async () => {
    seekSpy.mockClear()
    await mountPage(TaskDetail, '/vision/records/task-1?t=abc', {
      VisionPlayer: VisionPlayerStub,
    })
    expect(seekSpy).not.toHaveBeenCalled()
  })

  it('视频缺失时不挂播放器也不 seek，帧 JSON 禁用', async () => {
    seekSpy.mockClear()
    vi.mocked(visionApi.task).mockResolvedValue({
      ...TASK_DETAIL,
      has_video: false,
      video_missing: true,
      video_url: null,
    } as never)
    const wrapper = await mountPage(TaskDetail, '/vision/records/task-1?t=280', {
      VisionPlayer: VisionPlayerStub,
    })
    expect(seekSpy).not.toHaveBeenCalled()
    const jsonButton = wrapper.find('[data-test="frame-json"]')
    expect(jsonButton.attributes('disabled')).toBeDefined()
  })

  it('删除 409 在页面显示错误', async () => {
    authState.role = 'admin'
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    vi.mocked(visionApi.deleteTask).mockRejectedValueOnce(
      new ApiError(409, 409, '任务运行中，请先取消'),
    )
    const wrapper = await mountPage(TaskDetail, '/vision/records/task-1')
    await wrapper.find('[data-test="delete-task"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('任务运行中，请先取消')
  })
```

### T7. `web/tests/test_events_vision.spec.ts`

```ts
  it('快照 404 显示已清理', async () => {
    vi.mocked(getEventSnapshot).mockRejectedValueOnce(
      new ApiError(404, 404, '快照不存在'),
    )
    const { wrapper } = await mountEvents()
    await wrapper.find('[data-test="events-table"] tbody tr').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('快照已清理')
  })

  it('缺 frame/t 时只带 task_uid', async () => {
    vi.mocked(platformApiExtra.events).mockResolvedValue({
      items: [
        {
          ...EVENT,
          payload: { source: 'video_upload', task_uid: 'u1' },
        },
      ],
      total: 1,
    } as never)
    const { wrapper, router } = await mountEvents()
    await wrapper.find('[data-test="events-table"] tbody tr').trigger('click')
    await flushPromises()
    await wrapper.find('[data-test="view-vision-task"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe('/vision/records/u1')
  })

  it('抽屉未打开时不请求快照', async () => {
    await mountEvents()
    expect(getEventSnapshot).not.toHaveBeenCalled()
  })
```

测试文件需导入 `ApiError`：

```ts
import { ApiError } from '@/api/http'
```

---

## 最终验收清单

- [ ] 事件抽屉显示真实截图；无快照/已清理有明确文案。
- [ ] 「查看视觉任务」跳到 `/vision/records/{uid}?frame=&t=`。
- [ ] 任务详情显示视觉 Trace、事件缩略图与帧 JSON。
- [ ] 深链只 seek 一次，并选中该帧首个检测。
- [ ] Records 失败原因/处理耗时正确；admin 可删，viewer/operator 不可见。
- [ ] 详情页 admin 删除后回到记录页。
- [ ] 上传页默认 0.6，>900 秒被拦截，元数据失败可提交。
- [ ] `npm test` 与 `npm run build` 全绿；无新增依赖、无路由变更。
