<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'

import { ApiError } from '@/api/http'
import { visionApi, type VisionFrame } from '@/api/vision'
import AsyncState from '@/components/common/AsyncState.vue'
import DetectionPanel from '@/components/vision/DetectionPanel.vue'
import EventThumb from '@/components/vision/EventThumb.vue'
import VisionPlayer from '@/components/vision/VisionPlayer.vue'
import { useEventSnapshots } from '@/composables/useEventSnapshots'
import { useAuthStore } from '@/stores/auth'
import { useVisionStore } from '@/stores/vision'
import { formatDateTime } from '@/utils/datetime'
import { formatDurationMs } from '@/utils/status'
import { resolveEventJump } from '@/utils/vision'

const TERMINAL_STATUSES = ['completed', 'failed', 'cancelled']

const STATUS_LABELS: Record<string, string> = {
  pending: '排队中',
  running: '识别中',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消',
}

type StatusTagType = 'success' | 'info' | 'warning' | 'danger' | undefined

const STATUS_TAG_TYPES: Record<string, StatusTagType> = {
  pending: 'info',
  running: 'warning',
  completed: 'success',
  failed: 'danger',
  cancelled: 'info',
}

function errorToMessage(value: unknown): string {
  if (value instanceof ApiError) {
    return value.message
  }
  if (value instanceof Error && value.message) {
    return value.message
  }
  return '操作失败，请稍后重试'
}

/** 删除错误按状态码给出确定文案，与记录页保持一致。 */
function deleteErrorMessage(cause: unknown): string {
  if (cause instanceof ApiError) {
    if (cause.status === 409) {
      return '任务运行中，请先取消'
    }
    if (cause.status === 404) {
      return '任务不存在或已删除'
    }
    if (cause.status === 403) {
      return '无权限'
    }
  }
  return errorToMessage(cause)
}

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const store = useVisionStore()
const snapshots = useEventSnapshots()

const uid = computed(() => String(route.params.taskUid ?? ''))
const task = computed(() => store.task)
const result = computed(() => store.task?.result ?? null)
const classCounts = computed(() => result.value?.class_counts ?? {})
const acting = ref(false)
const actionError = ref<string | null>(null)
const deleting = ref(false)
const playerRef = ref<InstanceType<typeof VisionPlayer> | null>(null)
/** 播放器当前命中帧；由 VisionPlayer 的 frame-change 驱动目标面板。 */
const currentFrame = ref<VisionFrame | null>(null)
const selectedDetectionId = ref<string | null>(null)
/** 帧 JSON 抽屉；只读展示当前帧，不做下载。 */
const jsonVisible = ref(false)
/** 深链只定位一次，用户后续拖动不再拉回。 */
const hasJumped = ref(false)
/** 深链目标不在已加载窗口时的非阻塞提示。 */
const jumpNotice = ref<string | null>(null)

/** 当前帧序列化结果；没有当前帧时为空串，按钮同步禁用。 */
const frameJson = computed(() =>
  currentFrame.value === null ? '' : JSON.stringify(currentFrame.value, null, 2),
)

const canWrite = computed(
  () => auth.role === 'admin' || auth.role === 'operator',
)

const isAdmin = computed(() => auth.role === 'admin')

const isTerminal = computed(
  () => TERMINAL_STATUSES.includes(task.value?.status ?? ''),
)

/** 失败/取消的任务允许重试；其他状态重试按钮没有意义。 */
const canRetry = computed(
  () => task.value?.status === 'failed' || task.value?.status === 'cancelled',
)

/** 已完成或有结果摘要的任务可发起研判（后端会复用/创建 Agent 运行）。 */
const canAnalyze = computed(
  () => task.value?.status === 'completed' || task.value?.status === 'failed',
)

/**
 * 结果不可用的明确提示：
 * 1. 优先展示后端 message（例如 404 artifact_missing 的“结果文件已清理”）；
 * 2. 任务被清理时即使没有请求结果也要提示；
 * 3. 视频缺失但结果仍在时只提示无法回放。
 */
