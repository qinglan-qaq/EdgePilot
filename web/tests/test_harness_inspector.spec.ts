import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import { reactive } from 'vue'

import type { UserRole } from '../src/api/http'
import type {
  HarnessCheckpointList,
  HarnessDiff,
  HarnessRun,
  HarnessSpan,
  HarnessTrace,
  ReplayResult,
} from '../src/api/harness'

const authState = vi.hoisted(() => ({
  role: 'operator' as UserRole,
}))

const routeState = vi.hoisted(() => ({
  params: { id: 'hr-1' } as Record<string, unknown>,
}))

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => authState,
}))

vi.mock('vue-router', () => ({
  useRoute: () => routeState,
}))

vi.mock('@/api/harness', () => ({
  getHarnessRun: vi.fn(),
  getHarnessTrace: vi.fn(),
  getHarnessDiff: vi.fn(),
  listHarnessCheckpoints: vi.fn(),
  rollbackHarnessCheckpoint: vi.fn(),
  replayHarnessRun: vi.fn(),
}))

import {
  getHarnessDiff,
  getHarnessRun,
  getHarnessTrace,
  listHarnessCheckpoints,
  replayHarnessRun,
  rollbackHarnessCheckpoint,
} from '../src/api/harness'
import HarnessInspector from '../src/views/HarnessInspector.vue'

enableAutoUnmount(afterEach)

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise
    reject = rejectPromise
  })
  return { promise, resolve, reject }
}

function makeRun(overrides: Partial<HarnessRun> = {}): HarnessRun {
  return {
    run_id: 'hr-1',
    workspace_id: 'ws-1',
    trace_id: 'tr-1',
    status: 'COMPLETED',
    current_step_id: null,
    budget: {},
    workspace_commit: null,
    updated_at: '2026-12-05T10:00:00Z',
    ...overrides,
  }
}

function makeSpan(
  spanId: string,
  type: string,
  children: HarnessSpan[] = [],
  overrides: Partial<HarnessSpan> = {},
): HarnessSpan {
  return {
    span_id: spanId,
    parent_span_id: null,
    type,
    name: `${type} ${spanId}`,
    status: 'ok',
    start_time: '2026-12-05T10:00:00.000Z',
    end_time: '2026-12-05T10:00:01.000Z',
    workspace_commit_before: null,
    workspace_commit_after: null,
    children,
    ...overrides,
  }
}

function makeTrace(overrides: Partial<HarnessTrace> = {}): HarnessTrace {
  return {
    trace_id: 'tr-1',
    manifest: {},
    tree: [
      makeSpan('s1', 'TOOL_EXEC', [makeSpan('s2', 'LLM_CALL')], {
        workspace_commit_before: 'base',
        workspace_commit_after: 'after',
      }),
    ],
    ...overrides,
  }
}

function makeCheckpoints(): HarnessCheckpointList {
  return {
    checkpoints: [
      {
        step_id: 'cp-1',
        commit_hash: 'aaa',
        created_at: '2026-12-05T10:00:00Z',
        noop: false,
      },
      {
        step_id: 'cp-2',
        commit_hash: 'bbb',
        created_at: '2026-12-05T10:01:00Z',
        noop: false,
      },
    ],
  }
}

