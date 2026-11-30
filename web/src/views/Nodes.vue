<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import { ApiError } from '@/api/http'
import { platformApi, type EdgeNodeItem } from '@/api/platform'
import AsyncState from '@/components/common/AsyncState.vue'
import PageHeader from '@/components/common/PageHeader.vue'
import Panel from '@/components/common/Panel.vue'
import ReadoutStrip from '@/components/common/ReadoutStrip.vue'
import type { ReadoutItem } from '@/components/common/readout'
import { formatDateTime } from '@/utils/datetime'

const items = ref<EdgeNodeItem[]>([])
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

async function load(): Promise<void> {
  loading.value = true
  error.value = null
  try {
    const page = await platformApi.nodes({ size: 100 })
    items.value = page.items
  } catch (cause) {
    items.value = []
    error.value = errorToMessage(cause)
  } finally {
    loading.value = false
  }
}

onMounted(load)

const online = computed(() => items.value.filter((node) => node.status === 'online').length)

const readouts = computed<ReadoutItem[]>(() => [
  {
    label: '节点总数',
    value: String(items.value.length),
    unit: '个',
    note: '由 edge-agent 注册并每 5 秒心跳。',
  },
  {
    label: '在线',
    value: String(online.value),
    unit: '个',
    note: '心跳超时会被离线扫描标记。',
  },
  {
    label: '离线',
    value: String(items.value.length - online.value),
    unit: '个',
    note: '离线节点上的设备无法接收下行命令。',
  },
  {
    label: '覆盖系统',
    value: String(new Set(items.value.map((n) => n.os ?? 'unknown')).size),
    unit: '种',
    note: '记录节点上报的 os / arch 组合。',
  },
])

/**
 * 边缘节点的连接态与工作流节点执行态是两套词表：
 * `@/utils/status` 里的 nodeStatusLabel 映射的是 pending/running/succeeded，
 * 这里必须单独映射 online/offline，否则会原样回退成英文。
 */
function connectivityLabel(status: string): string {
  return status === 'online' ? '在线' : status === 'offline' ? '离线' : status
}

function connectivityTagType(status: string): 'success' | 'info' | 'danger' {
  return status === 'online' ? 'success' : status === 'offline' ? 'danger' : 'info'
}

function heartbeatText(node: { last_heartbeat_at?: string | null }): string {
  return node.last_heartbeat_at ? formatDateTime(node.last_heartbeat_at) : '未上报'
}
</script>

<template>
  <section class="nodes-page">
    <PageHeader
      title="节点"
      description="边缘节点注册信息、在线状态与资源指标；数据来自节点心跳上报。"
    >
      <template #actions>
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <AsyncState :loading="loading" :error="error" @retry="load">
      <ReadoutStrip :items="readouts" data-test="nodes-readouts" />

      <Panel dense class="nodes-page__table">
        <p v-if="items.length === 0" class="nodes-page__empty">暂无已注册节点</p>
        <el-table v-else :data="items" row-key="id" size="small" data-test="nodes-table">
          <el-table-column label="节点" min-width="180">
            <template #default="{ row }">
              <span class="nodes-page__name">{{ row.name }}</span>
              <code class="nodes-page__key">{{ row.node_key }}</code>
            </template>
          </el-table-column>
          <el-table-column label="状态" width="96">
            <template #default="{ row }">
              <el-tag :type="connectivityTagType(row.status)" effect="light" size="small">
                {{ connectivityLabel(row.status) }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="系统" width="130">
            <template #default="{ row }">
              {{ row.os ?? '—' }} / {{ row.arch ?? '—' }}
            </template>
          </el-table-column>
          <el-table-column label="IP" width="130">
            <template #default="{ row }">
              <span class="ep-num">{{ row.ip ?? '—' }}</span>
            </template>
          </el-table-column>
          <el-table-column label="Agent 版本" width="120">
            <template #default="{ row }">{{ row.agent_version ?? '—' }}</template>
          </el-table-column>
          <el-table-column label="最近心跳" width="160">
            <template #default="{ row }">
              <span class="nodes-page__muted ep-num">{{ heartbeatText(row) }}</span>
            </template>
          </el-table-column>
        </el-table>
      </Panel>
    </AsyncState>
  </section>
</template>

<style scoped>
.nodes-page {
  width: 100%;
}

.nodes-page__table {
  margin-top: var(--ep-space-3);
}

.nodes-page__name {
  font-weight: 500;
}

.nodes-page__key {
  display: block;
  margin-top: 2px;
  color: var(--ep-ink-3);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: var(--ep-text-xs);
}

.nodes-page__muted {
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.nodes-page__empty {
  margin: 0;
  padding: var(--ep-space-6) 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-sm);
  text-align: center;
}
</style>
