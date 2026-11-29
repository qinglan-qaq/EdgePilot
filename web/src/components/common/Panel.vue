<script setup lang="ts">
/**
 * 面板：真正需要被框住的一块内容（画面、图表、画布）。
 *
 * 只有这些内容值得一个边框；纯文字区块交给 PageHeader 和发丝线，
 * 避免整页都是同一种圆角卡片。
 */
withDefaults(
  defineProps<{
    title?: string
    /** 标题下的口径说明 */
    note?: string
    /** 紧凑模式：用于并排的次要面板 */
    dense?: boolean
  }>(),
  {
    title: '',
    note: '',
    dense: false,
  },
)
</script>

<template>
  <section class="panel" :class="{ 'panel--dense': dense }">
    <header v-if="title || $slots.actions" class="panel__head">
      <div class="panel__head-text">
        <h3 v-if="title" class="panel__title">{{ title }}</h3>
        <p v-if="note" class="panel__note">{{ note }}</p>
      </div>
      <div v-if="$slots.actions" class="panel__actions">
        <slot name="actions" />
      </div>
    </header>

    <div class="panel__body">
      <slot />
    </div>
  </section>
</template>

<style scoped>
.panel {
  display: flex;
  min-width: 0;
  flex-direction: column;
  border: 1px solid var(--ep-rule);
  border-radius: var(--ep-radius-panel);
  background: var(--ep-surface);
  box-shadow: var(--ep-shadow-1);
}

.panel__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--ep-space-3);
  padding: var(--ep-space-3) var(--ep-space-4);
  border-bottom: 1px solid var(--ep-rule-soft);
}

.panel__head-text {
  min-width: 0;
}

.panel__title {
  margin: 0;
  color: var(--ep-ink);
  font-size: var(--ep-text-md);
  font-weight: 600;
  line-height: var(--ep-leading-tight);
}

.panel__note {
  max-width: 74ch;
  margin: 3px 0 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
  line-height: 1.5;
}

.panel__actions {
  display: flex;
  flex-shrink: 0;
  align-items: center;
  gap: var(--ep-space-2);
}

.panel__body {
  min-width: 0;
  flex: 1;
  padding: var(--ep-space-4);
}

.panel--dense .panel__head {
  padding: var(--ep-space-2) var(--ep-space-3);
}

.panel--dense .panel__body {
  padding: var(--ep-space-3);
}
</style>
