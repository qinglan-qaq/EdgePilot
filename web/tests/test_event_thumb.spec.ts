import { describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'

import EventThumb from '@/components/vision/EventThumb.vue'
import type { EventSnapshots, SnapshotState } from '@/composables/useEventSnapshots'

function makeSnapshots(overrides: Partial<EventSnapshots> = {}): EventSnapshots {
  return {
    url: vi.fn(() => null),
    state: vi.fn((_: number): SnapshotState => 'idle'),
    ensure: vi.fn(),
    reset: vi.fn(),
    ...overrides,
  }
}

describe('EventThumb', () => {
  it('无快照不发请求，显示明确文案', () => {
    const snapshots = makeSnapshots()
    const wrapper = mount(EventThumb, {
      props: { eventId: 1, hasSnapshot: false, snapshots },
    })
    expect(snapshots.ensure).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('无快照')
  })

  it('ready 时渲染 blob 图片', () => {
    const snapshots = makeSnapshots({
      state: vi.fn((_: number) => 'ready' as const),
      url: vi.fn(() => 'blob:thumb'),
    })
    const wrapper = mount(EventThumb, {
      props: { eventId: 2, hasSnapshot: true, snapshots },
    })
    const img = wrapper.find('img')
    expect(img.attributes('src')).toBe('blob:thumb')
    expect(img.attributes('alt')).toBe('事件快照')
  })

  it.each([
    ['missing', '已清理'],
    ['forbidden', '无权限'],
    ['error', '加载失败'],
  ])('%s 显示降级文案', (state, text) => {
    const snapshots = makeSnapshots({ state: vi.fn(() => state as never) })
    const wrapper = mount(EventThumb, {
      props: { eventId: 3, hasSnapshot: true, snapshots },
    })
    expect(wrapper.text()).toContain(text)
  })

  it('无 IntersectionObserver 时立即请求', () => {
    const snapshots = makeSnapshots()
    const original = globalThis.IntersectionObserver
    // jsdom 默认没有 IntersectionObserver；显式删掉避免环境差异。
    // @ts-expect-error 测试环境允许删除
    delete globalThis.IntersectionObserver
    mount(EventThumb, {
      props: { eventId: 4, hasSnapshot: true, snapshots },
    })
    expect(snapshots.ensure).toHaveBeenCalledWith(4, true)
    globalThis.IntersectionObserver = original
  })
})
