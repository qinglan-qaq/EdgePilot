<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'

import PageHeader from '@/components/common/PageHeader.vue'

const route = useRoute()

const title = computed(() => route.meta.title ?? '该模块')
const description = computed(
  () => route.meta.description ?? '当前页面的数据接口尚未接入，暂不展示任何内容。',
)
</script>

<template>
  <!-- 页头与内容是两个独立的块：页头是色带，内容是浅色工作面 -->
  <PageHeader :title="title" description="该模块的数据接口尚未接入。">
    <template #actions>
      <span class="module-pending__state">待接入</span>
    </template>
  </PageHeader>

  <div class="module-pending__body">
    <p class="module-pending__description">{{ description }}</p>
    <p class="module-pending__hint">
      后续任务将接入真实接口与数据；本页不展示模拟统计、模拟列表或占位图表。
    </p>
  </div>
</template>

<style scoped>

/* 状态用文字＋细框表达，不用彩色标签抢注意力 */
.module-pending__state {
  padding: 1px 8px;
  border: 1px solid var(--ep-rule);
  border-radius: var(--ep-radius);
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
  line-height: 18px;
}

.module-pending__body {
  /* 限宽放在正文上，不要限制整页：页头色带需要通到内容区边缘 */
  max-width: 960px;
  padding: var(--ep-space-5);
  /* 内容块做成一张白底圆角面板，浮在点阵工作面上 */
  border: 1px solid var(--ep-rule);
  border-radius: var(--ep-radius-panel);
  background: var(--ep-surface);
  box-shadow: var(--ep-shadow-1);
}

.module-pending__description {
  max-width: 62ch;
  margin: 0 0 var(--ep-space-2);
  color: var(--ep-ink-2);
  font-size: var(--ep-text-base);
  line-height: 1.7;
}

.module-pending__hint {
  max-width: 62ch;
  margin: 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-sm);
  line-height: 1.7;
}
</style>
