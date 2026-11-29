<script setup lang="ts">
/**
 * 页面标题区：一行标题 + 口径说明 + 右侧操作。
 *
 * 与旧版不同，这里不再包一层白色卡片——结构由底部发丝线表达，
 * 页面主体直接坐在工作面上。
 */
withDefaults(
  defineProps<{
    title: string
    /** 数据口径 / 使用说明，一到两句 */
    description?: string
    /** 右侧的补充读数，例如统计窗口 */
    meta?: string
  }>(),
  {
    description: '',
    meta: '',
  },
)
</script>

<template>
  <div class="page-head">
    <div class="page-head__text">
      <h2 class="page-head__title">{{ title }}</h2>
      <p v-if="description" class="page-head__desc">{{ description }}</p>
      <p v-if="meta" class="page-head__meta ep-num">{{ meta }}</p>
      <slot name="meta" />
    </div>

    <div v-if="$slots.actions" class="page-head__actions">
      <slot name="actions" />
    </div>
  </div>
</template>

<style scoped>
.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--ep-space-4);
  /* 页头色带：横向贴到内容区边缘，纵向留出呼吸；用浅灰而不是彩色，
     让白（顶栏）/ 浅灰（色带）/ 点阵（台面）三层明度自己分层。 */
  margin: calc(-1 * var(--ep-main-pad)) calc(-1 * var(--ep-main-pad)) var(--ep-space-4);
  padding: var(--ep-space-4) var(--ep-main-pad) var(--ep-space-3);
  border-bottom: 1px solid var(--ep-rule);
  background: var(--ep-band);
}

.page-head__text {
  min-width: 0;
}

.page-head__title {
  margin: 0;
  color: var(--ep-ink);
  font-size: var(--ep-text-lg);
  font-weight: 600;
  letter-spacing: var(--ep-tracking-tight);
  line-height: var(--ep-leading-tight);
}

.page-head__desc {
  max-width: 78ch;
  margin: var(--ep-space-1) 0 0;
  color: var(--ep-ink-2);
  font-size: var(--ep-text-sm);
  line-height: 1.55;
}

.page-head__meta {
  margin: var(--ep-space-1) 0 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.page-head__actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: var(--ep-space-2);
  padding-top: 2px;
}

@media (max-width: 760px) {
  .page-head {
    flex-direction: column;
  }

  .page-head__actions {
    justify-content: flex-start;
    padding-top: 0;
  }
}
</style>
