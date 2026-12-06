<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessageBox } from 'element-plus'

import {
  getHarnessDiff,
  getHarnessRun,
  getHarnessTrace,
  listHarnessCheckpoints,
  replayHarnessRun,
  rollbackHarnessCheckpoint,
  type HarnessRun,
  type HarnessSpan,
  type HarnessTrace,
  type ReplayResult,
  type WorkspaceCheckpoint,
} from '@/api/harness'
import { ApiError } from '@/api/http'
import AsyncState from '@/components/common/AsyncState.vue'
import PageHeader from '@/components/common/PageHeader.vue'
import Panel from '@/components/common/Panel.vue'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime } from '@/utils/datetime'
import {
  formatDurationBetween,
  type StatusTagType,
} from '@/utils/status'

const route = useRoute()
const auth = useAuthStore()

const SPAN_TYPES: Array<{ value: string; label: string }> = [
  { value: 'LLM_CALL', label: 'LLM 调用' },
  { value: 'TOOL_EXEC', label: '工具执行' },
  { value: 'STATE_TRANSITION', label: '状态迁移' },
  { value: 'SYNC_EVENT', label: '同步事件' },
  { value: 'INTERRUPT', label: '中断' },
  { value: 'MERGE_VERIFY', label: '合并校验' },
]

const RUN_STATUS_LABELS: Record<string, string> = {
  INIT: '初始化',
  PLANNING: '规划中',
  EXECUTING_TOOL: '执行工具',
  OBSERVING: '观察中',
  INTERRUPTED: '已中断',
  WAITING_APPROVAL: '待审批',
  COMPLETED: '已完成',
  FAILED: '失败',
}

const RUN_STATUS_TAGS: Record<string, StatusTagType> = {
  INIT: 'info',
  PLANNING: 'warning',
  EXECUTING_TOOL: 'warning',
  OBSERVING: 'warning',
  INTERRUPTED: 'warning',
  WAITING_APPROVAL: 'warning',
  COMPLETED: 'success',
  FAILED: 'danger',
}

const SPAN_STATUS_LABELS: Record<string, string> = {
  ok: '成功',
  error: '失败',
  cancelled: '已取消',
}

const SPAN_STATUS_TAGS: Record<string, StatusTagType> = {
  ok: 'success',
  error: 'danger',
  cancelled: 'info',
}

interface FlatSpanRow {
  span: HarnessSpan
  depth: number
}

const runId = computed(() => {
  const raw = route.params.id
  const value = Array.isArray(raw) ? raw[0] : raw
  return typeof value === 'string' && value.trim() ? value.trim() : ''
})

const loading = ref(true)
const loadError = ref<string | null>(null)
const run = ref<HarnessRun | null>(null)
const trace = ref<HarnessTrace | null>(null)

const checkpoints = ref<WorkspaceCheckpoint[]>([])
const checkpointsError = ref<string | null>(null)

const spanTypeFilter = ref('')
const fromHash = ref('')
const toHash = ref('')
const diffText = ref('')
const diffTruncated = ref(false)
const diffError = ref<string | null>(null)
const diffLoading = ref(false)

const rollingBackStep = ref<string | null>(null)
const actionError = ref<string | null>(null)

const replayMode = ref('DETERMINISTIC_MOCK')
const replayLoading = ref(false)
const replayResult = ref<ReplayResult | null>(null)
const replayError = ref<string | null>(null)

const canWrite = computed(
  () => auth.role === 'admin' || auth.role === 'operator',
)

let loadToken = 0

/** 只展示后端返回的错误信息，避免把 axios 细节暴露给用户。 */
function errorToMessage(value: unknown): string {
  if (value instanceof ApiError) {
    return value.message
  }
  if (value instanceof Error && value.message) {
    return value.message
  }
  return '请求失败，请稍后重试'
}

