<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import { ApiError } from '@/api/http'
import { platformApi, type AgentItem } from '@/api/platform'
import AsyncState from '@/components/common/AsyncState.vue'
import PageHeader from '@/components/common/PageHeader.vue'
import Panel from '@/components/common/Panel.vue'
import ReadoutStrip from '@/components/common/ReadoutStrip.vue'
import type { ReadoutItem } from '@/components/common/readout'
import { formatDateTime } from '@/utils/datetime'

/** 六类角色；后端 agent_type 与之对应。 */
const ROLE_LABELS: Record<string, string> = {
  supervisor: '调度',
  device: '设备',
  vision: '视觉',
  diagnosis: '诊断',
  operations: '运维',
  report: '报告',
}

const items = ref<AgentItem[]>([])
const loading = ref(true)
const error = ref<string | null>(null)
const roleFilter = ref('')
const showLegacy = ref(false)

function errorToMessage(value: unknown): string {
  if (value instanceof ApiError) {
    return value.message
  }
  if (value instanceof Error && value.message) {
    return value.message
  }
  return '请求失败，请稍后重试'
}

async function load(): Promise<void> {
  loading.value = true
  error.value = null
  try {
    const page = await platformApi.agents({ size: 100 })
    items.value = page.items
  } catch (cause) {
    items.value = []
    error.value = errorToMessage(cause)
  } finally {
    loading.value = false
  }
}

onMounted(load)

/** bench* 是压测遗留记录，默认隐藏，避免演示时干扰。 */
function isLegacy(agent: AgentItem): boolean {
  return agent.name.startsWith('bench')
}

const visible = computed(() =>
  items.value
    .filter((agent) => showLegacy.value || !isLegacy(agent))
    .filter((agent) => !roleFilter.value || agent.agent_type === roleFilter.value),
)

const roleOptions = computed(() => {
  const seen = new Set(items.value.filter((a) => !isLegacy(a)).map((a) => a.agent_type))
  return [...seen].map((type) => ({ value: type, label: ROLE_LABELS[type] ?? type }))
})

const readouts = computed<ReadoutItem[]>(() => {
  const live = items.value.filter((agent) => !isLegacy(agent))
  const active = live.filter((agent) => agent.status === 'active')
  const roles = new Set(live.map((agent) => agent.agent_type))
  return [
    {
      label: 'Agent 总数',
      value: String(live.length),
      unit: '个',
      note: '不含压测遗留（bench*）记录。',
    },
    {
      label: '启用中',
      value: String(active.length),
      unit: '个',
      note: '只有启用的 Agent 才能在节点执行时被调用。',
    },
    {
      label: '角色覆盖',
      value: String(roles.size),
      unit: `/ 6`,
      note: '调度 / 设备 / 视觉 / 诊断 / 运维 / 报告。',
    },
    {
      label: '已发布版本',
      value: String(live.filter((agent) => agent.current_version > 0).length),
      unit: '个',
      note: '工作流节点引用的是已发布的 Agent 版本。',
    },
  ]
})

function roleLabel(type: string): string {
  return ROLE_LABELS[type] ?? type
}

function statusLabel(status: string): string {
  return status === 'active' ? '启用' : status === 'disabled' ? '停用' : status
}

function fixtureOf(agent: { config?: Record<string, unknown> | null }): string {
  const fixture = agent.config?.mock_fixture
  return typeof fixture === 'string' ? fixture : '—'
}
</script>

<template>
  <section class="agents-page">
    <PageHeader
      title="Agent 管理"
      description="六类角色的 Agent 配置与发布状态；工作流中的 agent 节点按名称引用已发布版本。"
    >
      <template #actions>
        <el-select
          v-model="roleFilter"
          class="agents-page__filter"
          placeholder="全部角色"
          clearable
          size="small"
        >
          <el-option
            v-for="option in roleOptions"
            :key="option.value"
            :label="option.label"
            :value="option.value"
          />
        </el-select>
        <el-checkbox v-model="showLegacy" size="small">显示压测遗留</el-checkbox>
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <AsyncState :loading="loading" :error="error" @retry="load">
      <ReadoutStrip :items="readouts" data-test="agents-readouts" />

      <Panel dense class="agents-page__table">
        <p v-if="visible.length === 0" class="agents-page__empty">当前筛选下没有 Agent</p>
        <el-table v-else :data="visible" row-key="id" size="small" data-test="agents-table">
          <el-table-column label="名称" min-width="170">
            <template #default="{ row }">
              <span class="agents-page__name">{{ row.name }}</span>
            </template>
          </el-table-column>
          <el-table-column label="角色" width="100">
            <template #default="{ row }">{{ roleLabel(row.agent_type) }}</template>
          </el-table-column>
          <el-table-column label="状态" width="90">
            <template #default="{ row }">
              <span
                class="agents-page__dot"
                :class="row.status === 'active' ? 'is-on' : 'is-off'"
                aria-hidden="true"
              ></span>
              {{ statusLabel(row.status) }}
            </template>
          </el-table-column>
          <el-table-column label="当前版本" width="100">
            <template #default="{ row }">
              <span class="ep-num">{{ row.current_version > 0 ? `v${row.current_version}` : '未发布' }}</span>
            </template>
          </el-table-column>
          <el-table-column label="Mock 夹具" min-width="150">
            <template #default="{ row }">
              <code class="agents-page__code">{{ fixtureOf(row) }}</code>
            </template>
          </el-table-column>
          <el-table-column label="更新时间" width="160">
            <template #default="{ row }">
              <span class="agents-page__muted ep-num">{{ formatDateTime(row.updated_at) }}</span>
            </template>
          </el-table-column>
        </el-table>
      </Panel>
    </AsyncState>
  </section>
</template>

<style scoped>
.agents-page {
  width: 100%;
}

.agents-page__filter {
  width: 132px;
}

.agents-page__table {
  margin-top: var(--ep-space-3);
}

.agents-page__name {
  font-weight: 500;
}

.agents-page__dot {
  display: inline-block;
  width: 6px;
  height: 6px;
  margin-right: 6px;
  border-radius: 50%;
  vertical-align: middle;
}

.agents-page__dot.is-on {
  background: var(--ep-ok);
}

.agents-page__dot.is-off {
  background: var(--ep-ink-4);
}

.agents-page__code {
  color: var(--ep-ink-2);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: var(--ep-text-xs);
}

.agents-page__muted {
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.agents-page__empty {
  margin: 0;
  padding: var(--ep-space-6) 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-sm);
  text-align: center;
}
</style>
