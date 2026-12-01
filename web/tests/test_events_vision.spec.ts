import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createMemoryHistory, createRouter } from 'vue-router'

vi.mock('@/api/platform', () => ({
  platformApiExtra: { events: vi.fn() },
}))

vi.mock('@/api/events', () => ({
  getEventSnapshot: vi.fn(),
}))

import { getEventSnapshot } from '@/api/events'
import { ApiError } from '@/api/http'
import { platformApiExtra } from '@/api/platform'
import Events from '@/views/Events.vue'

enableAutoUnmount(afterEach)

const EVENT = {
  id: 9,
  node_id: null,
  device_id: null,
  event_type: 'vision.detection',
  severity: 'medium',
  occurred_at: '2026-12-01T00:00:00+00:00',
  received_at: null,
  confidence: 0.9,
  track_id: null,
  snapshot_path: 'jobs/u1/evidence/frame-00000138.jpg',
  has_snapshot: true,
  bbox: null,
  model_version: null,
  payload: { source: 'video_upload', task_uid: 'u1', frame_id: 138, timestamp_ms: 5520 },
  dedup_key: 'k1',
  status: 'new',
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(platformApiExtra.events).mockResolvedValue({ items: [EVENT], total: 1 } as never)
  vi.mocked(getEventSnapshot).mockResolvedValue(new Blob(['x']))
  vi.stubGlobal('URL', {
    createObjectURL: vi.fn(() => 'blob:snap'),
    revokeObjectURL: vi.fn(),
  })
})

afterEach(() => vi.unstubAllGlobals())

async function mountEvents() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/events', name: 'events', component: Events },
      { path: '/vision/records/:taskUid', name: 'vision-task-detail', component: { template: '<div/>' } },
      { path: '/:pathMatch(.*)*', component: { template: '<div/>' } },
    ],
  })
  await router.push('/events')
  await router.isReady()
  const wrapper = mount(Events, { attachTo: document.body, global: { plugins: [ElementPlus, router] } })
  await flushPromises()
  return { wrapper, router }
}

describe('事件中心视觉接入', () => {
  it('抽屉显示快照并提供视觉任务跳转', async () => {
    const { wrapper, router } = await mountEvents()
    await wrapper.find('[data-test="events-table"] tbody tr').trigger('click')
    await flushPromises()

    expect(wrapper.find('img[alt="事件快照"]').exists()).toBe(true)
    const jump = wrapper.find('[data-test="view-vision-task"]')
    expect(jump.exists()).toBe(true)
    await jump.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe(
      '/vision/records/u1?frame=138&t=5520',
    )
  })

  it('非上传事件不显示跳转', async () => {
    vi.mocked(platformApiExtra.events).mockResolvedValue({
      items: [{ ...EVENT, payload: { source: 'mqtt' } }],
      total: 1,
    } as never)
    const { wrapper } = await mountEvents()
    await wrapper.find('[data-test="events-table"] tbody tr').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="view-vision-task"]').exists()).toBe(false)
  })

  it('快照 404 显示已清理', async () => {
    vi.mocked(getEventSnapshot).mockRejectedValueOnce(
      new ApiError(404, 404, '快照不存在'),
    )
    const { wrapper } = await mountEvents()
    await wrapper.find('[data-test="events-table"] tbody tr').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('快照已清理')
  })

  it('快照请求失败显示加载失败而不是加载中', async () => {
    vi.mocked(getEventSnapshot).mockRejectedValueOnce(new Error('boom'))
    const { wrapper } = await mountEvents()
    await wrapper.find('[data-test="events-table"] tbody tr').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('快照加载失败')
    expect(wrapper.text()).not.toContain('快照加载中')
  })

  it('无快照时不显示快照路径文本', async () => {
    vi.mocked(platformApiExtra.events).mockResolvedValue({
      items: [{ ...EVENT, has_snapshot: false }],
      total: 1,
    } as never)
    const { wrapper } = await mountEvents()
    await wrapper.find('[data-test="events-table"] tbody tr').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('无快照')
    expect(wrapper.text()).not.toContain('jobs/u1/evidence/frame-00000138.jpg')
  })

  it('缺 frame/t 时只带 task_uid', async () => {
    vi.mocked(platformApiExtra.events).mockResolvedValue({
      items: [
        {
          ...EVENT,
          payload: { source: 'video_upload', task_uid: 'u1' },
        },
      ],
      total: 1,
    } as never)
    const { wrapper, router } = await mountEvents()
    await wrapper.find('[data-test="events-table"] tbody tr').trigger('click')
    await flushPromises()
    await wrapper.find('[data-test="view-vision-task"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe('/vision/records/u1')
  })

  it('抽屉未打开时不请求快照', async () => {
    await mountEvents()
    expect(getEventSnapshot).not.toHaveBeenCalled()
  })
})
