<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'

import type { EventSnapshots } from '@/composables/useEventSnapshots'

/**
 * 视口内才请求快照；IntersectionObserver 缺失时直接加载。
 * 快照由页面级 composable 统一缓存，本组件不持有 URL。
 */
const props = defineProps<{
  eventId: number
  hasSnapshot: boolean
  snapshots: EventSnapshots
}>()

const host = ref<HTMLElement | null>(null)
let observer: IntersectionObserver | null = null

function request(): void {
  props.snapshots.ensure(props.eventId, props.hasSnapshot)
  observer?.disconnect()
  observer = null
}

onMounted(() => {
  if (!props.hasSnapshot) {
    return
  }
  if (typeof IntersectionObserver === 'undefined') {
    request()
    return
  }
  observer = new IntersectionObserver(
    (entries) => {
      if (entries.some((entry) => entry.isIntersecting)) {
        request()
      }
    },
    { rootMargin: '120px' },
  )
  if (host.value) {
    observer.observe(host.value)
  }
})

onBeforeUnmount(() => {
  observer?.disconnect()
  observer = null
})

const FALLBACK: Record<string, string> = {
  missing: '已清理',
  forbidden: '无权限',
  error: '加载失败',
}
</script>

<template>
  <div ref="host" class="event-thumb">
    <img
      v-if="snapshots.state(eventId) === 'ready'"
      class="event-thumb__image"
      :src="snapshots.url(eventId) ?? ''"
      alt="事件快照"
    />
    <span v-else class="event-thumb__fallback">
      {{ hasSnapshot ? FALLBACK[snapshots.state(eventId)] ?? '加载中' : '无快照' }}
    </span>
  </div>
</template>

<style scoped>
.event-thumb {
  display: grid;
  width: 72px;
  height: 44px;
  place-items: center;
  overflow: hidden;
  border: 1px solid var(--ep-rule-soft);
  border-radius: 4px;
  background: var(--ep-surface-2);
}

.event-thumb__image {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.event-thumb__fallback {
  color: var(--ep-ink-4);
  font-size: 11px;
}
</style>
