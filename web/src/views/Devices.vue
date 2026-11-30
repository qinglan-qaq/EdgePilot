<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import { ApiError } from '@/api/http'
import {
  platformApi,
  platformApiDeviceLink,
  type DeviceItem,
  type EdgeNodeItem,
} from '@/api/platform'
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

/** 字符串错误码 → 面向操作员的中文提示。 */
const DEVICE_ERROR_TEXT: Record<string, string> = {
  connection_not_configured: '设备未配置连接',
  connection_disabled: '设备连接已停用',
  capability_not_supported: '设备不支持该能力',
  probe_unreachable: '设备不可达',
  probe_timeout: '探测超时',
  probe_auth_failed: '探测鉴权失败',
  codec_unsupported: '编码格式不支持',
  capture_failed: '抓图失败',
}

/** 安全读取 `{ error_code }` 结构里的字符串错误码。 */
function errorCodeOfData(data: unknown): string | null {
  if (!data || typeof data !== 'object') {
    return null
  }
  const code = (data as Record<string, unknown>).error_code
  return typeof code === 'string' && code ? code : null
}

/**
 * 从异常中取字符串错误码。
 *
 * 后端把错误码放在错误信封的 `data.error_code`，ApiError.data 保留了这一层；
 * 同时兼容原始 axios 异常与直接抛出的带字符串 code 的对象。
 */
function deviceErrorCode(value: unknown): string | null {
  if (!value || typeof value !== 'object') {
    return null
  }
  if (value instanceof ApiError) {
    const apiDataCode = errorCodeOfData(value.data)
    if (apiDataCode) {
      return apiDataCode
    }
  }
  const record = value as Record<string, unknown>
  const fromData = errorCodeOfData(record.data)
  if (fromData) {
    return fromData
  }
  if (typeof record.error_code === 'string' && record.error_code) {
    return record.error_code
  }
  // 兼容直接抛带字符串 code 的对象（旧测试替身 / 驱动错误）。
  if (typeof record.code === 'string' && record.code) {
    return record.code
  }
  const response = record.response
  if (response && typeof response === 'object') {
    const body = (response as { data?: unknown }).data
    if (body && typeof body === 'object') {
      const envelope = body as Record<string, unknown>
      const envelopeCode = errorCodeOfData(envelope)
      if (envelopeCode) {
        return envelopeCode
      }
      const detailCode = errorCodeOfData(envelope.data)
      if (detailCode) {
        return detailCode
      }
    }
  }
  return null
}

/** 优先翻译已知错误码，拿不到码时退回后端/异常 message。 */
function deviceErrorText(value: unknown): string {
  const code = deviceErrorCode(value)
  if (code) {
    return DEVICE_ERROR_TEXT[code] ?? `设备操作失败（${code}）`
  }
  if (value instanceof ApiError && value.message) {
    return value.message
  }
  if (value instanceof Error && value.message) {
    return value.message
  }
  return '设备操作失败，请稍后重试'
}

interface LastProbe {
  ok: boolean
  at: string
  width: number | null
  height: number | null
  latency_ms: number | null
  error_code: string | null
}

type DeviceAction = 'probe' | 'capture'

/** 按设备记录进行中的操作，只有当前行会被禁用。 */
const busy = ref<Record<number, DeviceAction>>({})
const probeMessage = ref<string | null>(null)
const probeError = ref<string | null>(null)
/** 仅缓存本次会话内探测过的设备，避免每行都请求 /probes 造成 N+1。 */
const lastProbe = ref<Record<number, LastProbe>>({})

function clearFeedback(): void {
  probeMessage.value = null
  probeError.value = null
}

function setBusy(deviceId: number, action: DeviceAction): void {
  busy.value = { ...busy.value, [deviceId]: action }
}

function clearBusy(deviceId: number): void {
  const next = { ...busy.value }
  delete next[deviceId]
  busy.value = next
}

