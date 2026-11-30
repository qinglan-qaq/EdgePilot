<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import { ApiError } from '@/api/http'
import {
  platformApiExtra,
  type KnowledgeDocumentItem,
  type KnowledgeHit,
} from '@/api/platform'
import AsyncState from '@/components/common/AsyncState.vue'
import PageHeader from '@/components/common/PageHeader.vue'
import Panel from '@/components/common/Panel.vue'
import ReadoutStrip from '@/components/common/ReadoutStrip.vue'
import type { ReadoutItem } from '@/components/common/readout'
import { formatDateTime } from '@/utils/datetime'

const documents = ref<KnowledgeDocumentItem[]>([])
const loading = ref(true)
const error = ref<string | null>(null)

const query = ref('')
const searching = ref(false)
const searchError = ref<string | null>(null)
const hits = ref<KnowledgeHit[] | null>(null)
const lastQuery = ref('')

function errorToMessage(value: unknown): string {
  if (value instanceof ApiError) {
    return value.message
  }
  if (value instanceof Error && value.message) {
    return value.message
  }
  return '请求失败，请稍后重试'
}

async function load(): Promise<void> {
  loading.value = true
  error.value = null
  try {
    const page = await platformApiExtra.knowledgeDocuments({ size: 100 })
    documents.value = page.items
  } catch (cause) {
    documents.value = []
    error.value = errorToMessage(cause)
  } finally {
    loading.value = false
  }
}

onMounted(load)

async function runSearch(): Promise<void> {
  const text = query.value.trim()
  if (!text || searching.value) {
    return
  }
  searching.value = true
  searchError.value = null
  try {
    const result = await platformApiExtra.knowledgeSearch(text, 8)
    hits.value = result.results
    lastQuery.value = result.query
  } catch (cause) {
    hits.value = null
    searchError.value = errorToMessage(cause)
  } finally {
    searching.value = false
  }
}

function clearSearch(): void {
  query.value = ''
  hits.value = null
  searchError.value = null
  lastQuery.value = ''
}

const totalChunks = computed(() =>
  documents.value.reduce((sum, doc) => sum + (doc.chunk_count || 0), 0),
)

const readouts = computed<ReadoutItem[]>(() => [
  {
    label: '文档',
    value: String(documents.value.length),
    unit: '篇',
    note: '原创演示手册；不摘抄国家标准原文。',
  },
  {
    label: '分块',
    value: String(totalChunks.value),
    unit: '个',
    note: '按 400–600 字切分，检索以分块为单位。',
  },
  {
    label: '向量索引',
    value: '未启用',
    note: '未接入 embedding，embedding 列为空，向量腿不参与融合。',
  },
  {
    label: '检索方式',
    value: '字面相似度',
    note: '中文全文检索在此配置下不生效，实际命中来自三元组（trigram）相似度。',
  },
])

/** 展示 trigram 原值而不是 RRF：RRF 会把三档差距压缩到小数点后第五位。 */
function scoreText(hit: KnowledgeHit): string {
  const trigram = hit.scores.trigram
  return trigram === null ? '—' : trigram.toFixed(3)
}

function sourceLabel(hit: KnowledgeHit): string {
  return hit.source ?? '未知来源'
}
</script>

