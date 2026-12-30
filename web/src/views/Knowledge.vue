<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import { ApiError } from '@/api/http'
import {
  platformApiExtra,
  type KnowledgeAskResponse,
  type KnowledgeDocumentItem,
  type KnowledgeSearchResponse,
  type KnowledgeUploadOut,
} from '@/api/platform'
import AsyncState from '@/components/common/AsyncState.vue'
import MarkdownBlock from '@/components/common/MarkdownBlock.vue'
import PageHeader from '@/components/common/PageHeader.vue'
import Panel from '@/components/common/Panel.vue'
import ReadoutStrip from '@/components/common/ReadoutStrip.vue'
import type { ReadoutItem } from '@/components/common/readout'
import KnowledgeEvidenceTable from '@/components/knowledge/KnowledgeEvidenceTable.vue'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime } from '@/utils/datetime'

const auth = useAuthStore()
/** 上传/删除仅 admin/operator 可见；viewer 仍可检索与问答。 */
const canWrite = computed(() => auth.role === 'admin' || auth.role === 'operator')

const documents = ref<KnowledgeDocumentItem[]>([])
const loading = ref(true)
const error = ref<string | null>(null)

const query = ref('')
const searching = ref(false)
const searchError = ref<string | null>(null)
const searchResult = ref<KnowledgeSearchResponse | null>(null)
const lastQuery = ref('')

const asking = ref(false)
const askError = ref<string | null>(null)
const askResult = ref<KnowledgeAskResponse | null>(null)

const uploadFile = ref<File | null>(null)
const uploadTitle = ref('')
const uploading = ref(false)
const uploadError = ref<string | null>(null)
const uploadResult = ref<KnowledgeUploadOut | null>(null)
const uploadInput = ref<HTMLInputElement | null>(null)

const deletingId = ref<string | null>(null)
const deleteError = ref<string | null>(null)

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

const hits = computed(() => searchResult.value?.results ?? [])

async function runSearch(): Promise<void> {
  const text = query.value.trim()
  if (!text || searching.value) {
    return
  }
  searching.value = true
  searchError.value = null
  try {
    const result = await platformApiExtra.knowledgeSearch(text, 8)
    searchResult.value = result
    lastQuery.value = result.query
  } catch (cause) {
    searchResult.value = null
    searchError.value = errorToMessage(cause)
  } finally {
    searching.value = false
  }
}

async function runAsk(): Promise<void> {
  const text = query.value.trim()
  if (!text || asking.value) {
    return
  }
  asking.value = true
  askError.value = null
  try {
    askResult.value = await platformApiExtra.knowledgeAsk(text)
  } catch (cause) {
    askResult.value = null
    askError.value = errorToMessage(cause)
  } finally {
    asking.value = false
  }
}

function clearSearch(): void {
  query.value = ''
  searchResult.value = null
  searchError.value = null
  lastQuery.value = ''
  askResult.value = null
  askError.value = null
}

function handleFileChange(event: Event): void {
  const input = event.target as HTMLInputElement | null
  uploadFile.value = input?.files?.[0] ?? null
  uploadError.value = null
}

async function submitUpload(): Promise<void> {
  if (uploading.value || !canWrite.value) {
    return
  }
  if (!uploadFile.value) {
    uploadError.value = '请先选择要上传的文档文件'
    return
  }
  uploading.value = true
  uploadError.value = null
  uploadResult.value = null
  try {
    const result = await platformApiExtra.knowledgeUpload(
      uploadFile.value,
      uploadTitle.value.trim() || undefined,
    )
    uploadResult.value = result
    uploadFile.value = null
    uploadTitle.value = ''
    if (uploadInput.value) {
      uploadInput.value.value = ''
    }
    await load()
  } catch (cause) {
    uploadError.value = errorToMessage(cause)
  } finally {
    uploading.value = false
  }
}

async function removeDocument(docId: string): Promise<void> {
  if (deletingId.value || !canWrite.value) {
    return
  }
  deletingId.value = docId
  deleteError.value = null
  try {
    await platformApiExtra.knowledgeDelete(docId)
    await load()
  } catch (cause) {
    deleteError.value = errorToMessage(cause)
  } finally {
    deletingId.value = null
  }
}

const totalChunks = computed(() =>
  documents.value.reduce((sum, doc) => sum + (doc.chunk_count || 0), 0),
)