function stringValue(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

function harnessStatusLabel(status: string): string {
  return RUN_STATUS_LABELS[status] ?? status
}

function harnessStatusTagType(status: string): StatusTagType {
  return RUN_STATUS_TAGS[status] ?? 'info'
}

function spanStatusLabel(status: string): string {
  return SPAN_STATUS_LABELS[status] ?? status
}

function spanStatusTagType(status: string): StatusTagType {
  return SPAN_STATUS_TAGS[status] ?? 'info'
}

/** 把任意深度的 span 树展开成带缩进层级的扁平列表。 */
const allRows = computed<FlatSpanRow[]>(() => {
  const result: FlatSpanRow[] = []
  const walk = (nodes: unknown, depth: number): void => {
    if (!Array.isArray(nodes)) {
      return
    }
    for (const node of nodes) {
      if (!node || typeof node !== 'object') {
        continue
      }
      const span = node as HarnessSpan
      result.push({ span, depth })
      if (Array.isArray(span.children) && span.children.length > 0) {
        walk(span.children, depth + 1)
      }
    }
  }
  walk(trace.value?.tree, 0)
  return result
})

/** 类型筛选项：已知类型在前，树里出现的未知类型追加在后。 */
const spanTypeOptions = computed(() => {
  const options = [...SPAN_TYPES]
  const known = new Set(options.map((item) => item.value))
  for (const row of allRows.value) {
    const type = row.span.type
    if (typeof type === 'string' && type && !known.has(type)) {
      known.add(type)
      options.push({ value: type, label: type })
    }
  }
  return options
})

const rows = computed<FlatSpanRow[]>(() => {
  if (!spanTypeFilter.value) {
    return allRows.value
  }
  return allRows.value.filter((row) => row.span.type === spanTypeFilter.value)
})

/** checkpoint 下拉使用 commit_hash 优先，缺失时退回 step_id。 */
const checkpointOptions = computed(() => {
  const seen = new Set<string>()
  const options: Array<{ value: string; label: string }> = []
  for (const checkpoint of checkpoints.value) {
    const value =
      stringValue(checkpoint.commit_hash) || stringValue(checkpoint.step_id)
    if (!value || seen.has(value)) {
      continue
    }
    seen.add(value)
    const step = stringValue(checkpoint.step_id)
    const short = value.length > 12 ? value.slice(0, 12) : value
    options.push({ value, label: step ? `${step} · ${short}` : short })
  }
  return options
})

const mismatchText = computed(() => {
  const mismatches = replayResult.value?.mismatches
  if (!Array.isArray(mismatches) || mismatches.length === 0) {
    return ''
  }
  return JSON.stringify(mismatches, null, 2)
})

function spanDuration(span: HarnessSpan): string {
  return formatDurationBetween(span.start_time, span.end_time)
}

function normalizeCheckpoints(value: unknown): WorkspaceCheckpoint[] {
  if (Array.isArray(value)) {
    return value.filter(
      (item): item is WorkspaceCheckpoint =>
        item !== null && typeof item === 'object',
    )
  }
  if (value && typeof value === 'object') {
    const nested = (value as { checkpoints?: unknown }).checkpoints
    if (Array.isArray(nested)) {
      return nested.filter(
        (item): item is WorkspaceCheckpoint =>
          item !== null && typeof item === 'object',
      )
    }
  }
  return []
}

/** 默认选中首尾 checkpoint；用户已选的值仍存在时保持不变。 */
function syncCheckpointSelection(): void {
  const values = checkpointOptions.value.map((item) => item.value)
  if (values.length === 0) {
    fromHash.value = ''
    toHash.value = ''
    return
  }
  if (!values.includes(fromHash.value)) {
    fromHash.value = values[0]
  }
  if (!values.includes(toHash.value)) {
    toHash.value = values[values.length - 1]
  }
}

async function loadCheckpoints(workspaceId: string, token: number): Promise<void> {
  if (token !== loadToken) {
    return
  }
  checkpointsError.value = null
  if (!workspaceId) {
    checkpoints.value = []
    syncCheckpointSelection()
    return
  }
  try {
    const response = await listHarnessCheckpoints(workspaceId)
    // 路由或运行已变化时，旧 workspace 的 checkpoint 绝不能覆盖当前页面。
    if (token !== loadToken) {
      return
    }
    checkpoints.value = normalizeCheckpoints(response)
    syncCheckpointSelection()
  } catch (cause) {
    if (token !== loadToken) {
      return
    }
    checkpoints.value = []
    checkpointsError.value = errorToMessage(cause)
    syncCheckpointSelection()
  }
}

/**
 * 加载运行与 Trace；checkpoint 由独立请求加载，不阻塞页面主体。
 * loadToken 保证路由切换后旧响应不覆盖新页面。
 */
async function load(): Promise<void> {
  const id = runId.value
  const token = ++loadToken
  if (!id) {
    loading.value = false
    return
  }
  loading.value = true
  loadError.value = null
  actionError.value = null

  try {
    const [runData, traceData] = await Promise.all([
      getHarnessRun(id),
      getHarnessTrace(id),
    ])
    if (token !== loadToken) {
      return
    }
    run.value = runData
    trace.value = traceData
    loading.value = false
    void loadCheckpoints(stringValue(runData?.workspace_id), token)
  } catch (cause) {
    if (token !== loadToken) {
      return
    }
    run.value = null
    trace.value = null
    checkpoints.value = []
    checkpointsError.value = null
    loadError.value = errorToMessage(cause)
    loading.value = false
  }
}

async function handleLoadDiff(): Promise<void> {
  const id = runId.value
  const token = loadToken
  if (!id || !fromHash.value || !toHash.value) {
    diffError.value = '请选择起始与目标 checkpoint'
    return
  }
  diffLoading.value = true
  diffError.value = null
  try {
    const result = await getHarnessDiff(id, fromHash.value, toHash.value)
    // 路由或运行已变化时丢弃旧 diff，避免把上一个运行的差异显示在新页面。
    if (id !== runId.value || token !== loadToken) {
      return
    }
    if (typeof result === 'string') {
      diffText.value = result
      diffTruncated.value = false
    } else {
      diffText.value = stringValue(result?.diff)
      diffTruncated.value = Boolean(result?.truncated)
    }
  } catch (cause) {
    if (id !== runId.value || token !== loadToken) {
      return
    }
    diffText.value = ''
    diffTruncated.value = false
    diffError.value = errorToMessage(cause)
  } finally {
    if (id === runId.value && token === loadToken) {
      diffLoading.value = false
    }
  }
}

/**
 * 回滚前必须二次确认；取消时绝不调用接口。成功后刷新运行、Trace 与 checkpoint。
 */
async function handleRollback(checkpoint: WorkspaceCheckpoint): Promise<void> {
  if (!canWrite.value) {
    return
  }
  const id = runId.value
  const workspaceId = stringValue(run.value?.workspace_id)
  const stepId = stringValue(checkpoint.step_id)
  if (!id || !workspaceId || !stepId || rollingBackStep.value !== null) {
    return
  }

  try {
    await ElMessageBox.confirm(
      `将工作区回滚到 checkpoint ${stepId}，未提交的改动会丢失。`,
      '回滚工作区',
      {
        confirmButtonText: '确认回滚',
        cancelButtonText: '取消',
        type: 'warning',
      },
    )
  } catch {
    return
  }

  // 确认框打开期间可能已切换运行；旧 checkpoint 不得回滚到新的 workspace。
  if (
    id !== runId.value ||
    stringValue(run.value?.workspace_id) !== workspaceId
  ) {
    return
  }

  rollingBackStep.value = stepId
  actionError.value = null
  try {
    await rollbackHarnessCheckpoint(workspaceId, stepId)
    await load()
    // 回滚后旧 diff 已不再对应当前 HEAD，清空避免误导。
    if (id === runId.value) {
      diffText.value = ''
      diffTruncated.value = false
      diffError.value = null
    }
  } catch (cause) {
    // 旧运行的回滚失败不能显示在已经切换过去的新运行上。
    if (
      id === runId.value &&
      stringValue(run.value?.workspace_id) === workspaceId
    ) {
      actionError.value = errorToMessage(cause)
    }
  } finally {
    if (runId.value === id) {
      rollingBackStep.value = null
    }
  }
}

async function handleReplay(): Promise<void> {
  if (!canWrite.value) {
    return
  }
  const id = runId.value
  const token = loadToken
  if (!id || replayLoading.value) {
    return
  }
  replayLoading.value = true
  replayError.value = null
  try {
    const result = await replayHarnessRun(id, replayMode.value, 'recorded')
    if (id !== runId.value || token !== loadToken) {
      return
    }
    replayResult.value = result
  } catch (cause) {
    if (id !== runId.value || token !== loadToken) {
      return
    }
    replayResult.value = null
    replayError.value = errorToMessage(cause)
  } finally {
    if (id === runId.value && token === loadToken) {
      replayLoading.value = false
    }
  }
}

watch(
  () => route.params.id,
  () => {
    run.value = null
    trace.value = null
    checkpoints.value = []
    checkpointsError.value = null
    spanTypeFilter.value = ''
    fromHash.value = ''
    toHash.value = ''
    diffText.value = ''
    diffTruncated.value = false
    diffError.value = null
    diffLoading.value = false
    rollingBackStep.value = null
    actionError.value = null
    replayResult.value = null
    replayError.value = null
    replayLoading.value = false
    void load()
  },
)

onMounted(() => {
  void load()
})

onBeforeUnmount(() => {
  loadToken += 1
})
</script>

<template>
  <section class="harness-page">
    <PageHeader
      title="Harness 运行"
      description="查看 OmniHarness 的 Span 树、工作区提交与 checkpoint，并执行回滚或回放。"
      :meta="run ? `运行 ${run.run_id}` : '按运行 ID 查看'"
    >
      <template #actions>
        <el-button :loading="loading" data-test="refresh-harness" @click="load()">
          刷新
        </el-button>
      </template>
    </PageHeader>

    <Panel>
      <AsyncState
        :loading="loading"
        :error="loadError"
        :empty="!runId"
        @retry="load()"
      >
        <template #empty>
          <el-empty description="缺少运行 ID" data-test="missing-run-id" />
        </template>
        <div v-if="run" class="harness" data-test="harness-inspector">
          <header class="harness__header">
            <div class="harness__heading">
              <span class="harness__run-id" data-test="harness-run-id">
                运行 {{ run.run_id }}
              </span>
              <el-tag :type="harnessStatusTagType(run.status)" effect="light" data-test="harness-run-status">
                {{ harnessStatusLabel(run.status) }}
              </el-tag>
              <span class="harness__meta" data-test="harness-trace-id">
                Trace：{{ run.trace_id || '未采集' }}
              </span>
              <span class="harness__meta" data-test="harness-workspace-id">
                Workspace：{{ run.workspace_id || '未上报' }}
              </span>
              <span v-if="run.current_step_id" class="harness__meta">
                当前步骤：{{ run.current_step_id }}
              </span>
              <span class="harness__meta">更新：{{ formatDateTime(run.updated_at) }}</span>
            </div>
          </header>

          <el-alert
            v-if="actionError"
            type="error"
            show-icon
            :closable="false"
            :title="actionError"
            data-test="harness-action-error"
          />

          <div class="harness__grid">
            <Panel title="Span 树" note="按类型筛选；工具节点展示工作区提交前后版本。">
              <template #actions>
                <label class="harness__filter">
                  <span>类型</span>
                  <select v-model="spanTypeFilter" data-test="span-type-filter">
                    <option value="">全部类型</option>
                    <option
                      v-for="option in spanTypeOptions"
                      :key="option.value"
                      :value="option.value"
                    >
                      {{ option.label }}
                    </option>
                  </select>
                </label>
              </template>

              <p v-if="rows.length === 0" class="harness__muted" data-test="span-empty">
                暂无 Span。
              </p>
              <ul v-else class="harness__spans">
                <li
                  v-for="row in rows"
                  :key="row.span.span_id"
                  class="harness__span"
                  :data-test="`harness-span-${row.span.span_id}`"
                  :style="{ paddingLeft: `${10 + row.depth * 20}px` }"
                >
                  <div class="harness__span-main">
                    <el-tag size="small" type="info" effect="plain">
                      {{ row.span.type }}
                    </el-tag>
                    <span class="harness__span-name" :title="row.span.name">
                      {{ row.span.name }}
                    </span>
                    <el-tag
                      size="small"
                      :type="spanStatusTagType(row.span.status)"
                      effect="light"
                    >
                      {{ spanStatusLabel(row.span.status) }}
                    </el-tag>
                    <span class="harness__span-duration">
                      {{ spanDuration(row.span) }}
                    </span>
                  </div>

                  <div
                    v-if="row.span.type === 'TOOL_EXEC'"
                    class="harness__commits"
                  >
                    <span>
                      commit before：
                      <code data-test="commit-before">
                        {{ row.span.workspace_commit_before || '—' }}
                      </code>
                    </span>
                    <span>
                      commit after：
                      <code data-test="commit-after">
                        {{ row.span.workspace_commit_after || '—' }}
                      </code>
                    </span>
                  </div>
                </li>
              </ul>
            </Panel>

            <Panel title="工作区 Diff" note="选择两个 checkpoint 查看 unified diff。">
              <div class="harness__diff" data-test="diff-panel">
                <div class="harness__diff-controls">
                  <label>
                    <span>from</span>
                    <select v-model="fromHash" data-test="diff-from">
                      <option value="" disabled>选择起始 commit</option>
                      <option
                        v-for="option in checkpointOptions"
                        :key="`from-${option.value}`"
                        :value="option.value"
                      >
                        {{ option.label }}
                      </option>
                    </select>
                  </label>
                  <label>
                    <span>to</span>
                    <select v-model="toHash" data-test="diff-to">
                      <option value="" disabled>选择目标 commit</option>
                      <option
                        v-for="option in checkpointOptions"
                        :key="`to-${option.value}`"
                        :value="option.value"
                      >
                        {{ option.label }}
                      </option>
                    </select>
                  </label>
                  <el-button
                    type="primary"
                    :loading="diffLoading"
                    :disabled="!fromHash || !toHash"
                    data-test="load-diff"
                    @click="handleLoadDiff"
                  >
                    查看 Diff
                  </el-button>
                </div>

                <el-alert
                  v-if="diffError"
                  type="error"
                  show-icon
                  :closable="false"
                  :title="diffError"
                  data-test="diff-error"
                />
                <p v-if="diffTruncated" class="harness__muted" data-test="diff-truncated">
                  输出超过后端上限，仅显示截断后的 diff。
                </p>
                <pre v-if="diffText" class="harness__diff-text" data-test="diff-text">{{ diffText }}</pre>
                <p v-else-if="!diffError" class="harness__muted" data-test="diff-empty">
                  尚未加载 diff。
                </p>
              </div>
            </Panel>
          </div>

          <Panel title="Checkpoints" note="回滚前会二次确认；没有 step_id 的 checkpoint 不可回滚。">
            <el-table
              :data="checkpoints"
              size="small"
              empty-text="暂无 checkpoint"
              data-test="checkpoint-table"
            >
              <el-table-column label="Step" min-width="160">
                <template #default="{ row }">
                  {{ row.step_id || '—' }}
                </template>
              </el-table-column>
              <el-table-column label="Commit" min-width="220">
                <template #default="{ row }">
                  <code>{{ row.commit_hash || '—' }}</code>
                </template>
              </el-table-column>
              <el-table-column label="创建时间" min-width="180">
                <template #default="{ row }">
                  {{ formatDateTime(row.created_at) }}
                </template>
              </el-table-column>
              <el-table-column label="操作" width="120" align="right">
                <template #default="{ row }">
                  <el-button
                    size="small"
                    type="danger"
                    plain
                    data-test="rollback-checkpoint"
                    :disabled="!canWrite || !stringValue(row.step_id)"
                    :loading="rollingBackStep !== null && rollingBackStep === stringValue(row.step_id)"
                    @click="handleRollback(row)"
                  >
                    回滚
                  </el-button>
                </template>
              </el-table-column>
            </el-table>
            <el-alert
              v-if="checkpointsError"
              class="harness__checkpoint-error"
              type="warning"
              show-icon
              :closable="false"
              :title="checkpointsError"
              data-test="checkpoints-error"
            />
          </Panel>

          <Panel title="回放" note="Mock 回放使用录制结果；Live 在沙箱中重新执行。">
            <div class="harness__replay">
              <label class="harness__filter">
                <span>模式</span>
                <select v-model="replayMode" data-test="replay-mode">
                  <option value="DETERMINISTIC_MOCK">DETERMINISTIC_MOCK（Mock）</option>
                  <option value="SANDBOX_LIVE">SANDBOX_LIVE（Live）</option>
                </select>
              </label>
              <el-button
                type="primary"
                :loading="replayLoading"
                :disabled="!canWrite"
                data-test="replay-run"
                @click="handleReplay"
              >
                开始回放
              </el-button>
            </div>

            <el-alert
              v-if="replayError"
              class="harness__replay-error"
              type="error"
              show-icon
              :closable="false"
              :title="replayError"
              data-test="replay-error"
            />

            <div v-if="replayResult" class="harness__replay-result" data-test="replay-result">
              <div class="harness__replay-summary">
                <el-tag
                  :type="replayResult.status === 'ok' ? 'success' : replayResult.status === 'mismatch' ? 'warning' : 'danger'"
                  effect="light"
                  data-test="replay-status"
                >
                  {{ replayResult.status }}
                </el-tag>
                <span data-test="replay-mode-value">模式：{{ replayResult.mode }}</span>
                <span data-test="replay-final-state">
                  最终状态：{{ replayResult.final_state || '未上报' }}
                </span>
                <span>工具调用：{{ replayResult.tool_calls ?? '未上报' }}</span>
                <span>工具错误：{{ replayResult.tool_errors ?? '未上报' }}</span>
                <span>耗时：{{ replayResult.duration_ms ?? '未上报' }} ms</span>
              </div>
              <p v-if="replayResult.final_workspace_commit" class="harness__muted">
                最终 commit：<code>{{ replayResult.final_workspace_commit }}</code>
              </p>
              <template v-if="mismatchText">
                <h4 class="harness__subtitle">回放差异</h4>
                <pre class="harness__diff-text" data-test="replay-mismatches">{{ mismatchText }}</pre>
              </template>
              <p v-else class="harness__muted" data-test="replay-no-mismatch">
                回放记录与录制结果一致。
              </p>
            </div>
          </Panel>
        </div>
      </AsyncState>
    </Panel>
  </section>
</template>

<style scoped>
.harness-page {
  width: 100%;
}

.harness {
  display: flex;
  flex-direction: column;
  gap: var(--ep-space-3);
}

.harness__header {
  padding-bottom: var(--ep-space-3);
  border-bottom: 1px solid var(--ep-rule);
}

.harness__heading {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ep-space-2);
}