const artifactNotice = computed(() => {
  if (store.resultsError) {
    return store.resultsError
  }
  if (task.value?.artifact_purged) {
    return '结果文件已清理，无法回放帧级结果'
  }
  if (task.value?.video_missing && !task.value?.has_video) {
    return '视频文件不存在或已被清理，无法回放'
  }
  return null
})

/** 只有视频可播放且帧结果加载成功才挂载播放器，避免出现空画布假框。 */
const playerVisible = computed(
  () =>
    Boolean(task.value?.has_video) &&
    Boolean(task.value?.video_url) &&
    store.results !== null &&
    !store.resultsError,
)

/**
 * 非阻塞截断提示：后端返回 total 大于实际帧数时，播放器只覆盖已加载部分。
 * 不隐藏播放器、不当作错误，只明确告知还有多少帧未参与覆盖层。
 */
const truncationNotice = computed(() => {
  const data = store.results
  if (!data) {
    return null
  }
  const total = data.query?.total
  if (typeof total !== 'number' || total <= data.frames.length) {
    return null
  }
  return `结果共 ${total} 个采样帧，当前加载 ${data.frames.length} 个；其余帧未参与检测框显示。`
})

/** 播放器换帧时同步当前帧；选中目标离开当前帧后自动清除选中态。 */
function handleFrameChange(frame: VisionFrame | null): void {
  currentFrame.value = frame
  const selected = selectedDetectionId.value
  if (
    selected &&
    !(frame?.detections ?? []).some(
      (detection) => detection.detection_id === selected,
    )
  ) {
    selectedDetectionId.value = null
  }
}

function handleDetectionSelect(detectionId: string): void {
  selectedDetectionId.value = detectionId
}

/** 点击目标回跳播放器到该帧（秒），由播放器自行处理边界。 */
function handleDetectionSeek(timestampMs: number): void {
  playerRef.value?.seek(timestampMs / 1000)
}

/** 目标时间戳是否早于首帧或晚于末帧；无帧时视为窗口内。 */
function isTimestampOutsideWindow(timestampMs: number): boolean {
  const frames = store.frames
  if (frames.length === 0) {
    return false
  }
  return (
    timestampMs < frames[0].timestamp_ms ||
    timestampMs > frames[frames.length - 1].timestamp_ms
  )
}

/**
 * 点击事件行定位到对应帧，并选中该帧首个检测；无时间/帧时不打扰播放器。
 * 目标时间戳超出已加载帧窗口时仍 seek，但不选中窗口边缘的错误检测。
 */
function jumpToEvent(event: { payload: Record<string, unknown> | null }): void {
  const payload = event.payload ?? {}
  const target = resolveEventJump(
    { t: payload.timestamp_ms, frame: payload.frame_id },
    store.frames,
  )
  if (!target) {
    return
  }
  playerRef.value?.seek(target.timestampMs / 1000)
  selectedDetectionId.value = isTimestampOutsideWindow(target.timestampMs)
    ? null
    : target.detectionId
}

/**
 * 深链目标是否超出已加载帧窗口。
 *
 * 只做窗口判断，不重复解析语义：`t` 落在首末帧之间视为窗口内；
 * `frame` 必须能在已加载帧中找到。无 frames 或非法查询参数时返回 false。
 */
function isTargetOutsideWindow(): boolean {
  const frames = store.frames
  if (frames.length === 0) {
    return false
  }
  const tRaw = route.query.t
  if (typeof tRaw === 'string' && tRaw.trim() !== '') {
    const ms = Number(tRaw)
    if (Number.isFinite(ms)) {
      return isTimestampOutsideWindow(ms)
    }
  }
  const frameRaw = route.query.frame
  if (typeof frameRaw === 'string' && frameRaw.trim() !== '') {
    const id = Number(frameRaw)
    if (Number.isFinite(id)) {
      return !frames.some((frame) => frame.frame_id === id)
    }
  }
  return false
}

/**
 * 事件深链只执行一次：数据与播放器就绪后 seek，并选中该帧首个检测。
 * 用户手动拖动后不再拉回；目标帧不在加载窗口时仍按时间定位，但不选中任何检测。
 */
