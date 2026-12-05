import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/api/http', () => ({
  api: {
    get: vi.fn(),
    post: vi.fn(),
  },
}))

import { api } from '@/api/http'
import {
  getHarnessDiff,
  getHarnessRun,
  getHarnessTrace,
  listHarnessCheckpoints,
  replayHarnessRun,
  rollbackHarnessCheckpoint,
} from '@/api/harness'

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(api.get).mockResolvedValue({} as never)
  vi.mocked(api.post).mockResolvedValue({} as never)
})

function firstGet() {
  return vi.mocked(api.get).mock.calls[0]
}

function firstPost() {
  return vi.mocked(api.post).mock.calls[0]
}

describe('Harness API 路由映射', () => {
  it('GET 运行、Trace、Diff 与 checkpoint 均使用编码后的路径和参数', async () => {
    await getHarnessRun('hr/1 a')
    expect(firstGet()).toEqual(['/harness/runs/hr%2F1%20a'])
    vi.mocked(api.get).mockClear()

    await getHarnessTrace('hr/1 a')
    expect(firstGet()).toEqual(['/harness/runs/hr%2F1%20a/trace'])
    vi.mocked(api.get).mockClear()

    await getHarnessDiff('hr/1 a', 'from hash', 'to/hash')
    expect(firstGet()).toEqual([
      '/harness/runs/hr%2F1%20a/workspace/diff',
      { params: { from_hash: 'from hash', to_hash: 'to/hash' } },
    ])
    vi.mocked(api.get).mockClear()

    await listHarnessCheckpoints('ws/1 a')
    expect(firstGet()).toEqual(['/harness/workspaces/ws%2F1%20a/checkpoints'])
  })

  it('回滚使用编码后的 workspace 路径并只发送 step_id', async () => {
    await rollbackHarnessCheckpoint('ws/1 a', 'cp/1')

    expect(firstPost()).toEqual([
      '/harness/workspaces/ws%2F1%20a/rollback',
      { step_id: 'cp/1' },
    ])
  })

  it('回放发送 mode 与默认 recorded llm_mode，也支持显式 live', async () => {
    await replayHarnessRun('hr/1 a', 'SANDBOX_LIVE')
    expect(firstPost()).toEqual([
      '/harness/runs/hr%2F1%20a/replay',
      { mode: 'SANDBOX_LIVE', llm_mode: 'recorded' },
    ])

    vi.mocked(api.post).mockClear()
    await replayHarnessRun('hr/1 a', 'DETERMINISTIC_MOCK', 'live')
    expect(firstPost()).toEqual([
      '/harness/runs/hr%2F1%20a/replay',
      { mode: 'DETERMINISTIC_MOCK', llm_mode: 'live' },
    ])
  })
})
