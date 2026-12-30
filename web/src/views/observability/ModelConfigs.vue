<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'

import {
  createModel,
  listModels,
  testModel,
  updateModel,
  type ModelConfigItem,
  type ModelConfigPayload,
} from '@/api/models'
import AsyncState from '@/components/common/AsyncState.vue'
import PageHeader from '@/components/common/PageHeader.vue'
import Panel from '@/components/common/Panel.vue'

interface ModelFormState {
  name: string
  model_type: string
  provider: string
  model_name: string
  base_url: string
  api_key: string
}

const DEFAULT_FORM: ModelFormState = {
  name: '',
  model_type: 'llm',
  provider: 'deepseek',
  model_name: 'deepseek-flash',
  base_url: 'https://api.deepseek.com',
  api_key: '',
}

const items = ref<ModelConfigItem[]>([])
const loading = ref(false)
const error = ref<string | null>(null)
const notice = ref<string | null>(null)
const testingId = ref<number | null>(null)
const testResults = reactive<Record<number, string>>({})

const dialogVisible = ref(false)
const saving = ref(false)
const formError = ref<string | null>(null)
const editingId = ref<number | null>(null)
const form = reactive<ModelFormState>({ ...DEFAULT_FORM })

function errorMessage(err: unknown): string {
  if (err instanceof Error && err.message) {
    return err.message
  }
  return '操作失败，请稍后重试'
}

async function load(): Promise<void> {
  loading.value = true
  error.value = null
  try {
    const result = await listModels()
    items.value = result.items ?? []
  } catch (err) {
    error.value = errorMessage(err)
  } finally {
    loading.value = false
  }
}

function openCreate(): void {
  editingId.value = null
  formError.value = null
  Object.assign(form, DEFAULT_FORM)
  dialogVisible.value = true
}

function openEdit(row: ModelConfigItem): void {
  editingId.value = row.id
  formError.value = null
  Object.assign(form, {
    name: row.name,
    model_type: row.model_type || 'llm',
    provider: row.provider || 'deepseek',
    model_name: row.model_name,
    base_url: row.base_url ?? '',
    api_key: '',
  })
  dialogVisible.value = true
}

async function submit(): Promise<void> {
  if (!form.name.trim() || !form.model_name.trim() || !form.provider.trim()) {
    formError.value = '请填写名称、provider 和 model_name'
    return
  }
  saving.value = true
  formError.value = null
  const payload: ModelConfigPayload = {
    name: form.name.trim(),
    model_type: form.model_type || 'llm',
    provider: form.provider.trim(),
    model_name: form.model_name.trim(),
    base_url: form.base_url.trim() || undefined,
    params: { thinking: { type: 'disabled' } },
  }
  if (form.api_key.trim()) {
    payload.api_key = form.api_key.trim()
  }

  try {
    if (editingId.value === null) {
      await createModel(payload)
      notice.value = '模型配置已创建'
    } else {
      const editing = items.value.find((item) => item.id === editingId.value)
      await updateModel(editingId.value, {
        ...payload,
        params: editing?.params ?? payload.params,
      })
      notice.value = '模型配置已更新'
    }
    dialogVisible.value = false
    await load()
  } catch (err) {
    formError.value = errorMessage(err)
  } finally {
    saving.value = false
  }
}

async function runTest(row: ModelConfigItem): Promise<void> {
  testingId.value = row.id
  notice.value = null
  try {
    const result = await testModel(row.id)
    if (result.ok) {
      testResults[row.id] = `连接成功（${result.latency_ms} ms）`
    } else {
      testResults[row.id] = `连接失败：${result.error_code ?? 'UNKNOWN'}`
    }
  } catch (err) {
    const code =
      err instanceof Error && err.message
        ? err.message
        : (err as { error_code?: string } | undefined)?.error_code ?? 'UNKNOWN'
    testResults[row.id] = `连接失败：${code}`
  } finally {
    testingId.value = null
  }
}

