<script setup lang="ts">
/**
 * 品牌标识：只画三个角的取景框 + 一条穿出开口的对角线。
 *
 * 设计意图：框＝边缘节点与检测 ROI，缺口＋斜线＝从边缘向外的领航；
 * 箭头末端复用框的直角语言，让图标内部自洽而不是拼贴。
 * 全部用 currentColor，因此能直接继承墨色，也可在深色底部反白。
 */
withDefaults(
  defineProps<{
    /** 视觉尺寸（px），默认 32 */
    size?: number
  }>(),
  {
    size: 32,
  },
)
</script>

<template>
  <svg
    class="brand-mark"
    :width="size"
    :height="size"
    viewBox="0 0 24 24"
    fill="none"
    role="img"
    aria-label="EdgePilot"
  >
    <g
      stroke="currentColor"
      stroke-width="1.7"
      stroke-linecap="square"
      stroke-linejoin="miter"
    >
      <path d="M3.4 8.6V5.2a1.8 1.8 0 0 1 1.8-1.8h3.4" />
      <path d="M3.4 15.4v3.4a1.8 1.8 0 0 0 1.8 1.8h3.4" />
      <path d="M15.4 20.6H19a1.8 1.8 0 0 0 1.8-1.8v-3.4" />
      <path d="M11 13 19.6 4.4" />
      <path d="M15.2 4.4h4.4v4.4" />
    </g>
  </svg>
</template>

<style scoped>
.brand-mark {
  display: block;
  color: var(--ep-ink);
}
</style>
