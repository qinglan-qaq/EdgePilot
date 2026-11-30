<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import { ApiError } from '@/api/http'
import { platformApi, type DeviceItem, type EdgeNodeItem } from '@/api/platform'
import AsyncState from '@/components/common/AsyncState.vue'
import PageHeader from '@/components/common/PageHeader.vue'
import Panel from '@/components/common/Panel.vue'
import ReadoutStrip from '@/components/common/ReadoutStrip.vue'
import type { ReadoutItem } from '@/components/common/readout'
import { formatDateTime } from '@/utils/datetime'

const items = ref<DeviceItem[]>([])
const nodes = ref<EdgeNodeItem[]>([])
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

/** 设备列表与节点列表一起加载：页面需要按 node_id 显示节点名。 */
async function load(): Promise<void> {
  loading.value = true
  error.value = null
  try {
    const [devicePage, nodePage] = await Promise.all([
      platformApi.devices({ size: 100 }),
      platformApi.nodes({ size: 100 }).catch(() => ({ items: [], total: 0, page: 1, size: 0 })),
    ])
    items.value = devicePage.items
    nodes.value = nodePage.items
  } catch (cause) {
    items.value = []
    error.value = errorToMessage(cause)
  } finally {
    loading.value = false
  }
}

onMounted(load)

const nodeName = computed(() => new Map(nodes.value.map((node) => [node.id, node.name])))

const online = computed(() => items.value.filter((device) => device.status === 'online').length)

const readouts = computed<ReadoutItem[]>(() => [
  {
    label: '设备总数',
    value: String(items.value.length),
    unit: '台',
    note: '相机、网关等接入设备。',
  },
  {
    label: '在线',
    value: String(online.value),
    unit: '台',
    note: '离线设备无法执行抓帧与 RTSP 探测。',
  },
  {
    label: '相机',
    value: String(items.value.filter((device) => device.kind === 'camera').length),
    unit: '台',
    note: 'camera 类型设备参与视觉识别。',
  },
  {
    label: '覆盖区域',
    value: String(
      new Set(
        items.value
          .map((device) => device.config?.zone)
          .filter((zone): zone is string => typeof zone === 'string'),
      ).size,
    ),
    unit: '个',
    note: '来自设备配置中的 zone 字段。',
  },
])

function connectivityLabel(status: string): string {
  return status === 'online' ? '在线' : status === 'offline' ? '离线' : status
}

function connectivityTagType(status: string): 'success' | 'info' | 'danger' {
  return status === 'online' ? 'success' : status === 'offline' ? 'danger' : 'info'
}

function zoneOf(device: { config?: Record<string, unknown> | null }): string {
  const zone = device.config?.zone
  return typeof zone === 'string' ? zone : '—'
}

function kindLabel(kind: string): string {
  return kind === 'camera' ? '相机' : kind === 'gateway' ? '网关' : kind
}

function nodeLabel(device: { node_id?: number | null }): string {
  const nodeId = device.node_id
  if (nodeId === null || nodeId === undefined) {
    return '未绑定'
  }
  return nodeName.value.get(nodeId) ?? `节点 #${nodeId}`
}

/** 设备配置里带 simulated 标记时明确标注，避免把演示数据当成真实接入。 */
function isSimulated(device: { config?: Record<string, unknown> | null }): boolean {
  return device.config?.simulated === true
}
</script>

<template>
  <section class="devices-page">
    <PageHeader
      title="设备"
      description="接入设备与所属节点；带「演示」标记的设备来自种子脚本，不是真实接入的硬件。"
    >
      <template #actions>
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <AsyncState :loading="loading" :error="error" @retry="load">
      <ReadoutStrip :items="readouts" data-test="devices-readouts" />

      <Panel dense class="devices-page__table">
        <p v-if="items.length === 0" class="devices-page__empty">暂无接入设备</p>
        <el-table v-else :data="items" row-key="id" size="small" data-test="devices-table">
          <el-table-column label="设备" min-width="170">
            <template #default="{ row }">
              <span class="devices-page__name">{{ row.name }}</span>
              <span v-if="isSimulated(row)" class="devices-page__badge">演示</span>
            </template>
          </el-table-column>
          <el-table-column label="类型" width="90">
            <template #default="{ row }">{{ kindLabel(row.kind) }}</template>
          </el-table-column>
          <el-table-column label="所属节点" min-width="150">
            <template #default="{ row }">{{ nodeLabel(row) }}</template>
          </el-table-column>
          <el-table-column label="区域" width="120">
            <template #default="{ row }">{{ zoneOf(row) }}</template>
          </el-table-column>
          <el-table-column label="状态" width="96">
            <template #default="{ row }">
              <el-tag :type="connectivityTagType(row.status)" effect="light" size="small">
                {{ connectivityLabel(row.status) }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="最后在线" width="160">
            <template #default="{ row }">
              <span class="devices-page__muted ep-num">
                {{ row.last_seen_at ? formatDateTime(row.last_seen_at) : '未上报' }}
              </span>
            </template>
          </el-table-column>
        </el-table>
      </Panel>
    </AsyncState>
  </section>
</template>

<style scoped>
.devices-page {
  width: 100%;
}

.devices-page__table {
  margin-top: var(--ep-space-3);
}

.devices-page__name {
  font-weight: 500;
}

.devices-page__badge {
  margin-left: var(--ep-space-2);
  padding: 0 6px;
  border: 1px solid var(--ep-rule);
  border-radius: var(--ep-radius);
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
  line-height: 16px;
}

.devices-page__muted {
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.devices-page__empty {
  margin: 0;
  padding: var(--ep-space-6) 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-sm);
  text-align: center;
}
</style>
