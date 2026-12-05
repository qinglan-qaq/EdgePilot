import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'

import type {
  HarnessRun,
  HarnessSpan,
  HarnessTrace,
  ReplayResult,
} from '../src/api/harness'

const routeState = vi.hoisted(() => ({
  params: { id: 'hr-1' } as Record<string, unknown>,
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

function makeTrace(): HarnessTrace {
  return {
    trace_id: 'tr-1',
    manifest: {},
    tree: [
      makeSpan('s1', 'TOOL_EXEC', [makeSpan('s2', 'LLM_CALL')], {
        workspace_commit_before: 'base',
        workspace_commit_after: 'after',
      }),
    ],
  }
}

function makeCheckpoints() {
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
  routeState.params = { id: 'hr-1' }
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

  it('回滚必须先二次确认：取消不调用接口，确认后调用一次并刷新 checkpoint', async () => {
    const confirm = vi
      .spyOn(ElMessageBox, 'confirm')
      .mockRejectedValueOnce('cancel' as never)
    const wrapper = mountPage()
    await flushPromises()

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

    confirm.mockRestore()
  })

  it('回放调用 Harness API 并按选择的模式展示最终状态', async () => {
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

  it('类型筛选隐藏不匹配的 Span', async () => {
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.find('[data-test="harness-span-s2"]').exists()).toBe(true)

    await wrapper.find('[data-test="span-type-filter"]').setValue('TOOL_EXEC')
    await flushPromises()

    expect(wrapper.find('[data-test="harness-span-s1"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="harness-span-s2"]').exists()).toBe(false)
  })
})
