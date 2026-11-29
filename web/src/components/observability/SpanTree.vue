<script setup lang="ts">
import { computed, ref } from 'vue'

import type { SpanNode } from '@/api/observability'
import {
  formatDurationMs,
  isFailedSpanStatus,
  runStatusLabel,
  runStatusTagType,
  spanTypeLabel,
} from '@/utils/status'

const props = withDefaults(
  defineProps<{
    nodes: SpanNode[]
    selectedSpanId?: string | null
    /** Trace 总耗时，用于计算 Span 的相对占比；缺失时不显示百分比。 */
    traceDurationMs?: number | null
  }>(),
  {
    selectedSpanId: null,
    traceDurationMs: null,
  },
)

const emit = defineEmits<{
  select: [spanId: string]
}>()

interface TreeInstance {
  setCurrentKey: (key?: string | number | null) => void
}

const treeRef = ref<TreeInstance | null>(null)

/** 根节点始终展开；失败节点及其全部祖先也默认展开，便于直接定位异常链路。 */
const expandedKeys = computed<string[]>(() => {
  const keys = new Set<string>()
  for (const root of props.nodes) {
    keys.add(root.span_id)
  }
  const walk = (list: SpanNode[], ancestors: string[]): void => {
    for (const node of list) {
      const path = [...ancestors, node.span_id]
      const failed = isFailedSpanStatus(node.status) || node.error != null
      if (failed) {
        for (const id of path) {
          keys.add(id)
        }
      }
      if (node.children && node.children.length > 0) {
        walk(node.children, path)
      }
    }
  }
  walk(props.nodes, [])
  return [...keys]
})

const treeProps = { children: 'children', label: 'name' }

/** 当前耗时占 Trace 总耗时的百分比；任一缺失都显示 —，不估算。 */
function relativePercent(node: SpanNode): string {
  const total = props.traceDurationMs
  const duration = node.duration_ms
  if (
    total === null ||
    total === undefined ||
    !Number.isFinite(total) ||
    total <= 0 ||
    duration === null ||
    duration === undefined ||
    !Number.isFinite(duration)
  ) {
    return '—'
  }
  return `${Math.min(100, Math.max(0, (duration / total) * 100)).toFixed(0)}%`
}

function handleNodeClick(data: SpanNode): void {
  treeRef.value?.setCurrentKey(data.span_id)
  emit('select', data.span_id)
}
</script>

<template>
  <div class="span-tree" data-test="span-tree">
    <el-tree
      ref="treeRef"
      :data="nodes"
      node-key="span_id"
      :props="treeProps"
      :default-expanded-keys="expandedKeys"
      :current-node-key="selectedSpanId ?? undefined"
      :expand-on-click-node="false"
      highlight-current
      @node-click="handleNodeClick"
    >
      <template #default="{ data }">
        <div
          class="span-tree__row"
          :class="{ 'span-tree__row--failed': isFailedSpanStatus(data.status) }"
          :data-test="`span-tree-node-${data.span_id}`"
        >
          <el-tag size="small" type="info" effect="plain" class="span-tree__type">
            {{ spanTypeLabel(data.span_type) }}
          </el-tag>
          <span class="span-tree__name" :title="data.name">{{ data.name }}</span>
          <el-tag size="small" :type="runStatusTagType(data.status)" effect="light">
            {{ runStatusLabel(data.status) }}
          </el-tag>
          <span class="span-tree__duration">
            {{ formatDurationMs(data.duration_ms) }}
            <span class="span-tree__percent">({{ relativePercent(data) }})</span>
          </span>
          <el-tag
            v-if="data.attempt && data.attempt > 1"
            size="small"
            type="warning"
            effect="plain"
          >
            第 {{ data.attempt }} 次
          </el-tag>
          <el-tag v-if="data.orphan" size="small" type="warning" effect="light">
            孤立
          </el-tag>
        </div>
      </template>
    </el-tree>
  </div>
</template>

<style scoped>
.span-tree {
  min-width: 0;
}

/* el-tree 的节点内容默认是固定行高；本组件的内容会在窄栏里换行，
   必须放开固定高度，否则第二行会压到下一个节点上。 */
.span-tree :deep(.el-tree-node__content) {
  height: auto;
  min-height: 30px;
  align-items: stretch;
}

/*
 * 240px 的侧栏放不下「类型 + 名称 + 状态 + 耗时」一行，
 * 这里刻意排成两行两列：上行是身份（类型、名称），下行是读数（状态、耗时）。
 */
.span-tree__row {
  display: grid;
  width: 100%;
  min-width: 0;
  grid-template-columns: auto minmax(0, 1fr);
  align-items: center;
  gap: 3px var(--ep-space-2);
  padding: var(--ep-space-1) var(--ep-space-2) var(--ep-space-1) 0;
}

.span-tree__row--failed .span-tree__name {
  color: var(--ep-alert);
}

.span-tree__type {
  justify-self: start;
}

.span-tree__name {
  min-width: 0;
  overflow: hidden;
  color: var(--ep-ink);
  font-size: var(--ep-text-sm);
  font-weight: 500;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.span-tree__duration {
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.span-tree__percent {
  color: var(--ep-ink-4);
}
</style>
