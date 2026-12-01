<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'

import { ApiError } from '@/api/http'
import { platformApiExtra, type EventItem } from '@/api/platform'
import AsyncState from '@/components/common/AsyncState.vue'
import PageHeader from '@/components/common/PageHeader.vue'
import Panel from '@/components/common/Panel.vue'
import ReadoutStrip from '@/components/common/ReadoutStrip.vue'
import type { ReadoutItem } from '@/components/common/readout'
import { useEventSnapshots } from '@/composables/useEventSnapshots'
import { formatDateTime } from '@/utils/datetime'
import { eventTaskQuery } from '@/utils/vision'

const TYPE_LABELS: Record<string, string> = {
  'vision.detection': '视觉检测',
  zone: '区域入侵',
  line: '越线',
  dwell: '滞留',
  count: '计数',
  anomaly: '异常',
}

const SEVERITY_LABELS: Record<string, string> = {
  high: '高',
  medium: '中',
  low: '低',
}

const STATUS_LABELS: Record<string, string> = {
  new: '待处理',
  acked: '已确认',
  ignored: '已忽略',
}

const items = ref<EventItem[]>([])
const total = ref(0)
const loading = ref(true)
const error = ref<string | null>(null)
const page = ref(1)
const PAGE_SIZE = 20

const typeFilter = ref('')
const severityFilter = ref('')
const statusFilter = ref('')
const selected = ref<EventItem | null>(null)
const drawerVisible = ref(false)

const router = useRouter()
const snapshots = useEventSnapshots()
/** 只有上传视频事件且带 task_uid 时才有跳转目标。 */
const jumpTarget = computed(() =>
  selected.value ? eventTaskQuery(selected.value) : null,
)

// 抽屉打开且事件确有快照时才发起请求，避免列表页批量下载。
watch([() => selected.value?.id, () => drawerVisible.value], ([, visible]) => {
  if (visible && selected.value?.has_snapshot) {
    snapshots.ensure(selected.value.id, true)
  }
})

function errorToMessage(value: unknown): string {
  if (value instanceof ApiError) {
    return value.message
  }
  if (value instanceof Error && value.message) {
    return value.message
  }
  return '请求失败，请稍后重试'
}

let token = 0

async function load(): Promise<void> {
  const current = ++token
  loading.value = true
  error.value = null
  try {
    const data = await platformApiExtra.events({
      page: page.value,
      size: PAGE_SIZE,
      event_type: typeFilter.value || undefined,
      severity: severityFilter.value || undefined,
      status: statusFilter.value || undefined,
    })
    if (current !== token) {
      return
    }
    items.value = data.items
    total.value = data.total
  } catch (cause) {
    if (current !== token) {
      return
    }
    items.value = []
    error.value = errorToMessage(cause)
  } finally {
    if (current === token) {
      loading.value = false
    }
  }
}

onMounted(load)

function reload(): void {
  page.value = 1
  void load()
}

function handlePageChange(next: number): void {
  page.value = next
  void load()
}

function openDetail(row: EventItem): void {
  selected.value = row
  drawerVisible.value = true
}

/** 跳回视觉任务详情；缺 frame/t 时只带 task_uid，交给详情页自行定位。 */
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

const readouts = computed<ReadoutItem[]>(() => {
  const withSnapshot = items.value.filter((item) => item.has_snapshot).length
  const high = items.value.filter((item) => item.severity === 'high').length
  const pending = items.value.filter((item) => item.status === 'new').length
  return [
    {
      label: '事件总数',
      value: String(total.value),
      unit: '条',
      note: '当前筛选条件下的总数，随筛选变化。',
    },
    {
      label: '本页高严重度',
      value: String(high),
      unit: '条',
      note: '高级别事件需要创建研判工单。',
    },
    {
      label: '本页待处理',
      value: String(pending),
      unit: '条',
      note: '状态为 new；已确认与已忽略不再计入。',
    },
    {
      label: '本页带快照',
      value: String(withSnapshot),
      unit: '条',
      note: '只有部分事件落盘了画面，其余仅含结构化数据。',
    },
  ]
})