onMounted(() => {
  void load()
})
</script>

<template>
  <section class="model-configs">
    <PageHeader
      title="模型配置"
      description="管理可用的模型连接配置、API Key 状态，并直接测试真实连接。"
    >
      <template #actions>
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
        <el-button size="small" type="primary" data-test="model-create" @click="openCreate">
          新增模型
        </el-button>
      </template>
    </PageHeader>

    <el-alert
      v-if="notice"
      class="model-configs__notice"
      :title="notice"
      type="success"
      :closable="false"
      show-icon
    />

    <AsyncState
      :loading="loading"
      :error="error"
      :empty="items.length === 0"
      @retry="load"
    >
      <template #empty>
        <el-empty description="尚未配置模型">
          <el-button type="primary" @click="openCreate">新增模型</el-button>
        </el-empty>
      </template>

      <Panel dense>
        <el-table :data="items" row-key="id" size="small" data-test="model-configs-table">
          <el-table-column prop="name" label="名称" min-width="140" />
          <el-table-column prop="provider" label="provider" min-width="110" />
          <el-table-column prop="model_name" label="model_name" min-width="150" />
          <el-table-column label="base_url" min-width="200">
            <template #default="{ row }">{{ row.base_url || '默认' }}</template>
          </el-table-column>
          <el-table-column label="Key 状态" width="120">
            <template #default="{ row }">
              <el-tag
                size="small"
                :type="row.has_api_key ? 'success' : 'info'"
                data-test="model-key-state"
              >
                {{ row.has_api_key ? '已配置 Key' : '未配置 Key' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="测试结果" min-width="180">
            <template #default="{ row }">
              <span :data-test="`model-test-result-${row.id}`">
                {{ testResults[row.id] ?? '—' }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="180" fixed="right">
            <template #default="{ row }">
              <el-button size="small" @click="openEdit(row as ModelConfigItem)">编辑</el-button>
              <el-button
                size="small"
                type="primary"
                plain
                :loading="testingId === row.id"
                :data-test="`model-test-${row.id}`"
                @click="runTest(row as ModelConfigItem)"
              >
                测试连接
              </el-button>
            </template>
          </el-table-column>
        </el-table>
      </Panel>
    </AsyncState>

    <el-dialog
      v-model="dialogVisible"
      :title="editingId === null ? '新增模型配置' : '编辑模型配置'"
      width="520px"
      destroy-on-close
    >
      <el-form label-width="96px" size="small" @submit.prevent="submit">
        <el-form-item label="名称" required>
          <el-input v-model="form.name" data-test="model-form-name" />
        </el-form-item>
        <el-form-item label="model_type" required>
          <el-select v-model="form.model_type" style="width: 100%">
            <el-option label="llm" value="llm" />
            <el-option label="embedding" value="embedding" />
            <el-option label="rerank" value="rerank" />
          </el-select>
        </el-form-item>
        <el-form-item label="provider" required>
          <el-input v-model="form.provider" />
        </el-form-item>
        <el-form-item label="model_name" required>
          <el-input v-model="form.model_name" />
        </el-form-item>
        <el-form-item label="base_url">
          <el-input v-model="form.base_url" />
        </el-form-item>
        <el-form-item label="api_key">
          <el-input
            v-model="form.api_key"
            type="password"
            show-password
            :placeholder="editingId === null ? '请输入 API Key' : '留空表示不修改'"
          />
        </el-form-item>
        <el-alert
          v-if="formError"
          :title="formError"
          type="error"
          :closable="false"
          show-icon
        />
      </el-form>

      <template #footer>
        <el-button size="small" @click="dialogVisible = false">取消</el-button>
        <el-button
          size="small"
          type="primary"
          :loading="saving"
          data-test="model-form-submit"
          @click="submit"
        >
          保存
        </el-button>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.model-configs {
  width: 100%;
}

.model-configs__notice {
  margin-bottom: var(--ep-space-3);
}
</style>
