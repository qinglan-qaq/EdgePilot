import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { effectScope } from 'vue'

vi.mock('@/api/events', () => ({
  getEventSnapshot: vi.fn(),
}))

import { ApiError } from '@/api/http'
import { getEventSnapshot } from '@/api/events'
import { useEventSnapshots } from '@/composables/useEventSnapshots'

const created: string[] = []
const revoked: string[] = []

beforeEach(() => {
  vi.clearAllMocks()
  created.length = 0
  revoked.length = 0
  vi.stubGlobal('URL', {
    createObjectURL: vi.fn(() => {
      const url = `blob:${created.length + 1}`
      created.push(url)
      return url
    }),
    revokeObjectURL: vi.fn((url: string) => revoked.push(url)),
  })
})

afterEach(() => {
  vi.unstubAllGlobals()
})

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

describe('useEventSnapshots', () => {
  it('成功缓存 URL，并在作用域销毁时回收', async () => {
    vi.mocked(getEventSnapshot).mockResolvedValue(new Blob(['x']))
    const scope = effectScope()
    const snapshots = scope.run(() => useEventSnapshots())!

    snapshots.ensure(1, true)
    await vi.waitFor(() => expect(snapshots.state(1)).toBe('ready'))
    expect(snapshots.url(1)).toBe('blob:1')

    snapshots.ensure(1, true)
    expect(getEventSnapshot).toHaveBeenCalledTimes(1)

    scope.stop()
    expect(revoked).toEqual(['blob:1'])
  })

  it('404 保留为 missing，500 为 error，不重试', async () => {
    vi.mocked(getEventSnapshot)
      .mockRejectedValueOnce(new ApiError(404, 404, '快照不存在'))
      .mockRejectedValueOnce(new ApiError(500, 500, 'boom'))
    const scope = effectScope()
    const snapshots = scope.run(() => useEventSnapshots())!

    snapshots.ensure(2, true)
    snapshots.ensure(3, true)
    await vi.waitFor(() => {
      expect(snapshots.state(2)).toBe('missing')
      expect(snapshots.state(3)).toBe('error')
    })
    snapshots.ensure(2, true)
    expect(getEventSnapshot).toHaveBeenCalledTimes(2)
    scope.stop()
  })

  it('并发不超过 3', async () => {
    const gates = [deferred<Blob>(), deferred<Blob>(), deferred<Blob>(), deferred<Blob>()]
    let call = 0
    vi.mocked(getEventSnapshot).mockImplementation(() => gates[call++].promise)
    const scope = effectScope()
    const snapshots = scope.run(() => useEventSnapshots())!

    for (const id of [10, 11, 12, 13]) {
      snapshots.ensure(id, true)
    }
    expect(getEventSnapshot).toHaveBeenCalledTimes(3)

    gates[0].resolve(new Blob(['a']))
    await vi.waitFor(() => expect(getEventSnapshot).toHaveBeenCalledTimes(4))
    gates[1].resolve(new Blob(['b']))
    gates[2].resolve(new Blob(['c']))
    gates[3].resolve(new Blob(['d']))
    await vi.waitFor(() => expect(snapshots.state(13)).toBe('ready'))
    scope.stop()
  })

  it('403 记为 forbidden；enabled=false 不发请求', async () => {
    vi.mocked(getEventSnapshot).mockRejectedValueOnce(
      new ApiError(403, 403, 'forbidden'),
    )
    const scope = effectScope()
    const snapshots = scope.run(() => useEventSnapshots())!

    snapshots.ensure(20, false)
    expect(getEventSnapshot).not.toHaveBeenCalled()

    snapshots.ensure(21, true)
    await vi.waitFor(() => expect(snapshots.state(21)).toBe('forbidden'))
    scope.stop()
  })

  it('reset 清空缓存并允许重新加载', async () => {
    vi.mocked(getEventSnapshot).mockResolvedValue(new Blob(['x']))
    const scope = effectScope()
    const snapshots = scope.run(() => useEventSnapshots())!

    snapshots.ensure(30, true)
    await vi.waitFor(() => expect(snapshots.state(30)).toBe('ready'))
    snapshots.reset()
    expect(snapshots.state(30)).toBe('idle')
    expect(snapshots.url(30)).toBeNull()

    snapshots.ensure(30, true)
    await vi.waitFor(() => expect(snapshots.state(30)).toBe('ready'))
    expect(getEventSnapshot).toHaveBeenCalledTimes(2)
    scope.stop()
  })

  it('乱序完成时 URL 仍按 id 归位', async () => {
    const first = deferred<Blob>()
    const second = deferred<Blob>()
    vi.mocked(getEventSnapshot)
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise)
    const scope = effectScope()
    const snapshots = scope.run(() => useEventSnapshots())!

    snapshots.ensure(40, true)
    snapshots.ensure(41, true)
    second.resolve(new Blob(['b']))
    await vi.waitFor(() => expect(snapshots.state(41)).toBe('ready'))
    first.resolve(new Blob(['a']))
    await vi.waitFor(() => expect(snapshots.state(40)).toBe('ready'))

    expect(snapshots.url(40)).not.toBe(snapshots.url(41))
    scope.stop()
  })

  it('dispose 时在途响应不会泄漏 objectURL', async () => {
    const gate = deferred<Blob>()
    vi.mocked(getEventSnapshot).mockReturnValueOnce(gate.promise)
    const scope = effectScope()
    const snapshots = scope.run(() => useEventSnapshots())!

    snapshots.ensure(50, true)
    scope.stop()
    gate.resolve(new Blob(['x']))

    // 先等在途响应完成（创建了 objectURL），再断言其已被回收。
    // 若直接 waitFor(revoked === created)，首轮同步检查时两者都为空会假通过。
    await vi.waitFor(() => expect(created).toHaveLength(1))
    expect(revoked).toEqual(created)
  })
})