function applyDeepLink(): void {
  if (hasJumped.value || !playerVisible.value || store.frames.length === 0) {
    return
  }
  const target = resolveEventJump(route.query, store.frames)
  if (!target) {
    return
  }
  const outside = isTargetOutsideWindow()
  hasJumped.value = true
  jumpNotice.value = outside ? '目标帧不在当前加载窗口' : null
  playerRef.value?.seek(target.timestampMs / 1000)
  selectedDetectionId.value = outside ? null : target.detectionId
}

watch([() => store.frames.length, playerVisible], applyDeepLink, {
  immediate: true,
  flush: 'post',
})

function statusLabel(value: string): string {
  return STATUS_LABELS[value] ?? value
}

function statusTagType(value: string): StatusTagType {
  return STATUS_TAG_TYPES[value] ?? 'info'
}

function formatConfidence(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return '—'
  }
  return `${(value * 100).toFixed(1)}%`
}

function formatMetric(value: number | null | undefined): string {
  return value === null || value === undefined ? '—' : String(value)
}

function load(): void {
  if (!uid.value) {
    return
  }
  actionError.value = null
  currentFrame.value = null
  selectedDetectionId.value = null
  hasJumped.value = false
  jumpNotice.value = null
  store.startPolling(uid.value)
  void store.loadEvents(uid.value)
}

async function runAction(action: () => Promise<unknown>): Promise<void> {
  if (acting.value) {
    return
  }
  acting.value = true
  actionError.value = null
  try {
    await action()
    // 写操作成功后重新拉取详情与事件，展示后端最新状态。
    store.startPolling(uid.value)
    void store.loadEvents(uid.value)
  } catch (cause) {
    actionError.value = errorToMessage(cause)
  } finally {
    acting.value = false
  }
}

function handleCancel(): void {
  void runAction(() => visionApi.cancel(uid.value))
}

function handleRetry(): void {
  void runAction(() => visionApi.retry(uid.value))
}

function handleAnalyze(): void {
  void runAction(() => visionApi.analyze(uid.value))
}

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
  actionError.value = null
  try {
    await visionApi.deleteTask(uid.value)
    ElMessage.success('任务文件已删除')
    await router.push({ name: 'vision-records' })
  } catch (cause) {
    actionError.value = deleteErrorMessage(cause)
  } finally {
    deleting.value = false
  }
}

onMounted(load)

watch(uid, (next, previous) => {
  if (next && next !== previous) {
    load()
  }
})

onBeforeUnmount(() => {
  store.stopPolling()
})
</script>