.harness__run-id {
  color: var(--ep-ink);
  font-size: var(--ep-text-lg);
  font-weight: 600;
}

.harness__meta {
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.harness__grid {
  display: grid;
  grid-template-columns: minmax(0, 1.35fr) minmax(0, 1fr);
  gap: var(--ep-space-3);
}

.harness__filter {
  display: inline-flex;
  align-items: center;
  gap: var(--ep-space-2);
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.harness__filter select,
.harness__diff-controls select {
  min-width: 10rem;
  padding: 4px 8px;
  border: 1px solid var(--ep-rule);
  border-radius: var(--ep-radius, 2px);
  background: var(--ep-surface);
  color: var(--ep-ink);
  font: inherit;
}

.harness__spans {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.harness__span {
  border: 1px solid var(--ep-rule-soft);
  border-radius: var(--ep-radius-panel);
  background: var(--ep-surface);
}

.harness__span-main {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ep-space-2);
  padding: 8px 10px;
}

.harness__span-name {
  min-width: 0;
  flex: 1;
  overflow: hidden;
  color: var(--ep-ink);
  font-size: var(--ep-text-sm);
  font-weight: 500;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.harness__span-duration {
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.harness__commits {
  display: flex;
  flex-wrap: wrap;
  gap: var(--ep-space-2) var(--ep-space-4);
  padding: 0 10px 8px;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.harness__commits code {
  font-size: var(--ep-text-xs);
}

.harness__diff {
  display: flex;
  flex-direction: column;
  gap: var(--ep-space-2);
}

.harness__diff-controls {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: var(--ep-space-2);
}

.harness__diff-controls label {
  display: flex;
  flex-direction: column;
  gap: 3px;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.harness__diff-text {
  max-height: 22rem;
  overflow: auto;
  margin: 0;
  padding: var(--ep-space-3);
  border: 1px solid var(--ep-rule-soft);
  border-radius: var(--ep-radius, 2px);
  background: var(--ep-surface-2);
  color: var(--ep-ink-2);
  font-family: var(--ep-font-mono, monospace);
  font-size: var(--ep-text-xs);
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-word;
}

.harness__checkpoint-error,
.harness__replay-error {
  margin-top: var(--ep-space-2);
}

.harness__replay {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: var(--ep-space-2);
}

.harness__replay-result {
  margin-top: var(--ep-space-3);
}

.harness__replay-summary {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ep-space-2) var(--ep-space-3);
  color: var(--ep-ink-2);
  font-size: var(--ep-text-sm);
}

.harness__subtitle {
  margin: var(--ep-space-2) 0;
  color: var(--ep-ink-2);
  font-size: var(--ep-text-sm);
}

.harness__muted {
  margin: var(--ep-space-2) 0 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-sm);
}

@media (max-width: 1100px) {
  .harness__grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
