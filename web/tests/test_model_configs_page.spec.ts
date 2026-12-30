import { mount, flushPromises } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import ModelConfigs from '@/views/observability/ModelConfigs.vue'

const { listModels, createModel, testModel } = vi.hoisted(() => ({
  listModels: vi.fn(),
  createModel: vi.fn(),
  testModel: vi.fn(),
}))
vi.mock('@/api/models', () => ({ listModels, createModel, testModel }))

describe('ModelConfigs', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    listModels.mockResolvedValue({ items: [{ id: 1, name: 'deepseek-demo', provider: 'deepseek', model_name: 'deepseek-flash', base_url: 'https://api.deepseek.com', has_api_key: true }], total: 1, page: 1, size: 20 })
    createModel.mockResolvedValue({ id: 2, name: 'new' })
    testModel.mockResolvedValue({ ok: true, latency_ms: 20 })
    vi.clearAllMocks()
  })

  it('shows has_api_key state and test result', async () => {
    const wrapper = mount(ModelConfigs, { global: { plugins: [ElementPlus] } })
    await flushPromises()
    expect(wrapper.text()).toContain('deepseek-demo')
    expect(wrapper.text()).toContain('已配置 Key')
    await wrapper.get('[data-test="model-test-1"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('连接成功')
  })
})