<template>
  <section class="task-detail">
    <header class="task-detail__header">
      <div>
        <router-link class="task-detail__back" to="/vision/records">
          ← 返回识别记录
        </router-link>
        <h2 class="task-detail__title">
          {{ task?.video_filename ?? '识别任务' }}
        </h2>
        <p class="task-detail__meta">
          任务 UID：<span class="task-detail__mono">{{ uid }}</span>
          <el-tag
            v-if="task"
            class="task-detail__status"
            :type="statusTagType(task.status)"
            size="small"
            effect="light"
          >
            {{ statusLabel(task.status) }}
          </el-tag>
          <span v-if="task" class="task-detail__progress">
            进度 {{ task.progress }}%
          </span>
        </p>
      </div>

      <div v-if="canWrite" class="task-detail__actions">
        <el-button
          v-if="!isTerminal"
          :loading="acting"
          data-test="cancel"
          @click="handleCancel"
        >
          取消
        </el-button>
        <el-button
          v-if="canRetry"
          type="primary"
          plain
          :loading="acting"
          data-test="retry"
          @click="handleRetry"
        >
          重试
        </el-button>
        <el-button
          v-if="canAnalyze"
          type="success"
          plain
          :loading="acting"
          data-test="analyze"
          @click="handleAnalyze"
        >
          研判
        </el-button>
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
      </div>
    </header>

    <el-alert
      v-if="actionError"
      class="task-detail__alert"
      type="error"
      :title="actionError"
      :closable="false"
      show-icon
    />

    <AsyncState :loading="store.loading" :error="store.error" @retry="load">
      <template v-if="task">
        <el-alert
          v-if="artifactNotice"
          class="task-detail__alert"
          data-test="artifact-notice"
          type="warning"
          :title="artifactNotice"
          :closable="false"
          show-icon
        />

        <el-alert
          v-if="truncationNotice"
          class="task-detail__alert"
          data-test="truncation-notice"
          type="info"
          :title="truncationNotice"
          :closable="false"
          show-icon
        />

        <el-alert
          v-if="jumpNotice"
          class="task-detail__alert"
          data-test="jump-notice"
          type="info"
          :title="jumpNotice"
          :closable="false"
          show-icon
        />

        <div class="task-detail__panels">
          <el-card class="task-detail__panel" shadow="never">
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

            <VisionPlayer
              v-if="playerVisible"
              ref="playerRef"
              :src="task.video_url ?? ''"
              :frames="store.frames"
              :video-width="task.video_width"
              :video-height="task.video_height"
              :selected-id="selectedDetectionId"
              @frame-change="handleFrameChange"
            />
            <DetectionPanel
              v-if="playerVisible"
              :frame="currentFrame"
              :selected-id="selectedDetectionId"
              @select="handleDetectionSelect"
              @seek="handleDetectionSeek"
            />
            <p v-else class="task-detail__placeholder">
              {{ artifactNotice ?? '暂无可播放的视频' }}
            </p>
          </el-card>

          <el-card class="task-detail__panel" shadow="never">
            <template #header>
              <h3 class="task-detail__panel-title">识别汇总</h3>
            </template>

            <el-descriptions class="task-detail__trace" :column="1" size="small">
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
            </el-descriptions>

            <template v-if="result">
              <el-descriptions :column="1" size="small">
                <el-descriptions-item label="处理帧数">
                  {{ formatMetric(result.frame_count) }}
                </el-descriptions-item>
                <el-descriptions-item label="检测目标数">
                  {{ result.detection_count }}
                </el-descriptions-item>
                <el-descriptions-item label="峰值置信度">
                  {{ formatConfidence(result.peak_confidence) }}
                </el-descriptions-item>
                <el-descriptions-item label="推理耗时">
                  {{ result.inference_ms === null ? '—' : formatDurationMs(result.inference_ms) }}
                </el-descriptions-item>
                <el-descriptions-item label="联动状态">
                  <span data-test="trigger-status">{{ result.trigger_status }}</span>
                </el-descriptions-item>
                <el-descriptions-item label="Agent 状态">
                  <span data-test="agent-status">{{ result.agent_status }}</span>
                </el-descriptions-item>
                <el-descriptions-item label="Agent 错误">
                  {{ result.agent_error ?? '—' }}
                </el-descriptions-item>
                <el-descriptions-item label="Trace ID">
                  <router-link
                    v-if="result.agent_trace_id"
                    class="task-detail__mono task-detail__trace-link"
                    :to="`/observability/traces/${result.agent_trace_id}`"
                  >
                    {{ result.agent_trace_id }}
                  </router-link>
                  <span v-else class="task-detail__mono">—</span>
                </el-descriptions-item>
              </el-descriptions>

              <div v-if="Object.keys(classCounts).length > 0" class="task-detail__classes">
                <el-tag
                  v-for="(count, name) in classCounts"
                  :key="name"
                  size="small"
                  effect="plain"
                >
                  {{ name }} {{ count }}
                </el-tag>
              </div>

              <router-link
                v-if="result.workflow_run_id"
                class="task-detail__run-link"
                :to="`/runs/${result.workflow_run_id}`"
              >
                工作流运行 #{{ result.workflow_run_id }}
              </router-link>
            </template>
            <p v-else class="task-detail__placeholder">暂无识别结果</p>
          </el-card>
        </div>

        <el-card class="task-detail__events" shadow="never">
          <template #header>
            <h3 class="task-detail__panel-title">视觉事件</h3>
          </template>

          <el-alert
            v-if="store.eventsError"
            type="warning"
            :title="store.eventsError"
            :closable="false"
            show-icon
          />
          <p v-else-if="store.events.length === 0" class="task-detail__placeholder">
            暂无事件
          </p>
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
        </el-card>

        <el-card class="task-detail__events" shadow="never">
          <template #header>
            <h3 class="task-detail__panel-title">任务信息</h3>
          </template>
          <el-descriptions :column="2" size="small">
            <el-descriptions-item label="模型版本">
              {{ task.model_version ?? '—' }}
            </el-descriptions-item>
            <el-descriptions-item label="运行设备">
              {{ task.device ?? '—' }}
            </el-descriptions-item>
            <el-descriptions-item label="视频时长">
              {{ task.video_duration_ms === null ? '—' : formatDurationMs(task.video_duration_ms) }}
            </el-descriptions-item>
            <el-descriptions-item label="错误码">
              {{ task.error_code ?? '—' }}
            </el-descriptions-item>
            <el-descriptions-item label="创建时间">
              {{ formatDateTime(task.created_at) }}
            </el-descriptions-item>
            <el-descriptions-item label="完成时间">
              {{ formatDateTime(task.finished_at) }}
            </el-descriptions-item>
            <el-descriptions-item v-if="task.error_message" label="错误信息" :span="2">
              <span class="task-detail__error-text">{{ task.error_message }}</span>
            </el-descriptions-item>
          </el-descriptions>
        </el-card>
      </template>
    </AsyncState>

    <el-drawer v-model="jsonVisible" title="当前帧 JSON" size="520px">
      <pre class="task-detail__json">{{ frameJson }}</pre>
    </el-drawer>
  </section>
