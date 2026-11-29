<script setup lang="ts">
import {
  NODE_TYPE_META,
  NODE_TYPE_ORDER,
  WORKFLOW_NODE_DRAG_TYPE,
  type WorkflowNodeType,
} from './editor-model'

const props = withDefaults(
  defineProps<{
    /** 只读角色时禁止拖拽与点击添加。 */
    disabled?: boolean
    /** 画布中是否已经存在 start 节点。 */
    hasStart?: boolean
  }>(),
  {
    disabled: false,
    hasStart: false,
  },
)

const emit = defineEmits<{
  add: [type: WorkflowNodeType]
}>()

/** 节点面板中的简短说明。 */
const TYPE_HINTS: Record<WorkflowNodeType, string> = {
  start: '流程唯一入口',
  agent: '调用 Agent',
  tool: '调用工具',
  condition: '按表达式分支',
  approval: '等待人工审批',
  end: '流程终点',
}

/** 拖拽开始时写入节点类型，画布 drop 时读取。 */
function handleDragStart(event: DragEvent, type: WorkflowNodeType): void {
  if (props.disabled) {
    event.preventDefault()
    return
  }
  if (event.dataTransfer) {
    event.dataTransfer.setData(WORKFLOW_NODE_DRAG_TYPE, type)
    event.dataTransfer.setData('text/plain', type)
    event.dataTransfer.effectAllowed = 'move'
  }
}

/** 点击面板项也是真实添加路径之一；与拖拽共用画布的添加逻辑。 */
function handleClick(type: WorkflowNodeType): void {
  if (props.disabled) {
    return
  }
  emit('add', type)
}
</script>

<template>
  <el-card shadow="never" class="palette" :body-style="{ padding: '12px' }">
    <header class="palette__header">
      <h3>节点</h3>
      <span class="palette__count">{{ NODE_TYPE_ORDER.length }} 种</span>
    </header>

    <p class="palette__hint">
      {{ disabled ? '只读模式：可查看但无法添加或修改节点。' : '拖拽到画布，或点击添加到画布。' }}
    </p>

    <ul class="palette__list">
      <li
        v-for="type in NODE_TYPE_ORDER"
        :key="type"
        class="palette__item"
        :class="{ 'palette__item--muted': disabled || (type === 'start' && hasStart) }"
        :draggable="!disabled"
        :data-test="`palette-item-${type}`"
        :data-node-type="type"
        @dragstart="handleDragStart($event, type)"
        @click="handleClick(type)"
      >
        <span
          class="palette__badge"
          :style="{ backgroundColor: NODE_TYPE_META[type].color }"
        >
          {{ NODE_TYPE_META[type].badge }}
        </span>
        <span class="palette__text">
          <strong>{{ NODE_TYPE_META[type].label }}</strong>
          <small>{{ type === 'start' && hasStart ? '已存在 start 节点' : TYPE_HINTS[type] }}</small>
        </span>
      </li>
    </ul>

    <p v-if="hasStart" class="palette__note">工作流只能有一个 start 节点，重复添加会被拒绝。</p>
  </el-card>
</template>

<style scoped>
.palette {
  border-radius: var(--ep-radius-panel);
}

.palette__header {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--ep-space-2);
}

.palette__header h3 {
  margin: 0;
  font-size: var(--ep-text-md);
  font-weight: 600;
  color: var(--ep-ink);
}

.palette__count {
  font-size: var(--ep-text-xs);
  color: var(--ep-ink-3);
  font-variant-numeric: tabular-nums;
}

.palette__hint {
  margin: var(--ep-space-1) 0 var(--ep-space-3);
  font-size: var(--ep-text-xs);
  line-height: 1.6;
  color: var(--ep-ink-3);
}

.palette__list {
  display: flex;
  flex-direction: column;
  gap: 0;
  margin: 0;
  padding: 0;
  list-style: none;
  border-top: 1px solid var(--ep-rule-soft);
}

/* 调色板是可选清单，不是一组按钮：用发丝线分隔的行，不用圆角卡片 */
.palette__item {
  display: flex;
  align-items: center;
  gap: var(--ep-space-2);
  padding: var(--ep-space-2) 0;
  border-bottom: 1px solid var(--ep-rule-soft);
  background: transparent;
  cursor: grab;
  user-select: none;
  transition: background-color 0.15s ease;
}

.palette__item:hover {
  background: var(--ep-surface-2);
}

.palette__item:active {
  cursor: grabbing;
}

.palette__item--muted {
  opacity: 0.5;
  cursor: not-allowed;
}

.palette__badge {
  display: inline-flex;
  flex: none;
  width: 22px;
  height: 22px;
  align-items: center;
  justify-content: center;
  border-radius: var(--ep-radius);
  color: #ffffff;
  font-size: 11px;
  font-weight: 700;
}

.palette__text {
  display: flex;
  min-width: 0;
  flex-direction: column;
}

.palette__text strong {
  font-size: var(--ep-text-base);
  font-weight: 500;
  color: var(--ep-ink);
}

.palette__text small {
  overflow: hidden;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.palette__note {
  margin: var(--ep-space-3) 0 0;
  color: var(--ep-signal-ink);
  font-size: var(--ep-text-xs);
  line-height: 1.6;
}
</style>