const readouts = computed<ReadoutItem[]>(() => {
  const result = searchResult.value
  const strategy = result?.strategy ?? '—'
  const embedding = result ? (result.embedding_model ?? '未配置') : '—'
  const reranker = result ? (result.reranker_model ?? '未配置') : '—'
  const degraded = result
    ? result.degraded.length > 0
      ? result.degraded.join('、')
      : '无'
    : '—'
  return [
    {
      label: '文档',
      value: String(documents.value.length),
      unit: '篇',
      note: '当前租户已入库文档数。',
      testid: 'knowledge-readout-documents',
    },
    {
      label: '分块',
      value: String(totalChunks.value),
      unit: '个',
      note: '按 400–600 字切分，检索以分块为单位。',
      testid: 'knowledge-readout-chunks',
    },
    {
      label: '检索策略',
      value: strategy,
      note: result?.note ?? '执行检索后显示后端返回的检索策略。',
      testid: 'knowledge-readout-strategy',
    },
    {
      label: '向量模型',
      value: embedding,
      note: result?.embedding_model
        ? '本次检索向量腿返回的 embedding 模型。'
        : result
          ? '响应未返回 embedding 模型。'
          : '执行检索后显示后端返回的 embedding 模型。',
      testid: 'knowledge-readout-embedding',
    },
    {
      label: '重排模型',
      value: reranker,
      note: result?.reranker_model
        ? '本次检索使用的 reranker 模型。'
        : result
          ? '响应未返回 reranker 模型。'
          : '执行检索后显示后端返回的 reranker 模型。',
      testid: 'knowledge-readout-reranker',
    },
    {
      label: '降级',
      value: degraded,
      note: '来自响应的 degraded 列表；为空表示未发生降级。',
      testid: 'knowledge-readout-degraded',
    },
  ]
})
</script>

