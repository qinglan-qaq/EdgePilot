<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import { ApiError } from '@/api/http'
import { visionApi, type VisionHealth, type VisionOverview } from '@/api/vision'
import AsyncState from '@/components/common/AsyncState.vue'
import PageHeader from '@/components/common/PageHeader.vue'
import Panel from '@/components/common/Panel.vue'
import ReadoutStrip from '@/components/common/ReadoutStrip.vue'
import type { ReadoutItem } from '@/components/common/readout'
import { formatDateTime } from '@/utils/datetime'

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

const overview = ref<VisionOverview | null>(null)
const health = ref<VisionHealth | null>(null)
const loading = ref(true)
const error = ref<string | null>(null)

let token = 0

/** 并行加载统计与健康状态；健康不可达仍展示统计数据。 */
async function load(): Promise<void> {
  const current = ++token
  loading.value = true
  error.value = null

  try {
    const [stats, healthState] = await Promise.all([
      visionApi.overview(),
      visionApi.health().catch(() => null),
    ])
    if (current !== token) {
      return
    }
    overview.value = stats
    health.value = healthState
  } catch (cause) {
    if (current !== token) {
      return
    }
    overview.value = null
    error.value = errorToMessage(cause)
  } finally {
    if (current === token) {
      loading.value = false
    }
  }
}

onMounted(load)

const stats = computed<ReadoutItem[]>(() => {
  const data = overview.value
  if (!data) {
    return []
  }
  return [
    {
      label: '识别任务',
      value: String(data.tasks.total ?? 0),
      note: '已完成 / 进行中 / 失败的任务数。',
      testid: 'overview-stat',
    },
    {
      label: '已处理帧',
      value: String(data.frames.processed_total ?? 0),
      note: '所有任务 artifact 汇总的处理帧数。',
      testid: 'overview-stat',
    },
    {
      label: '检测目标',
      value: String(data.detections.total ?? 0),
      note: '全部采样帧中的检测目标总数。',
      testid: 'overview-stat',
    },
    {
      label: '视觉事件',
      value: String(data.events.total ?? 0),
      note: '由识别结果生成的 vision.detection 事件数。',
      testid: 'overview-stat',
    },
  ]
})

const modelVersion = computed(
  () =>
    health.value?.model?.model_version ??
    overview.value?.model?.model_version ??
    '未上报',
)

const device = computed(
  () => health.value?.model?.device ?? overview.value?.model?.device ?? '未上报',
)

const license = computed(() => health.value?.model?.license ?? '未上报')

const reachableText = computed(() => {
  if (!health.value) {
    return '状态未上报'
  }
  return health.value.reachable ? '推理服务可达' : '推理服务不可达'
})

const serviceStatus = computed(
  () => String(health.value?.service?.status ?? '未上报'),
)

const recentTasks = computed(() => overview.value?.recent_tasks ?? [])
</script>

<template>
  <section class="vision-overview">
    <PageHeader
      title="识别概览"
      description="全部指标来自真实 vision API；检测帧与目标数由后端 artifact 汇总，前端不重新计算。"
    >
      <template #actions>
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <AsyncState :loading="loading" :error="error" @retry="load">
      <template v-if="overview">
        <ReadoutStrip :items="stats" data-test="overview-stats" />

        <div class="vision-overview__panels">
          <Panel
            title="推理服务"
            note="健康检查直连 vision-service，不可达时仍展示统计数据。"
            data-test="vision-health"
          >
            <el-descriptions :column="1" size="small">
              <el-descriptions-item label="服务状态">
                {{ reachableText }}
              </el-descriptions-item>
              <el-descriptions-item label="服务 / 版本">
                {{ serviceStatus }} · {{ health?.service?.version ?? '—' }}
              </el-descriptions-item>
              <el-descriptions-item label="模型版本">
                {{ modelVersion }}
              </el-descriptions-item>
              <el-descriptions-item label="运行设备">
                {{ device }}
              </el-descriptions-item>
              <el-descriptions-item label="模型许可">
                {{ license }}
              </el-descriptions-item>
              <el-descriptions-item v-if="health?.error" label="错误">
                <span class="vision-overview__error">{{ health.error }}</span>
              </el-descriptions-item>
            </el-descriptions>
          </Panel>

          <Panel title="最近识别任务" data-test="overview-recent">
            <ul v-if="recentTasks.length > 0" class="vision-overview__recent">
              <li v-for="task in recentTasks" :key="task.task_uid">
                <router-link
                  class="vision-overview__recent-name"
                  :to="`/vision/records/${task.task_uid}`"
                >
                  {{ task.video_filename }}
                </router-link>
                <span class="vision-overview__recent-meta ep-num">
                  {{ task.status }} · {{ formatDateTime(task.created_at) }}
                </span>
              </li>
            </ul>
            <p v-else class="vision-overview__empty">暂无识别任务</p>
          </Panel>
        </div>
      </template>
    </AsyncState>
  </section>
</template>

<style scoped>
.vision-overview {
  width: 100%;
}

.vision-overview__panels {
  display: grid;
  /* 用 auto-fit 而不是固定两列：容器变窄时自动叠成一列，
     不再依赖视口断点（主内容区比视口窄，断点会误判） */
  grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
  gap: var(--ep-space-3);
  margin-top: var(--ep-space-3);
}

.vision-overview__recent {
  margin: 0;
  padding: 0;
  list-style: none;
}

.vision-overview__recent li {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--ep-space-3);
  padding: var(--ep-space-2) 0;
  border-bottom: 1px solid var(--ep-rule-soft);
}

.vision-overview__recent li:last-child {
  border-bottom: none;
}

.vision-overview__recent-name {
  color: var(--ep-focus);
  font-size: var(--ep-text-base);
  font-weight: 500;
}

.vision-overview__recent-name:hover {
  text-decoration: underline;
  text-underline-offset: 2px;
}

.vision-overview__recent-meta {
  flex-shrink: 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.vision-overview__empty {
  margin: 0;
  padding: var(--ep-space-5) 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-sm);
  text-align: center;
}

.vision-overview__error {
  color: var(--ep-alert);
}
</style>
