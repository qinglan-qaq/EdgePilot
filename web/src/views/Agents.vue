<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'

import { ApiError } from '@/api/http'
import {
  platformApi,
  platformApiExtra,
  type AgentItem,
  type AgentTestResponse,
} from '@/api/platform'
import AsyncState from '@/components/common/AsyncState.vue'
import MarkdownBlock from '@/components/common/MarkdownBlock.vue'
import PageHeader from '@/components/common/PageHeader.vue'
import Panel from '@/components/common/Panel.vue'
import ReadoutStrip from '@/components/common/ReadoutStrip.vue'
import type { ReadoutItem } from '@/components/common/readout'
import KnowledgeEvidenceTable from '@/components/knowledge/KnowledgeEvidenceTable.vue'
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

interface AgentTestState {
  query: string
  topK: number
  loading: boolean
  error: string | null
  result: AgentTestResponse | null
}

const testStates = reactive<Record<number, AgentTestState>>({})

function ensureTestState(id: number): AgentTestState {
  if (!testStates[id]) {
    testStates[id] = { query: '', topK: 5, loading: false, error: null, result: null }
  }
  return testStates[id]
}

async function load(): Promise<void> {
  loading.value = true
  error.value = null
  try {
    const page = await platformApi.agents({ size: 100 })
    items.value = page.items
    for (const agent of page.items) {
      if (agent.agent_type === 'knowledge') {
        ensureTestState(agent.id)
      }
    }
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

/** 只有 knowledge 类型 Agent 支持试跑面板。 */
const knowledgeAgents = computed(() =>
  visible.value.filter((agent) => agent.agent_type === 'knowledge'),
)

/** 结果区的 error 或失败状态都按失败处理，不伪造答案。 */
async function runTest(agent: AgentItem): Promise<void> {
  const state = ensureTestState(agent.id)
  const text = state.query.trim()
  if (!text || state.loading) {
    return
  }
  state.loading = true
  state.error = null
  state.result = null
  try {
    const response = await platformApiExtra.testAgent(agent.id, {
      query: text,
      top_k: state.topK,
    })
    state.result = response
    if (response.error || response.status === 'failed') {
      state.error = response.error || '试跑失败'
    }
  } catch (cause) {
    state.error = errorToMessage(cause)
  } finally {
    state.loading = false
  }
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

      <Panel
        v-if="knowledgeAgents.length > 0"
        class="agents-page__trial"
        title="知识问答 Agent 试跑"
        note="输入问题与 top_k 试跑 knowledge 类型 Agent，展示答案、工具调用与检索证据。"
      >
        <div
          v-for="agent in knowledgeAgents"
          :key="agent.id"
          class="agents-page__trial-item"
          data-test="agent-trial"
        >
          <h4 class="agents-page__trial-name">{{ agent.name }}</h4>
          <template v-if="testStates[agent.id]">
            <div class="agents-page__trial-row">
              <el-input
                v-model="testStates[agent.id].query"
                placeholder="例如：巡检怎么做"
                clearable
                :data-test="`agent-query-${agent.id}`"
                @keyup.enter="runTest(agent)"
              />
              <el-input-number
                v-model="testStates[agent.id].topK"
                size="small"
                :min="1"
                :max="20"
                controls-position="right"
              />
              <el-button
                type="primary"
                :loading="testStates[agent.id].loading"
                :data-test="`agent-test-${agent.id}`"
                @click="runTest(agent)"
              >
                试跑
              </el-button>
            </div>

            <el-alert
              v-if="testStates[agent.id].error"
              class="agents-page__alert"
              type="error"
              :closable="false"
              show-icon
              :title="testStates[agent.id].error ?? ''"
            />

            <template
              v-if="testStates[agent.id].result && !testStates[agent.id].error"
            >
              <div class="agents-page__trial-block">
                <h5 class="agents-page__trial-title">回答</h5>
                <MarkdownBlock :content="testStates[agent.id].result?.output.answer ?? ''" />
              </div>

              <div class="agents-page__trial-block">
                <h5 class="agents-page__trial-title ep-num">
                  工具调用（{{ testStates[agent.id].result?.tool_calls?.length ?? 0 }}）
                </h5>
                <ul
                  v-if="(testStates[agent.id].result?.tool_calls?.length ?? 0) > 0"
                  class="agents-page__tool-calls"
                  data-test="agent-tool-calls"
                >
                  <li
                    v-for="(call, index) in testStates[agent.id].result?.tool_calls ?? []"
                    :key="index"
                    class="agents-page__tool-call"
                  >
                    <code class="agents-page__code">{{ call.tool }}</code>
                    <span class="agents-page__muted">{{ call.status }}</span>
                    <span class="agents-page__muted ep-num">
                      {{ JSON.stringify(call.arguments ?? {}) }}
                    </span>
                  </li>
                </ul>
                <p v-else class="agents-page__muted">本次试跑没有工具调用记录。</p>
              </div>

              <div class="agents-page__trial-block">
                <h5 class="agents-page__trial-title ep-num">
                  检索证据（{{ testStates[agent.id].result?.retrieval?.results?.length ?? 0 }}）
                </h5>
                <KnowledgeEvidenceTable
                  :hits="testStates[agent.id].result?.retrieval?.results ?? []"
                  empty-text="本次试跑没有检索证据。"
                />
              </div>
            </template>
          </template>
        </div>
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

.agents-page__trial {
  margin-top: var(--ep-space-3);
}

.agents-page__trial-item + .agents-page__trial-item {
  margin-top: var(--ep-space-4);
  padding-top: var(--ep-space-3);
  border-top: 1px solid var(--ep-rule-soft);
}

.agents-page__trial-name {
  margin: 0 0 var(--ep-space-2);
  color: var(--ep-ink);
  font-size: var(--ep-text-sm);
  font-weight: 600;
}

.agents-page__trial-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ep-space-2);
}

.agents-page__alert {
  margin-top: var(--ep-space-3);
}

.agents-page__trial-block {
  margin-top: var(--ep-space-3);
}

.agents-page__trial-title {
  margin: 0 0 var(--ep-space-2);
  color: var(--ep-ink-2);
  font-size: var(--ep-text-sm);
  font-weight: 500;
}

.agents-page__tool-calls {
  margin: 0;
  padding: 0;
  list-style: none;
}

.agents-page__tool-call {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: var(--ep-space-2);
  padding: var(--ep-space-1) 0;
}
</style>