/** 探测单台设备：刷新提示条，并把结果记入「本次会话探测」。 */
async function handleProbe(deviceId: number): Promise<void> {
  if (busy.value[deviceId]) {
    return
  }
  setBusy(deviceId, 'probe')
  probeMessage.value = null
  probeError.value = null
  try {
    const result = await platformApiDeviceLink.probe(deviceId)
    if (result.ok) {
      probeMessage.value =
        result.width !== null && result.height !== null
          ? `${result.width}×${result.height}${
              result.latency_ms !== null ? ` · ${result.latency_ms}ms` : ''
            }`
          : '探测成功'
    } else {
      probeError.value = deviceErrorText(result)
    }
    lastProbe.value = {
      ...lastProbe.value,
      [deviceId]: {
        ok: result.ok,
        at: new Date().toISOString(),
        width: result.width,
        height: result.height,
        latency_ms: result.latency_ms,
        error_code: result.error_code,
      },
    }
  } catch (cause) {
    probeError.value = deviceErrorText(cause)
    lastProbe.value = {
      ...lastProbe.value,
      [deviceId]: {
        ok: false,
        at: new Date().toISOString(),
        width: null,
        height: null,
        latency_ms: null,
        error_code: deviceErrorCode(cause),
      },
    }
  } finally {
    clearBusy(deviceId)
  }
}

/**
 * 抓图：点击时同步预开空白窗口，避免 await 之后被浏览器拦截；
 * 拿到对象 URL 后再把窗口导航过去，失败时关闭空白窗口。
 */
async function handleCapture(deviceId: number): Promise<void> {
  if (busy.value[deviceId]) {
    return
  }
  const win = window.open('', '_blank')
  if (!win) {
    probeMessage.value = null
    probeError.value = '浏览器拦截了新窗口，请允许弹窗后重试'
    return
  }
  setBusy(deviceId, 'capture')
  probeMessage.value = null
  probeError.value = null
  try {
    const objectUrl = await platformApiDeviceLink.capture(deviceId)
    win.location.href = objectUrl
    probeMessage.value = '抓图已在新窗口打开'
    setTimeout(() => {
      if (typeof URL.revokeObjectURL === 'function') {
        URL.revokeObjectURL(objectUrl)
      }
    }, 60_000)
  } catch (cause) {
    if (typeof win.close === 'function') {
      win.close()
    }
    probeError.value = deviceErrorText(cause)
  } finally {
    clearBusy(deviceId)
  }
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

    <div v-if="probeMessage || probeError" class="devices-page__feedback">
      <el-alert
        class="devices-page__alert"
        data-test="devices-feedback"
        :type="probeError ? 'error' : 'success'"
        :title="probeError ?? probeMessage ?? ''"
        closable
        show-icon
        @close="clearFeedback"
      />
    </div>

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
          <el-table-column label="本次会话探测" width="190">
            <template #default="{ row }">
              <template v-if="lastProbe[row.id]">
                <el-tag
                  :type="lastProbe[row.id].ok ? 'success' : 'danger'"
                  effect="light"
                  size="small"
                >
                  {{ lastProbe[row.id].ok ? '正常' : '失败' }}
                </el-tag>
                <span class="devices-page__muted ep-num">
                  {{ formatDateTime(lastProbe[row.id].at) }}
                </span>
              </template>
              <span v-else class="devices-page__muted">—</span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="170">
            <template #default="{ row }">
              <el-button
                size="small"
                :loading="busy[row.id] === 'probe'"
                :disabled="busy[row.id] === 'probe'"
                data-test="device-probe"
                @click="handleProbe(row.id)"
              >
                探测
              </el-button>
              <el-button
                size="small"
                :loading="busy[row.id] === 'capture'"
                :disabled="busy[row.id] === 'capture'"
                data-test="device-capture"
                @click="handleCapture(row.id)"
              >
                抓图
              </el-button>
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

.devices-page__feedback {
  display: flex;
  justify-content: flex-end;
  margin-bottom: var(--ep-space-3);
}

.devices-page__alert {
  width: min(100%, 440px);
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