function mountPage() {
  return mount(HarnessInspector, {
    attachTo: document.body,
    global: {
      plugins: [ElementPlus],
      stubs: { teleport: true },
    },
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  authState.role = 'operator'
  routeState.params = reactive({ id: 'hr-1' })
  vi.mocked(getHarnessRun).mockResolvedValue(makeRun())
  vi.mocked(getHarnessTrace).mockResolvedValue(makeTrace())
  vi.mocked(listHarnessCheckpoints).mockResolvedValue(makeCheckpoints())
  vi.mocked(getHarnessDiff).mockResolvedValue({ diff: '--- a\n+++ b', truncated: false })
})

describe('Harness Inspector', () => {
  it('渲染 Span 树、类型筛选、commit before/after 与 Diff 面板', async () => {
    const wrapper = mountPage()
    await flushPromises()

    expect(getHarnessRun).toHaveBeenCalledWith('hr-1')
    expect(getHarnessTrace).toHaveBeenCalledWith('hr-1')
    expect(listHarnessCheckpoints).toHaveBeenCalledWith('ws-1')

    expect(wrapper.find('[data-test="harness-run-id"]').text()).toContain('hr-1')
    expect(wrapper.find('[data-test="harness-run-status"]').text()).toContain('已完成')
    expect(wrapper.find('[data-test="harness-trace-id"]').text()).toContain('tr-1')
    expect(wrapper.find('[data-test="harness-workspace-id"]').text()).toContain('ws-1')

    expect(wrapper.find('[data-test="harness-span-s1"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="harness-span-s2"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('TOOL_EXEC')
    expect(wrapper.text()).toContain('LLM_CALL')

    expect(wrapper.find('[data-test="commit-before"]').text()).toContain('base')
    expect(wrapper.find('[data-test="commit-after"]').text()).toContain('after')
    expect(wrapper.find('[data-test="diff-panel"]').exists()).toBe(true)

    const options = wrapper.findAll('[data-test="span-type-filter"] option')
    expect(options.length).toBeGreaterThan(2)
    expect(options.some((option) => option.text().includes('工具执行'))).toBe(true)

    await wrapper.find('[data-test="load-diff"]').trigger('click')
    await flushPromises()

    expect(getHarnessDiff).toHaveBeenCalledWith('hr-1', 'aaa', 'bbb')
    expect(wrapper.find('[data-test="diff-text"]').text()).toContain('+++ b')
  })

  it('回滚必须先二次确认：取消不调用接口，确认后调用一次并刷新运行/Trace/checkpoint', async () => {
    const confirm = vi
      .spyOn(ElMessageBox, 'confirm')
      .mockRejectedValueOnce('cancel' as never)
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.find('[data-test="load-diff"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="diff-text"]').exists()).toBe(true)

    const rollbackButton = wrapper.find('[data-test="rollback-checkpoint"]')
    expect(rollbackButton.exists()).toBe(true)

    await rollbackButton.trigger('click')
    await flushPromises()

    expect(confirm).toHaveBeenCalledTimes(1)
    expect(rollbackHarnessCheckpoint).not.toHaveBeenCalled()

    confirm.mockResolvedValueOnce('confirm' as never)
    await rollbackButton.trigger('click')
    await flushPromises()

    expect(rollbackHarnessCheckpoint).toHaveBeenCalledTimes(1)
    expect(rollbackHarnessCheckpoint).toHaveBeenCalledWith('ws-1', 'cp-1')
    expect(listHarnessCheckpoints).toHaveBeenCalledTimes(2)
    expect(getHarnessRun).toHaveBeenCalledTimes(2)
    expect(getHarnessTrace).toHaveBeenCalledTimes(2)
    // 回滚后旧 diff 不再对应当前 HEAD，必须清空。
    expect(wrapper.find('[data-test="diff-text"]').exists()).toBe(false)

    confirm.mockRestore()
  })

  it('回放按选择模式调用并展示最终状态', async () => {
    const result: ReplayResult = {
      trace_id: 'tr-1',
      mode: 'DETERMINISTIC_MOCK',
      status: 'ok',
      final_state: 'COMPLETED',
      tool_calls: 3,
      tool_errors: 0,
      duration_ms: 42,
      mismatches: [],
    }
    vi.mocked(replayHarnessRun).mockResolvedValue(result)

    const wrapper = mountPage()
    await flushPromises()

    await wrapper.find('[data-test="replay-mode"]').setValue('DETERMINISTIC_MOCK')
    await wrapper.find('[data-test="replay-run"]').trigger('click')
    await flushPromises()

    expect(replayHarnessRun).toHaveBeenCalledWith('hr-1', 'DETERMINISTIC_MOCK', 'recorded')
    expect(wrapper.find('[data-test="replay-result"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="replay-status"]').text()).toContain('ok')
    expect(wrapper.find('[data-test="replay-final-state"]').text()).toContain('COMPLETED')
  })

  it('test_live_replay_option_is_hidden', async () => {
    const wrapper = mountPage()
    await flushPromises()

    const options = wrapper
      .find('[data-test="replay-mode"]')
      .findAll('option')
    expect(options.map((option) => option.attributes('value'))).toEqual([
      'DETERMINISTIC_MOCK',
    ])
    expect(wrapper.html()).not.toContain('SANDBOX_LIVE')
  })

  it('类型筛选隐藏不匹配的 Span', async () => {
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.find('[data-test="harness-span-s2"]').exists()).toBe(true)

    await wrapper.find('[data-test="span-type-filter"]').setValue('TOOL_EXEC')
    await flushPromises()

    expect(wrapper.find('[data-test="harness-span-s1"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="harness-span-s2"]').exists()).toBe(false)
  })

  it('viewer 不能回滚或回放', async () => {
    authState.role = 'viewer'
    const wrapper = mountPage()
    await flushPromises()

    const rollbackButton = wrapper.find('[data-test="rollback-checkpoint"]')
    const replayButton = wrapper.find('[data-test="replay-run"]')
    expect(rollbackButton.attributes('disabled')).toBeDefined()
    expect(replayButton.attributes('disabled')).toBeDefined()

    await rollbackButton.trigger('click')
    await replayButton.trigger('click')
    await flushPromises()

    expect(rollbackHarnessCheckpoint).not.toHaveBeenCalled()
    expect(replayHarnessRun).not.toHaveBeenCalled()
  })

  it('运行/Trace 加载失败时展示 loadError 与重试入口', async () => {
    vi.mocked(getHarnessTrace).mockRejectedValue(new Error('trace 加载失败'))

    const wrapper = mountPage()
    await flushPromises()

    const error = wrapper.find('[data-test="async-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('trace 加载失败')
    expect(wrapper.find('[data-test="harness-inspector"]').exists()).toBe(false)
  })

  it('checkpoint 加载失败不影响运行主体，并展示独立错误', async () => {
    vi.mocked(listHarnessCheckpoints).mockRejectedValue(new Error('checkpoint 加载失败'))

    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.find('[data-test="harness-inspector"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="harness-run-id"]').text()).toContain('hr-1')
    expect(wrapper.find('[data-test="checkpoints-error"]').text()).toContain(
      'checkpoint 加载失败',
    )
  })

  it('diff 与 replay 失败时展示各自错误', async () => {
    vi.mocked(getHarnessDiff).mockRejectedValue(new Error('diff 加载失败'))
    vi.mocked(replayHarnessRun).mockRejectedValue(new Error('replay 加载失败'))

    const wrapper = mountPage()
    await flushPromises()

    await wrapper.find('[data-test="load-diff"]').trigger('click')
    await wrapper.find('[data-test="replay-run"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-test="diff-error"]').text()).toContain('diff 加载失败')
    expect(wrapper.find('[data-test="diff-text"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="replay-error"]').text()).toContain('replay 加载失败')
    expect(wrapper.find('[data-test="replay-result"]').exists()).toBe(false)
  })

  it('路由切换后旧运行的 checkpoint 响应不会覆盖新页面', async () => {
    const staleCheckpoints = deferred<HarnessCheckpointList>()
    let checkpointCall = 0
    vi.mocked(listHarnessCheckpoints).mockImplementation(() => {
      checkpointCall += 1
      if (checkpointCall === 1) {
        return staleCheckpoints.promise
      }
      return Promise.resolve({
        checkpoints: [{ step_id: 'cp-new', commit_hash: 'newhash' }],
      })
    })
    vi.mocked(getHarnessRun).mockImplementation((id: string) =>
      Promise.resolve(makeRun({ run_id: id, workspace_id: id === 'hr-1' ? 'ws-1' : 'ws-2' })),
    )
    vi.mocked(getHarnessTrace).mockImplementation((id: string) =>
      Promise.resolve(makeTrace({ trace_id: id === 'hr-1' ? 'tr-1' : 'tr-2' })),
    )

    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.find('[data-test="harness-run-id"]').text()).toContain('hr-1')

    routeState.params.id = 'hr-2'
    await flushPromises()
    expect(wrapper.find('[data-test="harness-run-id"]').text()).toContain('hr-2')
    expect(wrapper.text()).toContain('cp-new')

    staleCheckpoints.resolve({
      checkpoints: [{ step_id: 'cp-stale', commit_hash: 'stalehash' }],
    })
    await flushPromises()

    expect(wrapper.find('[data-test="harness-run-id"]').text()).toContain('hr-2')
    expect(wrapper.text()).toContain('cp-new')
    expect(wrapper.text()).not.toContain('cp-stale')
  })

  it('路由切换后旧运行的 diff 响应不会显示在新页面', async () => {
    const staleDiff = deferred<HarnessDiff>()
    vi.mocked(getHarnessDiff).mockReturnValueOnce(staleDiff.promise)
    vi.mocked(getHarnessRun).mockImplementation((id: string) =>
      Promise.resolve(makeRun({ run_id: id, workspace_id: id === 'hr-1' ? 'ws-1' : 'ws-2' })),
    )
    vi.mocked(getHarnessTrace).mockImplementation((id: string) =>
      Promise.resolve(makeTrace({ trace_id: id === 'hr-1' ? 'tr-1' : 'tr-2' })),
    )

    const wrapper = mountPage()
    await flushPromises()

    await wrapper.find('[data-test="load-diff"]').trigger('click')
    await flushPromises()
    expect(getHarnessDiff).toHaveBeenCalledTimes(1)

    routeState.params.id = 'hr-2'
    await flushPromises()

    staleDiff.resolve({ diff: 'stale diff from hr-1', truncated: false })
    await flushPromises()

    expect(wrapper.find('[data-test="harness-run-id"]').text()).toContain('hr-2')
    expect(wrapper.find('[data-test="diff-text"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('stale diff from hr-1')
  })

  it('路由切换后旧运行的 replay 响应不会显示在新页面', async () => {
    const staleReplay = deferred<ReplayResult>()
    vi.mocked(replayHarnessRun).mockReturnValueOnce(staleReplay.promise)
    vi.mocked(getHarnessRun).mockImplementation((id: string) =>
      Promise.resolve(makeRun({ run_id: id, workspace_id: id === 'hr-1' ? 'ws-1' : 'ws-2' })),
    )
    vi.mocked(getHarnessTrace).mockImplementation((id: string) =>
      Promise.resolve(makeTrace({ trace_id: id === 'hr-1' ? 'tr-1' : 'tr-2' })),
    )

    const wrapper = mountPage()
    await flushPromises()

    await wrapper.find('[data-test="replay-run"]').trigger('click')
    await flushPromises()
    expect(replayHarnessRun).toHaveBeenCalledTimes(1)

    routeState.params.id = 'hr-2'
    await flushPromises()
    expect(wrapper.find('[data-test="harness-run-id"]').text()).toContain('hr-2')

    staleReplay.resolve({
      trace_id: 'tr-1',
      mode: 'DETERMINISTIC_MOCK',
      status: 'ok',
      final_state: 'STALE_STATE',
      mismatches: [],
    })
    await flushPromises()

    expect(wrapper.find('[data-test="harness-run-id"]').text()).toContain('hr-2')
    expect(wrapper.find('[data-test="replay-result"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('STALE_STATE')

    const replayButton = wrapper.find('[data-test="replay-run"]')
    expect(replayButton.attributes('disabled')).toBeUndefined()
    expect(replayButton.classes()).not.toContain('is-loading')
  })

  it('缺少运行 ID 时展示明确空态而不是空白页', async () => {
    routeState.params = reactive({ id: '' })

    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.find('[data-test="missing-run-id"]').text()).toContain('缺少运行 ID')
    expect(getHarnessRun).not.toHaveBeenCalled()
    expect(getHarnessTrace).not.toHaveBeenCalled()
  })
})
