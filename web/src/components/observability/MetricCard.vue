<script setup lang="ts">
import { computed } from 'vue'
import { InfoFilled } from '@element-plus/icons-vue'

const props = withDefaults(
  defineProps<{
    /** 指标唯一标识，用于测试与样式定位 */
    metric: string
    label: string
    /** 已格式化好的展示值（null 应在调用方转成“未上报”） */
    value: string
    /** 中文口径说明，随 tooltip 展示 */
    hint: string
    /** 附加说明行 */
    detail?: string | null
    /** 0..1 的进度，仅在有明确分母时传入 */
    progress?: number | null
  }>(),
  {
    detail: null,
    progress: null,
  },
)

const progressPct = computed(() => {
  if (props.progress === null || props.progress === undefined) {
    return null
  }
  const clamped = Math.min(1, Math.max(0, props.progress))
  return `${(clamped * 100).toFixed(0)}%`
})
</script>

<template>
  <div class="metric-card" data-test="metric-card" :data-metric="metric">
    <div class="metric-card__header">
      <span class="metric-card__label">{{ label }}</span>
      <el-tooltip :content="hint" placement="top" effect="dark">
        <span
          class="metric-card__hint"
          data-test="metric-hint"
          :data-hint="hint"
          tabindex="0"
          aria-label="指标口径说明"
        >
          <el-icon><InfoFilled /></el-icon>
        </span>
      </el-tooltip>
    </div>

    <p class="metric-card__value ep-num">{{ value }}</p>

    <div
      v-if="progressPct !== null"
      class="metric-card__progress"
      role="progressbar"
      :aria-valuemin="0"
      :aria-valuemax="1"
      :aria-valuenow="props.progress ?? 0"
    >
      <span class="metric-card__progress-bar" :style="{ width: progressPct }" />
    </div>

    <p v-if="detail" class="metric-card__detail ep-num">{{ detail }}</p>
  </div>
</template>

<style scoped>
.metric-card {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 2px;
  padding: var(--ep-space-3) var(--ep-space-4);
  border: 1px solid var(--ep-rule-soft);
  border-radius: var(--ep-radius-panel);
  background: var(--ep-surface);
  box-shadow: var(--ep-shadow-1);
}

.metric-card__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ep-space-2);
}

.metric-card__label {
  color: var(--ep-ink-2);
  font-size: var(--ep-text-sm);
  line-height: 1.4;
}

.metric-card__hint {
  display: inline-flex;
  flex-shrink: 0;
  color: var(--ep-ink-4);
  cursor: help;
}

.metric-card__hint:hover,
.metric-card__hint:focus-visible {
  color: var(--ep-focus);
}

.metric-card__value {
  margin: 2px 0 0;
  color: var(--ep-ink);
  font-size: var(--ep-text-xl);
  font-weight: 600;
  letter-spacing: -0.02em;
  line-height: var(--ep-leading-tight);
  word-break: break-all;
}

.metric-card__progress {
  height: 3px;
  margin-top: 6px;
  background: var(--ep-surface-3);
}

.metric-card__progress-bar {
  display: block;
  height: 100%;
  background: var(--ep-ink);
}

.metric-card__detail {
  margin: 4px 0 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
  line-height: 1.45;
}
</style>
