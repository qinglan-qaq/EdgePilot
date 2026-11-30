import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'

/**
 * 设备页探测 / 抓图测试。
 *
 * 只 mock API 与浏览器能力，不引入 Element Plus 全量插件；
 * el-table 用 stub 替代，断言直接读页面暴露的响应式状态。
 */

const mocks = vi.hoisted(() => ({
  devices: vi.fn(),
  nodes: vi.fn(),
  probe: vi.fn(),
  capture: vi.fn(),
  probes: vi.fn(),
  listConnections: vi.fn(),
}))

vi.mock('@/api/platform', () => ({
  platformApi: {
    devices: mocks.devices,
    nodes: mocks.nodes,
  },
  platformApiDeviceLink: {
    probe: mocks.probe,
    capture: mocks.capture,
    probes: mocks.probes,
    listConnections: mocks.listConnections,
  },
}))

import Devices from '../src/views/Devices.vue'

const device = {
  id: 7,
  node_id: 1,
  name: '东门相机',
  kind: 'camera',
  config: {},
  status: 'offline',
  last_seen_at: null,
  created_at: null,
  updated_at: null,
}

async function mountPage(): Promise<VueWrapper> {
  const wrapper = mount(Devices, {
    global: { stubs: { 'el-table': true, 'el-table-column': true } },
  })
  await flushPromises()
  return wrapper
}

describe('Devices 探测与抓图', () => {
  beforeEach(() => {
    mocks.devices.mockResolvedValue({ items: [device], total: 1, page: 1, size: 100 })
    mocks.nodes.mockResolvedValue({ items: [], total: 0, page: 1, size: 100 })
    mocks.probe.mockReset()
    mocks.capture.mockReset()
    mocks.probes.mockReset()
    mocks.listConnections.mockReset()
  })

  afterEach(() => {
    delete (URL as unknown as { createObjectURL?: unknown }).createObjectURL
  })

  it('探测成功后写入提示与上次探测结果', async () => {
    mocks.probe.mockResolvedValue({
      ok: true,
      condition: 'ok',
      error_code: null,
      width: 1920,
      height: 1080,
      codec: 'h264',
      fps: 25,
      bitrate: 2_000_000,
      latency_ms: 42,
    })

    const wrapper = await mountPage()
    await (wrapper.vm as unknown as { handleProbe: (id: number) => Promise<void> }).handleProbe(7)

    expect(mocks.probe).toHaveBeenCalledTimes(1)
    expect(mocks.probe).toHaveBeenCalledWith(7)
    expect((wrapper.vm as unknown as { probeMessage: string | null }).probeMessage).toBe(
      '1920×1080 · 42ms',
    )
    expect((wrapper.vm as unknown as { probeError: string | null }).probeError).toBeNull()

    const lastProbe = (
      wrapper.vm as unknown as {
        lastProbe: Record<
          number,
          { ok: boolean; at: string; width: number | null; height: number | null; latency_ms: number | null; error_code: string | null }
        >
      }
    ).lastProbe
    expect(lastProbe[7].ok).toBe(true)
    expect(lastProbe[7].width).toBe(1920)
    expect(lastProbe[7].height).toBe(1080)
    expect(lastProbe[7].latency_ms).toBe(42)
    expect(lastProbe[7].error_code).toBeNull()
    expect(lastProbe[7].at).toMatch(/^\d{4}-\d{2}-\d{2}T/)
  })

  it('探测失败时把错误码翻译为中文提示', async () => {
    mocks.probe.mockRejectedValue(
      Object.assign(new Error('ffmpeg exited with code 1'), { code: 'probe_unreachable' }),
    )

    const wrapper = await mountPage()
    await (wrapper.vm as unknown as { handleProbe: (id: number) => Promise<void> }).handleProbe(7)

    expect((wrapper.vm as unknown as { probeError: string | null }).probeError).toBe('设备不可达')
    expect((wrapper.vm as unknown as { probeMessage: string | null }).probeMessage).toBeNull()

    const lastProbe = (
      wrapper.vm as unknown as {
        lastProbe: Record<number, { ok: boolean; error_code: string | null }>
      }
    ).lastProbe
    expect(lastProbe[7].ok).toBe(false)
    expect(lastProbe[7].error_code).toBe('probe_unreachable')
  })

  it('抓图成功后创建对象 URL 并打开新窗口', async () => {
    const objectUrl = 'blob:device-capture'
    const createObjectURL = vi.fn(() => objectUrl)
    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      writable: true,
      value: createObjectURL,
    })
    const open = vi.spyOn(window, 'open').mockImplementation(() => null)
    const blob = new Blob(['jpeg'], { type: 'image/jpeg' })
    mocks.capture.mockImplementation(() => Promise.resolve(URL.createObjectURL(blob)))

    const wrapper = await mountPage()
    await (wrapper.vm as unknown as { handleCapture: (id: number) => Promise<void> }).handleCapture(7)

    expect(mocks.capture).toHaveBeenCalledTimes(1)
    expect(mocks.capture).toHaveBeenCalledWith(7)
    expect(createObjectURL).toHaveBeenCalledTimes(1)
    expect(createObjectURL).toHaveBeenCalledWith(blob)
    expect(open).toHaveBeenCalledTimes(1)
    expect(open).toHaveBeenCalledWith(objectUrl, '_blank')
  })
})
