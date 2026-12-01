/**
 * 事件快照 URL 池：鉴权 Blob → objectURL，缓存、限流、回收。
 *
 * 关键节点：
 * 1. 快照接口需要 JWT，不能把接口地址直接交给 <img>；
 * 2. 同一 id 只请求一次，失败不自动重试，避免列表滚动造成请求风暴；
 * 3. 作用域销毁（组件卸载）时统一 revoke，避免内存泄漏。
 */

import { onScopeDispose, reactive } from 'vue'

import { getEventSnapshot } from '@/api/events'
import { ApiError } from '@/api/http'

export type SnapshotState =
  | 'idle'
  | 'loading'
  | 'ready'
  | 'missing'
  | 'forbidden'
  | 'error'

export interface EventSnapshots {
  url: (id: number) => string | null
  state: (id: number) => SnapshotState
  ensure: (id: number, enabled: boolean) => void
  reset: () => void
}

const MAX_CONCURRENT = 3
/** 失败态不重试：这些状态再次 ensure 直接返回。 */
const SETTLED = new Set<SnapshotState>(['ready', 'missing', 'forbidden', 'error'])

export function useEventSnapshots(maxConcurrent = MAX_CONCURRENT): EventSnapshots {
  const urls = new Map<number, string>()
  const states = reactive(new Map<number, SnapshotState>())
  const queue: number[] = []
  const pending = new Set<number>()
  let active = 0
  /**
   * 代际计数：reset（含作用域销毁）后自增。
   * 在途请求完成时若代际不匹配，说明其成果已被清理，必须丢弃，
   * 否则会在清理之后创建无人回收的 objectURL，或写入过期状态。
   */
  let generation = 0

  function url(id: number): string | null {
    return urls.get(id) ?? null
  }

  function state(id: number): SnapshotState {
    return states.get(id) ?? 'idle'
  }

  function markError(id: number, cause: unknown): void {
    if (cause instanceof ApiError && cause.status === 404) {
      states.set(id, 'missing')
      return
    }
    if (cause instanceof ApiError && cause.status === 403) {
      states.set(id, 'forbidden')
      return
    }
    states.set(id, 'error')
  }

  function pump(): void {
    while (active < maxConcurrent && queue.length > 0) {
      const id = queue.shift()!
      // reset 之后可能残留同一 id 的重复队列项，已终态的直接丢弃。
      if (SETTLED.has(state(id))) {
        continue
      }
      active += 1
      const gen = generation
      getEventSnapshot(id)
        .then((blob) => {
          // 先创建再校验代际：过期成果必须立即回收，不能留下悬空 URL。
          const objectUrl = URL.createObjectURL(blob)
          if (gen !== generation) {
            URL.revokeObjectURL(objectUrl)
            return
          }
          urls.set(id, objectUrl)
          states.set(id, 'ready')
        })
        .catch((cause: unknown) => {
          if (gen !== generation) {
            return
          }
          markError(id, cause)
        })
        .finally(() => {
          active -= 1
          // 过期请求的 id 可能已被新一代重新登记，不能误删。
          if (gen === generation) {
            pending.delete(id)
          }
          pump()
        })
    }
  }

  function ensure(id: number, enabled: boolean): void {
    if (!enabled || !Number.isFinite(id) || id <= 0) {
      return
    }
    if (SETTLED.has(state(id)) || states.get(id) === 'loading' || pending.has(id)) {
      return
    }
    pending.add(id)
    states.set(id, 'loading')
    queue.push(id)
    pump()
  }

  function reset(): void {
    // 先推进代际，使所有在途请求的成果都判定为过期。
    generation += 1
    for (const value of urls.values()) {
      URL.revokeObjectURL(value)
    }
    urls.clear()
    states.clear()
    queue.length = 0
    pending.clear()
  }

  onScopeDispose(reset)

  return { url, state, ensure, reset }
}
