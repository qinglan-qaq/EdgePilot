<script setup lang="ts">
import type { KnowledgeHit } from '@/api/platform'

withDefaults(
  defineProps<{
    hits: KnowledgeHit[]
    /** 无命中时的空白提示 */
    emptyText?: string
  }>(),
  {
    emptyText: '没有匹配的分块',
  },
)

/** null 表示该腿未参与或不可用；缺省字段用 - 区分数据缺失。 */
function scoreText(value: number | null | undefined): string {
  if (value === null) {
    return '—'
  }
  if (value === undefined) {
    return '-'
  }
  return value.toFixed(3)
}

function sourceLabel(hit: KnowledgeHit): string {
  return hit.source ?? '未知来源'
}
</script>

<template>
  <div class="evidence-table">
    <p v-if="hits.length === 0" class="evidence-table__empty">{{ emptyText }}</p>
    <table v-else class="evidence-table__table" data-test="knowledge-evidence-table">
      <thead>
        <tr>
          <th class="evidence-table__col-main">标题</th>
          <th class="evidence-table__col-snippet">片段</th>
          <th class="evidence-table__col-score">vector</th>
          <th class="evidence-table__col-score">fts</th>
          <th class="evidence-table__col-score">trigram</th>
          <th class="evidence-table__col-score">rrf</th>
          <th class="evidence-table__col-score">rerank</th>
          <th class="evidence-table__col-score">score</th>
        </tr>
      </thead>
      <tbody>
        <tr
          v-for="hit in hits"
          :key="hit.chunk_id"
          class="evidence-table__row"
          data-test="evidence-row"
        >
          <td class="evidence-table__main">
            <div class="evidence-table__title">{{ hit.title ?? '未命名文档' }}</div>
            <div class="evidence-table__meta ep-num">#{{ hit.chunk_no }}</div>
            <div class="evidence-table__source">{{ sourceLabel(hit) }}</div>
          </td>
          <td class="evidence-table__snippet">{{ hit.snippet }}</td>
          <td class="evidence-table__score ep-num">{{ scoreText(hit.scores?.vector) }}</td>
          <td class="evidence-table__score ep-num">{{ scoreText(hit.scores?.fts) }}</td>
          <td class="evidence-table__score ep-num">{{ scoreText(hit.scores?.trigram) }}</td>
          <td class="evidence-table__score ep-num">{{ scoreText(hit.scores?.rrf) }}</td>
          <td class="evidence-table__score ep-num">{{ scoreText(hit.scores?.rerank) }}</td>
          <td class="evidence-table__score evidence-table__score--total ep-num">
            {{ scoreText(hit.score) }}
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</template>

<style scoped>
.evidence-table {
  width: 100%;
  overflow-x: auto;
}

.evidence-table__table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--ep-text-xs);
}

.evidence-table__table th {
  padding: var(--ep-space-2) var(--ep-space-2);
  border-bottom: 1px solid var(--ep-rule);
  color: var(--ep-ink-3);
  font-weight: 500;
  text-align: right;
  white-space: nowrap;
}

.evidence-table__table th.evidence-table__col-main {
  text-align: left;
}

.evidence-table__row {
  border-bottom: 1px solid var(--ep-rule-soft);
}

.evidence-table__row:last-child {
  border-bottom: none;
}

.evidence-table__table td {
  padding: var(--ep-space-2);
  vertical-align: top;
}

.evidence-table__main {
  min-width: 140px;
}

.evidence-table__col-snippet {
  text-align: left;
}

.evidence-table__title {
  color: var(--ep-ink);
  font-size: var(--ep-text-sm);
  font-weight: 500;
}

.evidence-table__meta {
  margin-top: 2px;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.evidence-table__snippet {
  min-width: 220px;
  color: var(--ep-ink-2);
  font-size: var(--ep-text-sm);
  line-height: 1.65;
}

.evidence-table__source {
  margin-top: 2px;
  color: var(--ep-ink-4);
  font-size: var(--ep-text-xs);
}

.evidence-table__score {
  color: var(--ep-ink-2);
  text-align: right;
  white-space: nowrap;
}

.evidence-table__score--total {
  color: var(--ep-ink);
  font-weight: 600;
}

.evidence-table__empty {
  margin: 0;
  padding: var(--ep-space-4) 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-sm);
}
</style>