<template>
  <section class="knowledge-page">
    <PageHeader
      title="知识库"
      description="文档入库后按语义单元切分，检索以分块为单位并返回各检索腿分数；问答仅依据召回片段回答并标注引用。"
    >
      <template #actions>
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <AsyncState :loading="loading" :error="error" @retry="load">
      <ReadoutStrip :items="readouts" data-test="knowledge-readouts" />

      <Panel
        v-if="canWrite"
        class="knowledge-page__upload"
        title="上传文档"
        note="支持纯文本类文档，单文件不超过 10MB；上传成功后自动刷新文档列表。"
      >
        <div class="knowledge-page__upload-row">
          <input
            ref="uploadInput"
            class="knowledge-page__file"
            type="file"
            data-test="knowledge-upload-input"
            @change="handleFileChange"
          />
          <el-input
            v-model="uploadTitle"
            placeholder="标题（可选，默认取文件名）"
            clearable
            data-test="knowledge-upload-title"
          />
          <el-button
            type="primary"
            :loading="uploading"
            :disabled="!uploadFile"
            data-test="knowledge-upload"
            @click="submitUpload"
          >
            上传
          </el-button>
        </div>
        <p v-if="uploadFile" class="knowledge-page__muted ep-num">
          已选择：{{ uploadFile.name }}
        </p>
        <el-alert
          v-if="uploadError"
          class="knowledge-page__alert"
          type="error"
          :closable="false"
          show-icon
          :title="uploadError"
        />
        <p
          v-if="uploadResult"
          class="knowledge-page__upload-result ep-num"
          data-test="knowledge-upload-result"
        >
          {{ uploadResult.duplicate ? '文档已存在' : '上传成功' }}：{{ uploadResult.title }}
          （{{ uploadResult.source }}，{{ uploadResult.chunk_count }} 个分块） ·
          embedding_available={{ uploadResult.embedding_available ? 'true' : 'false' }} ·
          embedding_model={{ uploadResult.embedding_model ?? '—' }}
        </p>
      </Panel>

      <Panel
        class="knowledge-page__search"
        title="检索与问答"
        note="输入问题后可按分块检索；表格展示 vector / fts / trigram / rrf / rerank 各腿分数与最终 score。"
      >
        <div class="knowledge-page__search-row">
          <el-input
            v-model="query"
            placeholder="例如：消防通道被占用该怎么处置"
            clearable
            data-test="knowledge-query"
            @keyup.enter="runSearch"
          />
          <el-button
            type="primary"
            :loading="searching"
            data-test="knowledge-search"
            @click="runSearch"
          >
            检索
          </el-button>
          <el-button
            :loading="asking"
            data-test="knowledge-ask"
            @click="runAsk"
          >
            问答
          </el-button>
          <el-button
            v-if="searchResult !== null || askResult !== null"
            text
            @click="clearSearch"
          >
            清除
          </el-button>
        </div>

        <el-alert
          v-if="searchError"
          class="knowledge-page__alert"
          type="error"
          :closable="false"
          show-icon
          :title="searchError"
        />

        <template v-if="searchResult !== null">
          <p class="knowledge-page__summary ep-num">
            「{{ lastQuery }}」命中 {{ hits.length }} 个分块
            <span v-if="searchResult.total_candidates !== undefined">
              · 候选 {{ searchResult.total_candidates }} 条
            </span>
            <span v-if="searchResult.strategy"> · 策略 {{ searchResult.strategy }}</span>
          </p>
          <el-alert
            v-if="searchResult.empty_reason"
            class="knowledge-page__alert"
            type="info"
            :closable="false"
            show-icon
            :title="`空结果原因：${searchResult.empty_reason}`"
          />
          <el-alert
            v-if="searchResult.degraded.length > 0"
            class="knowledge-page__alert"
            type="warning"
            :closable="false"
            show-icon
            :title="`检索降级：${searchResult.degraded.join('、')}`"
          />
          <p v-if="searchResult.note" class="knowledge-page__note">
            {{ searchResult.note }}
          </p>
          <KnowledgeEvidenceTable
            class="knowledge-page__evidence"
            :hits="hits"
            :empty-text="
              searchResult.empty_reason === 'knowledge_base_empty'
                ? '知识库还没有文档，请先上传资料。'
                : '没有匹配的分块，换个说法或减少关键词可能命中。'
            "
          />
        </template>

        <el-alert
          v-if="askError"
          class="knowledge-page__alert"
          type="error"
          :closable="false"
          show-icon
          :title="askError"
        />

        <div v-if="askResult !== null" class="knowledge-page__answer" data-test="knowledge-answer">
          <div class="knowledge-page__answer-head">
            <h4 class="knowledge-page__answer-title">回答</h4>
            <span class="knowledge-page__muted ep-num">
              {{ askResult.provider ?? '—' }} · {{ askResult.model_name ?? '—' }}
            </span>
          </div>
          <MarkdownBlock :content="askResult.answer" />
          <el-alert
            v-if="askResult.degraded.length > 0"
            class="knowledge-page__alert"
            type="warning"
            :closable="false"
            show-icon
            :title="`检索降级：${askResult.degraded.join('、')}`"
          />
          <p v-if="askResult.note" class="knowledge-page__note">{{ askResult.note }}</p>
          <h5 class="knowledge-page__citations-title ep-num">
            引用片段（{{ askResult.citations.length }}）
          </h5>
          <KnowledgeEvidenceTable
            :hits="askResult.citations"
            empty-text="本次回答没有引用片段。"
          />
        </div>
      </Panel>

      <Panel dense class="knowledge-page__docs" title="文档列表" note="展示来源文件名、分块数与入库时间。">
        <el-alert
          v-if="deleteError"
          class="knowledge-page__alert"
          type="error"
          :closable="false"
          show-icon
          :title="deleteError"
        />
        <p v-if="documents.length === 0" class="knowledge-page__empty">知识库还没有文档</p>
        <el-table v-else :data="documents" row-key="doc_id" size="small" data-test="knowledge-table">
          <el-table-column label="标题" min-width="220">
            <template #default="{ row }">
              <span class="knowledge-page__doc-title">{{ row.title ?? '未命名文档' }}</span>
            </template>
          </el-table-column>
          <el-table-column label="来源文件" min-width="180">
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
          <el-table-column v-if="canWrite" label="操作" width="90">
            <template #default="{ row }">
              <el-button
                type="danger"
                link
                size="small"
                :loading="deletingId === row.doc_id"
                data-test="knowledge-delete"
                @click="removeDocument(row.doc_id)"
              >
                删除
              </el-button>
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

.knowledge-page__upload,
.knowledge-page__search {
  margin-top: var(--ep-space-3);
}

.knowledge-page__upload-row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--ep-space-2);
}

.knowledge-page__file {
  color: var(--ep-ink-2);
  font-size: var(--ep-text-xs);
}

.knowledge-page__upload-result {
  margin: var(--ep-space-2) 0 0;
  color: var(--ep-ink-2);
  font-size: var(--ep-text-xs);
}

.knowledge-page__search-row {
  display: flex;
  flex-wrap: wrap;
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

.knowledge-page__note {
  margin: var(--ep-space-2) 0 0;
  color: var(--ep-ink-3);
  font-size: var(--ep-text-xs);
}

.knowledge-page__evidence {
  margin-top: var(--ep-space-3);
}

.knowledge-page__answer {
  margin-top: var(--ep-space-4);
  padding-top: var(--ep-space-3);
  border-top: 1px solid var(--ep-rule);
}

.knowledge-page__answer-head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--ep-space-2);
}

.knowledge-page__answer-title {
  margin: 0 0 var(--ep-space-2);
  color: var(--ep-ink);
  font-size: var(--ep-text-md);
  font-weight: 600;
}

.knowledge-page__citations-title {
  margin: var(--ep-space-4) 0 var(--ep-space-2);
  color: var(--ep-ink-2);
  font-size: var(--ep-text-sm);
  font-weight: 500;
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
