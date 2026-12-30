import { mount, flushPromises } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import Knowledge from '@/views/Knowledge.vue'

const {
  knowledgeDocuments,
  knowledgeSearch,
  knowledgeAsk,
  knowledgeUpload,
  knowledgeDelete,
} = vi.hoisted(() => ({
  knowledgeDocuments: vi.fn(),
  knowledgeSearch: vi.fn(),
  knowledgeAsk: vi.fn(),
  knowledgeUpload: vi.fn(),
  knowledgeDelete: vi.fn(),
}))
vi.mock('@/api/platform', () => ({
  platformApiExtra: {
    knowledgeDocuments,
    knowledgeSearch,
    knowledgeAsk,
    knowledgeUpload,
    knowledgeDelete,
  },
}))

describe('Knowledge page', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    knowledgeDocuments.mockResolvedValue({ items: [], total: 0, page: 1, size: 100 })
    knowledgeSearch.mockResolvedValue({
      query: '巡检',
      results: [{ chunk_id: 1, doc_id: 'd1', title: '设备巡检手册', source: 'manual.md', chunk_no: 1, snippet: '巡检要点', score: 0.8, scores: { vector: 0.7, fts: 0.3, trigram: 0.2, rrf: 0.04, rerank: 0.8 } }],
      degraded: [],
    })
    knowledgeAsk.mockResolvedValue({
      query: '巡检',
      answer: '应按照手册执行 [1]',
      citations: [{ chunk_id: 1, doc_id: 'd1', title: '设备巡检手册', source: 'manual.md', chunk_no: 1, snippet: '巡检要点', score: 0.8, scores: { vector: 0.7, fts: 0.3, trigram: 0.2, rrf: 0.04, rerank: 0.8 } }],
      results: [],
      degraded: [],
    })
  })

  it('renders all score columns, ask answer and citations', async () => {
    const wrapper = mount(Knowledge, { global: { plugins: [ElementPlus] } })
    await flushPromises()
    await wrapper.get('[data-test="knowledge-query"]').setValue('巡检')
    await wrapper.get('[data-test="knowledge-search"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('0.7')
    expect(wrapper.text()).toContain('0.3')
    expect(wrapper.text()).toContain('0.8')
    await wrapper.get('[data-test="knowledge-ask"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('应按照手册执行 [1]')
  })
})
