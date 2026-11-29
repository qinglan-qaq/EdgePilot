<script setup lang="ts">
import type { ReadoutItem } from './readout'

/**
 * 读数带：把一组指标排成横向仪表条，用 1px 发丝线分隔。
 *
 * 刻意不用卡片堆叠——同一层级的指标应该像仪表面板上的刻度，
 * 一眼能横向比较，而不是被各自的圆角和投影切碎。
 */
withDefaults(
  defineProps<{
    items: ReadoutItem[]
    /** 每格最小宽度；决定换行时机 */
    min?: string
  }>(),
  {
    min: '168px',
  },
)
</script>

<template>
  <dl class="readout" :style="{ '--readout-min': min }" data-test="readout-strip">
    <div
      v-for="item in items"
      :key="item.label"
      class="readout__cell"
      :data-test="item.testid"
    >
      <dt class="readout__label">{{ item.label }}</dt>
      <dd class="readout__value ep-num">
        {{ item.value }}<span v-if="item.unit" class="readout__unit">{{ item.unit }}</span>
      </dd>
      <p v-if="item.note" class="readout__note">{{ item.note }}</p>
    </div>
  </dl>
</template>

<style scoped>
.readout {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(var(--readout-min), 1fr));
  /* 1px 间隙 + 底色 = 全方向发丝线，换行也不会错位 */
  gap: 1px;
  margin: 0;
  overflow: hidden;
  border: 1px solid var(--ep-rule);
  border-radius: var(--ep-radius-panel);
  background: var(--ep-rule-soft);
  box-shadow: var(--ep-shadow-1);
}

.readout__cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: var(--ep-space-2) var(--ep-space-3);
  background: var(--ep-surface);
}

.readout__label {
  color: var(--ep-ink-2);
  font-size: var(--ep-text-sm);
  line-height: 1.4;
}

.readout__value {
  margin: 0;
  color: var(--ep-ink);
  font-size: var(--ep-text-lg);
  font-weight: 600;
  letter-spacing: -0.02em;
  line-height: var(--ep-leading-tight);
}

.readout__unit {
  margin-left: 3px;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
  font-weight: 400;
  letter-spacing: 0;
}

.readout__note {
  margin: 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
  line-height: 1.45;
}
</style>
