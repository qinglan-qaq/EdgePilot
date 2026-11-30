<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'

import { ApiError } from '@/api/http'
import { platformApi, type DashboardSummary } from '@/api/platform'
import AsyncState from '@/components/common/AsyncState.vue'
import PageHeader from '@/components/common/PageHeader.vue'
import Panel from '@/components/common/Panel.vue'
import ReadoutStrip from '@/components/common/ReadoutStrip.vue'
import type { ReadoutItem } from '@/components/common/readout'
import { formatDateTime } from '@/utils/datetime'
import {
  formatDurationMs,
  formatTriggerType,
  runStatusLabel,
  runStatusTagType,
} from '@/utils/status'

const router = useRouter()

const summary = ref<DashboardSummary | null>(null)
const loading = ref(true)
const error = ref<string | null>(null)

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
    const data = await platformApi.summary(24)
    if (current !== token) {
      return
    }
    summary.value = data
  } catch (cause) {
    if (current !== token) {
      return
    }
    summary.value = null
    error.value = errorToMessage(cause)
  } finally {
    if (current === token) {
      loading.value = false
    }
  }
}

onMounted(load)

const readouts = computed<ReadoutItem[]>(() => {
  const counts = summary.value?.counts
  if (!counts) {
    return []
  }
  return [
    {
      label: 'Agent',
      value: String(counts.agents.total),
      unit: '个',
      note: `启用中 ${counts.agents.active} 个；Agent 页默认隐藏压测遗留（bench*）记录。`,
      testid: 'dash-agent',
    },
    {
      label: '工作流',
      value: String(counts.workflows.total),
      unit: '个',
      note: `已发布 ${counts.workflows.published} 个；未发布版本仍可在编辑器试跑。`,
      testid: 'dash-workflow',
    },
    {
      label: '运行',
      value: String(counts.runs.total),
      unit: '次',
      note: `成功 ${counts.runs.succeeded} · 失败 ${counts.runs.failed} · 待审批 ${counts.runs.waiting_approval}。`,
      testid: 'dash-run',
    },
    {
      label: '事件',
      value: String(counts.events.total),
      unit: '条',
      note: `高严重度 ${counts.events.high_severity} 条；近 24h 新增 ${counts.events.window_total} 条。`,
      testid: 'dash-event',
    },
    {
      label: '边缘节点',
      value: String(counts.nodes.online),
      unit: `/ ${counts.nodes.total}`,
      note: '在线 / 总数；离线节点会在节点页标红。',
      testid: 'dash-node',
    },
    {
      label: '设备',
      value: String(counts.devices.online),
      unit: `/ ${counts.devices.total}`,
      note: `在线 / 总数；知识库已入库 ${counts.knowledge.documents} 篇文档。`,
      testid: 'dash-device',
    },
  ]
})

const recentRuns = computed(() => summary.value?.recent_runs ?? [])

const windowLabel = computed(() => {
  const data = summary.value
  if (!data) {
    return ''
  }
  return `统计时间 ${formatDateTime(data.generated_at)} · 近 ${data.window_hours} 小时`
})

function openRun(id: number): void {
  void router.push({ name: 'run-detail', params: { id } })
}
</script>

<template>
  <section class="dashboard">
    <PageHeader
      title="概览"
      description="真实数据汇总：Agent、工作流、运行、事件与边缘接入。点击运行行可下钻到节点时间线与 trace。"
    >
      <template #meta>
        <p v-if="windowLabel" class="dashboard__window ep-num">{{ windowLabel }}</p>
      </template>

      <template #actions>
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <AsyncState :loading="loading" :error="error" @retry="load">
      <template v-if="summary">
        <ReadoutStrip :items="readouts" data-test="dashboard-readouts" />

        <div class="dashboard__panels">
          <Panel
            title="最近运行"
            note="按创建时间倒序；失败与待审批的运行会保留真实错误信息。"
            dense
          >
            <p v-if="recentRuns.length === 0" class="dashboard__empty">暂无运行记录</p>
            <el-table
              v-else
              :data="recentRuns"
              row-key="id"
              size="small"
              data-test="dashboard-runs"
              @row-click="(row) => openRun(row.id)"
            >
              <el-table-column label="运行" width="72">
                <template #default="{ row }">
                  <span class="ep-num">#{{ row.id }}</span>
                </template>
              </el-table-column>
              <el-table-column label="工作流" min-width="180">
                <template #default="{ row }">{{ row.workflow_name }}</template>
              </el-table-column>
              <el-table-column label="状态" width="100">
                <template #default="{ row }">
                  <el-tag :type="runStatusTagType(row.status)" effect="light" size="small">
                    {{ runStatusLabel(row.status) }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="触发" width="90">
                <template #default="{ row }">{{ formatTriggerType(row.trigger_type) }}</template>
              </el-table-column>
              <el-table-column label="耗时" width="110">
                <template #default="{ row }">
                  <span class="ep-num">{{ formatDurationMs(row.duration_ms) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="创建时间" width="160">
                <template #default="{ row }">
                  <span class="dashboard__muted ep-num">{{ formatDateTime(row.created_at) }}</span>
                </template>
              </el-table-column>
            </el-table>
          </Panel>

          <Panel title="下一步" note="从这三个入口可以验证链路是否真的通了。" dense>
            <ul class="dashboard__links">
              <li>
                <router-link class="dashboard__link" to="/vision/records">
                  视频识别记录
                </router-link>
                <span class="dashboard__hint">真实 YOLO 推理任务与检测结果</span>
              </li>
              <li>
                <router-link class="dashboard__link" to="/runs">运行追踪</router-link>
                <span class="dashboard__hint">节点时间线、审批与报告输出</span>
              </li>
              <li>
                <router-link class="dashboard__link" to="/observability/traces">
                  Trace 查询
                </router-link>
                <span class="dashboard__hint">span 树与 10 个 Inspector Tab</span>
              </li>
            </ul>
          </Panel>
        </div>
      </template>
    </AsyncState>
  </section>
</template>

<style scoped>
.dashboard {
  width: 100%;
}

.dashboard__window {
  margin: var(--ep-space-1) 0 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.dashboard__panels {
  display: grid;
  grid-template-columns: minmax(0, 2fr) minmax(260px, 1fr);
  gap: var(--ep-space-3);
  margin-top: var(--ep-space-3);
}

.dashboard__empty {
  margin: 0;
  padding: var(--ep-space-5) 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-sm);
  text-align: center;
}

.dashboard__muted {
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.dashboard__links {
  margin: 0;
  padding: 0;
  list-style: none;
}

.dashboard__links li {
  padding: var(--ep-space-2) 0;
  border-bottom: 1px solid var(--ep-rule-soft);
}

.dashboard__links li:last-child {
  border-bottom: none;
}

.dashboard__link {
  color: var(--ep-focus);
  font-size: var(--ep-text-base);
  font-weight: 500;
}

.dashboard__link:hover {
  text-decoration: underline;
  text-underline-offset: 2px;
}

.dashboard__hint {
  display: block;
  margin-top: 2px;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

@media (max-width: 1100px) {
  .dashboard__panels {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
