import { mount, flushPromises } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import Agents from '@/views/Agents.vue'

const { agents, testAgent } = vi.hoisted(() => ({
  agents: vi.fn(),
  testAgent: vi.fn(),
}))
vi.mock('@/api/platform', () => ({
  platformApi: { agents },
  platformApiExtra: { testAgent },
}))

describe('Agents knowledge panel', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    agents.mockResolvedValue({ items: [{ id: 7, name: 'knowledge-qa', agent_type: 'knowledge', status: 'active', current_version: 0, config: {} }], total: 1, page: 1, size: 100 })
    testAgent.mockResolvedValue({
      agent_id: 7,
      status: 'succeeded',
      output: { answer: '应按手册处理 [1]', citations: [] },
      tool_calls: [{ tool: 'search_knowledge_base', status: 'success', arguments: { query: '巡检', top_k: 5 } }],
      retrieval: { results: [{ chunk_id: 1, doc_id: 'd1', title: '设备巡检手册', source: 'manual.md', chunk_no: 1, snippet: '巡检要点', score: 0.8, scores: { vector: 0.7, fts: 0.3, trigram: 0.2, rrf: 0.04, rerank: 0.8 } }], degraded: [] },
    })
  })

  it('runs a knowledge agent and shows tool call and evidence', async () => {
    const wrapper = mount(Agents, { global: { plugins: [ElementPlus] } })
    await flushPromises()
    await wrapper.get('[data-test="agent-query-7"]').setValue('巡检怎么做')
    await wrapper.get('[data-test="agent-test-7"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('应按手册处理 [1]')
    expect(wrapper.text()).toContain('search_knowledge_base')
    expect(wrapper.text()).toContain('0.7')
  })
})