</template>

<style scoped>
.task-detail {
  width: 100%;
}

.task-detail__header {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--ep-space-4);
  margin-bottom: var(--ep-space-3);
  padding-bottom: var(--ep-space-3);
  border-bottom: 1px solid var(--ep-rule);
}

.task-detail__back {
  color: var(--ep-focus);
  font-size: var(--ep-text-xs);
  text-decoration: none;
}

.task-detail__back:hover {
  text-decoration: underline;
  text-underline-offset: 2px;
}

.task-detail__title {
  margin: var(--ep-space-1) 0 0;
  color: var(--ep-ink);
  font-size: var(--ep-text-lg);
  font-weight: 600;
  letter-spacing: var(--ep-tracking-tight);
}

.task-detail__meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ep-space-2);
  margin: var(--ep-space-1) 0 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.task-detail__mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
}

.task-detail__status {
  margin-left: 2px;
}

.task-detail__progress {
  color: var(--ep-ink-4);
  font-variant-numeric: tabular-nums;
}

.task-detail__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.task-detail__alert {
  margin-bottom: 12px;
}

.task-detail__panels {
  display: grid;
  grid-template-columns: minmax(0, 1.6fr) minmax(0, 1fr);
  gap: 16px;
}

.task-detail__panel {
  border-radius: var(--ep-radius-panel);
}

.task-detail__panel-title {
  margin: 0;
  color: var(--ep-ink);
  font-size: var(--ep-text-md);
  font-weight: 600;
}

.task-detail__panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ep-space-2);
}

.task-detail__json {
  margin: 0;
  padding: 0;
  overflow-x: auto;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
}

.task-detail__placeholder {
  margin: 0;
  padding: 24px 0;
  color: #94a3b8;
  font-size: 13px;
  text-align: center;
}

.task-detail__classes {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 12px;
}

.task-detail__run-link {
  display: inline-block;
  margin-top: 12px;
  color: #2563eb;
  font-size: 13px;
  text-decoration: none;
}

.task-detail__trace {
  margin-bottom: 8px;
}

.task-detail__trace-link {
  color: #2563eb;
  text-decoration: none;
}

.task-detail__events {
  margin-top: 16px;
  border-radius: 12px;
}

.task-detail__event-list {
  margin: 0;
  padding: 0;
  list-style: none;
}

.task-detail__event {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 0;
  border-bottom: 1px solid #f1f5f9;
  font-size: 13px;
  cursor: pointer;
}

.task-detail__event-main {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.task-detail__event-time,
.task-detail__event-meta {
  color: #94a3b8;
  font-size: 12px;
}

.task-detail__error-text {
  color: #dc2626;
}

@media (max-width: 1100px) {
  .task-detail__panels {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