function typeLabel(type: string): string {
  return TYPE_LABELS[type] ?? type
}

function severityLabel(value: string | null): string {
  return value ? (SEVERITY_LABELS[value] ?? value) : '未分级'
}

function severityTagType(value: string | null): 'danger' | 'warning' | 'info' {
  if (value === 'high') {
    return 'danger'
  }
  if (value === 'medium') {
    return 'warning'
  }
  return 'info'
}

function statusLabel(value: string): string {
  return STATUS_LABELS[value] ?? value
}

function confidenceText(value: number | null): string {
  return value === null ? '—' : value.toFixed(3)
}

function bboxText(event: EventItem): string {
  if (!event.bbox) {
    return '无'
  }
  const entries = Object.entries(event.bbox)
    .map(([key, val]) => `${key}=${typeof val === 'number' ? val.toFixed(1) : String(val)}`)
    .join(' ')
  return entries || '无'
}

function payloadText(event: EventItem): string {
  return event.payload ? JSON.stringify(event.payload, null, 2) : '（无 payload）'
}
</script>

<template>
  <section class="events-page">
    <PageHeader
      title="事件中心"
      description="来自边缘节点与视觉识别的事件流；筛选条件由后端执行，前端不拉全量数据。"
    >
      <template #actions>
        <el-select v-model="typeFilter" class="events-page__filter" placeholder="全部类型" clearable size="small" @change="reload">
          <el-option v-for="(label, value) in TYPE_LABELS" :key="value" :label="label" :value="value" />
        </el-select>
        <el-select v-model="severityFilter" class="events-page__filter" placeholder="全部级别" clearable size="small" @change="reload">
          <el-option v-for="(label, value) in SEVERITY_LABELS" :key="value" :label="label" :value="value" />
        </el-select>
        <el-select v-model="statusFilter" class="events-page__filter" placeholder="全部状态" clearable size="small" @change="reload">
          <el-option v-for="(label, value) in STATUS_LABELS" :key="value" :label="label" :value="value" />
        </el-select>
        <el-button size="small" :loading="loading" @click="reload">刷新</el-button>
      </template>
    </PageHeader>

    <AsyncState :loading="loading" :error="error" @retry="load">
      <ReadoutStrip :items="readouts" data-test="events-readouts" />

      <Panel dense class="events-page__table">
        <p v-if="items.length === 0" class="events-page__empty">当前筛选下没有事件</p>
        <el-table v-else :data="items" row-key="id" size="small" data-test="events-table" @row-click="openDetail">
          <el-table-column label="事件" width="96">
            <template #default="{ row }">
              <span class="ep-num">#{{ row.id }}</span>
            </template>
          </el-table-column>
          <el-table-column label="类型" width="110">
            <template #default="{ row }">{{ typeLabel(row.event_type) }}</template>
          </el-table-column>
          <el-table-column label="级别" width="90">
            <template #default="{ row }">
              <el-tag :type="severityTagType(row.severity)" effect="light" size="small">
                {{ severityLabel(row.severity) }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="状态" width="96">
            <template #default="{ row }">{{ statusLabel(row.status) }}</template>
          </el-table-column>
          <el-table-column label="置信度" width="92">
            <template #default="{ row }">
              <span class="ep-num">{{ confidenceText(row.confidence) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="快照" width="80">
            <template #default="{ row }">
              <span :class="row.has_snapshot ? 'events-page__yes' : 'events-page__no'">
                {{ row.has_snapshot ? '有' : '无' }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="发生时间" width="160">
            <template #default="{ row }">
              <span class="events-page__muted ep-num">{{ formatDateTime(row.occurred_at) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="节点 / 设备" min-width="120">
            <template #default="{ row }">
              <span class="events-page__muted">
                {{ row.node_id ?? '—' }} / {{ row.device_id ?? '—' }}
              </span>
            </template>
          </el-table-column>
        </el-table>

        <div v-if="total > PAGE_SIZE" class="events-page__pagination">
          <el-pagination
            :current-page="page"
            :page-size="PAGE_SIZE"
            :total="total"
            layout="total, prev, pager, next"
            background
            @current-change="handlePageChange"
          />
        </div>
      </Panel>
    </AsyncState>

    <el-drawer v-model="drawerVisible" title="事件详情" size="480px">
      <template v-if="selected">
        <dl class="events-page__detail">
          <dt>事件</dt>
          <dd class="ep-num">#{{ selected.id }} · {{ typeLabel(selected.event_type) }}</dd>
          <dt>级别 / 状态</dt>
          <dd>{{ severityLabel(selected.severity) }} / {{ statusLabel(selected.status) }}</dd>
          <dt>发生时间</dt>
          <dd class="ep-num">{{ formatDateTime(selected.occurred_at) }}</dd>
          <dt>接收时间</dt>
          <dd class="ep-num">{{ formatDateTime(selected.received_at) }}</dd>
          <dt>去重键</dt>
          <dd><code class="events-page__code">{{ selected.dedup_key }}</code></dd>
          <dt>模型版本</dt>
          <dd>{{ selected.model_version ?? '—' }}</dd>
          <dt>跟踪 ID</dt>
          <dd>{{ selected.track_id ?? '—' }}</dd>
          <dt>边界框</dt>
          <dd class="ep-num">{{ bboxText(selected) }}</dd>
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
                    : snapshots.state(selected.id) === 'error'
                      ? '快照加载失败'
                      : '快照加载中…' }}
              </span>
            </template>
            <span v-else class="events-page__muted">无快照</span>
            <code
              v-if="selected.has_snapshot && selected.snapshot_path"
              class="events-page__code"
            >
              {{ selected.snapshot_path }}
            </code>
          </dd>
        </dl>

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

        <h4 class="events-page__payload-title">payload</h4>
        <pre class="events-page__payload">{{ payloadText(selected) }}</pre>
      </template>
    </el-drawer>
  </section>
</template>

<style scoped>
.events-page {
  width: 100%;
}

.events-page__filter {
  width: 118px;
}

.events-page__table {
  margin-top: var(--ep-space-3);
}

.events-page__yes {
  color: var(--ep-ok);
}

.events-page__no {
  color: var(--ep-ink-4);
}

.events-page__muted {
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.events-page__empty {
  margin: 0;
  padding: var(--ep-space-6) 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-sm);
  text-align: center;
}

.events-page__pagination {
  display: flex;
  justify-content: flex-end;
  padding-top: var(--ep-space-3);
}

.events-page__detail {
  display: grid;
  grid-template-columns: 96px minmax(0, 1fr);
  gap: var(--ep-space-2) var(--ep-space-3);
  margin: 0;
  font-size: var(--ep-text-sm);
}

.events-page__detail dt {
  color: var(--ep-ink-3);
}

.events-page__detail dd {
  margin: 0;
  word-break: break-all;
}

.events-page__code {
  color: var(--ep-ink-2);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: var(--ep-text-xs);
}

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

.events-page__payload-title {
  margin: var(--ep-space-5) 0 var(--ep-space-2);
  color: var(--ep-ink);
  font-size: var(--ep-text-md);
  font-weight: 600;
}

.events-page__payload {
  margin: 0;
  padding: var(--ep-space-3);
  overflow: auto;
  border: 1px solid var(--ep-rule-soft);
  border-radius: var(--ep-radius);
  background: var(--ep-surface-2);
  color: var(--ep-ink-2);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: var(--ep-text-xs);
  line-height: 1.6;
}
</style>