<template>
  <section class="knowledge-page">
    <PageHeader
      title="知识库"
      description="文档入库后按语义单元切分，检索以分块为单位；当前环境未接入向量检索，命中来自字面相似度。"
    >
      <template #actions>
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <AsyncState :loading="loading" :error="error" @retry="load">
      <ReadoutStrip :items="readouts" data-test="knowledge-readouts" />

      <Panel class="knowledge-page__search" title="检索" note="输入问题后按分块召回；分数为三元组相似度，越高越接近字面。">
        <div class="knowledge-page__search-row">
          <el-input
            v-model="query"
            placeholder="例如：消防通道被占用该怎么处置"
            clearable
            data-test="knowledge-query"
            @keyup.enter="runSearch"
          />
          <el-button type="primary" :loading="searching" data-test="knowledge-search" @click="runSearch">
            检索
          </el-button>
          <el-button v-if="hits !== null" text @click="clearSearch">清除</el-button>
        </div>

        <el-alert
          v-if="searchError"
          class="knowledge-page__alert"
          type="error"
          :closable="false"
          show-icon
          :title="searchError"
        />

        <template v-if="hits !== null">
          <p class="knowledge-page__summary ep-num">
            「{{ lastQuery }}」命中 {{ hits.length }} 个分块
          </p>
          <p v-if="hits.length === 0" class="knowledge-page__empty">
            没有匹配的分块；当前为字面检索，换个说法或减少关键词可能命中。
          </p>
          <ol v-else class="knowledge-page__hits">
            <li v-for="hit in hits" :key="hit.chunk_id" class="knowledge-page__hit">
              <div class="knowledge-page__hit-head">
                <span class="knowledge-page__hit-title">{{ hit.title ?? '未命名文档' }}</span>
                <span class="knowledge-page__hit-meta ep-num">
                  #{{ hit.chunk_no }} · 相似度 {{ scoreText(hit) }}
                </span>
              </div>
              <p class="knowledge-page__snippet">{{ hit.snippet }}</p>
              <p class="knowledge-page__hit-source">{{ sourceLabel(hit) }}</p>
            </li>
          </ol>
        </template>
      </Panel>

      <Panel dense class="knowledge-page__docs" title="文档列表" note="点击查看来源文件名与入库时间。">
        <p v-if="documents.length === 0" class="knowledge-page__empty">知识库还没有文档</p>
        <el-table v-else :data="documents" row-key="doc_id" size="small" data-test="knowledge-table">
          <el-table-column label="标题" min-width="260">
            <template #default="{ row }">
              <span class="knowledge-page__doc-title">{{ row.title ?? '未命名文档' }}</span>
            </template>
          </el-table-column>
          <el-table-column label="来源文件" min-width="220">
            <template #default="{ row }">
              <code class="knowledge-page__code">{{ row.source ?? '—' }}</code>
            </template>
          </el-table-column>
          <el-table-column label="分块" width="80">
            <template #default="{ row }">
              <span class="ep-num">{{ row.chunk_count }}</span>
            </template>
          </el-table-column>
          <el-table-column label="入库时间" width="160">
            <template #default="{ row }">
              <span class="knowledge-page__muted ep-num">{{ formatDateTime(row.created_at) }}</span>
            </template>
          </el-table-column>
        </el-table>
      </Panel>
    </AsyncState>
  </section>
</template>

<style scoped>
.knowledge-page {
  width: 100%;
}

.knowledge-page__search {
  margin-top: var(--ep-space-3);
}

.knowledge-page__search-row {
  display: flex;
  gap: var(--ep-space-2);
}

.knowledge-page__alert {
  margin-top: var(--ep-space-3);
}

.knowledge-page__summary {
  margin: var(--ep-space-3) 0 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.knowledge-page__hits {
  margin: var(--ep-space-2) 0 0;
  padding: 0;
  list-style: none;
}

.knowledge-page__hit {
  padding: var(--ep-space-3) 0;
  border-bottom: 1px solid var(--ep-rule-soft);
}

.knowledge-page__hit:last-child {
  border-bottom: none;
}

.knowledge-page__hit-head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--ep-space-2);
}

.knowledge-page__hit-title {
  color: var(--ep-ink);
  font-weight: 500;
}

.knowledge-page__hit-meta {
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.knowledge-page__snippet {
  margin: var(--ep-space-1) 0 0;
  color: var(--ep-ink-2);
  font-size: var(--ep-text-sm);
  line-height: 1.65;
}

.knowledge-page__hit-source {
  margin: var(--ep-space-1) 0 0;
  color: var(--ep-ink-4);
  font-size: var(--ep-text-xs);
}

.knowledge-page__docs {
  margin-top: var(--ep-space-3);
}

.knowledge-page__doc-title {
  font-weight: 500;
}

.knowledge-page__code {
  color: var(--ep-ink-2);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: var(--ep-text-xs);
}

.knowledge-page__muted {
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.knowledge-page__empty {
  margin: 0;
  padding: var(--ep-space-4) 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-sm);
}
</style>
