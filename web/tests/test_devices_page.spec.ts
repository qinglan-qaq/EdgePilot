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

import { ApiError } from '../src/api/http'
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

interface LastProbe {
  ok: boolean
  at: string
  width: number | null
  height: number | null
  latency_ms: number | null
  error_code: string | null
}

interface DevicesVm {
  handleProbe: (id: number) => Promise<void>
  handleCapture: (id: number) => Promise<void>
  probeMessage: string | null
  probeError: string | null
  lastProbe: Record<number, LastProbe>
}

function vmOf(wrapper: VueWrapper): DevicesVm {
  return wrapper.vm as unknown as DevicesVm
}

async function mountPage(): Promise<VueWrapper> {
  const wrapper = mount(Devices, {
    global: { stubs: { 'el-table': true, 'el-table-column': true } },
  })
  await flushPromises()
  return wrapper
}

/** 后端错误码 → 页面中文提示；顺序与 DEVICE_ERROR_TEXT 保持一致。 */
const ERROR_CODES = [
  ['connection_not_configured', '设备未配置连接'],
  ['connection_disabled', '设备连接已停用'],
  ['capability_not_supported', '设备不支持该能力'],
  ['probe_unreachable', '设备不可达'],
  ['probe_timeout', '探测超时'],
  ['probe_auth_failed', '探测鉴权失败'],
  ['codec_unsupported', '编码格式不支持'],
  ['capture_failed', '抓图失败'],
] as const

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

  it('探测成功后写入提示与本次会话探测结果', async () => {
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
    await vmOf(wrapper).handleProbe(7)

    expect(mocks.probe).toHaveBeenCalledTimes(1)
    expect(mocks.probe).toHaveBeenCalledWith(7)
    expect(vmOf(wrapper).probeMessage).toBe('1920×1080 · 42ms')
    expect(vmOf(wrapper).probeError).toBeNull()

    const lastProbe = vmOf(wrapper).lastProbe[7]
    expect(lastProbe.ok).toBe(true)
    expect(lastProbe.width).toBe(1920)
    expect(lastProbe.height).toBe(1080)
    expect(lastProbe.latency_ms).toBe(42)
    expect(lastProbe.error_code).toBeNull()
    expect(lastProbe.at).toMatch(/^\d{4}-\d{2}-\d{2}T/)
  })

  it('探测成功但缺少宽高时只提示成功', async () => {
    mocks.probe.mockResolvedValue({
      ok: true,
      condition: 'ok',
      error_code: null,
      width: null,
      height: null,
      codec: null,
      fps: null,
      bitrate: null,
      latency_ms: 8,
    })

    const wrapper = await mountPage()
    await vmOf(wrapper).handleProbe(7)

    expect(vmOf(wrapper).probeMessage).toBe('探测成功')
    expect(vmOf(wrapper).probeError).toBeNull()
    expect(vmOf(wrapper).lastProbe[7].ok).toBe(true)
  })

  it.each(ERROR_CODES)('错误码 %s 映射为「%s」', async (code, expected) => {
    // 真实 ApiError 形状：字符串错误码放在信封 data 里，code 仍是数字业务码。
    mocks.probe.mockRejectedValue(
      new ApiError(504, 504, 'upstream probe failed', null, { error_code: code }),
    )

    const wrapper = await mountPage()
    await vmOf(wrapper).handleProbe(7)

    expect(vmOf(wrapper).probeError).toBe(expected)
    expect(vmOf(wrapper).probeMessage).toBeNull()
    expect(vmOf(wrapper).lastProbe[7].ok).toBe(false)
    expect(vmOf(wrapper).lastProbe[7].error_code).toBe(code)
  })

  it('8 个错误码的中文提示互不相同', async () => {
    const messages: string[] = []
    for (const [code] of ERROR_CODES) {
      mocks.probe.mockRejectedValue(
        new ApiError(504, 504, 'upstream probe failed', null, { error_code: code }),
      )
      const wrapper = await mountPage()
      await vmOf(wrapper).handleProbe(7)
      const message = vmOf(wrapper).probeError
      expect(message).not.toBeNull()
      messages.push(message as string)
    }

    expect(messages).toHaveLength(8)
    expect(new Set(messages).size).toBe(8)
  })

  it('没有 error_code 时回退后端 message', async () => {
    mocks.probe.mockRejectedValue(new ApiError(504, 504, '上游探测网关无响应', null, null))

    const wrapper = await mountPage()
    await vmOf(wrapper).handleProbe(7)

    expect(vmOf(wrapper).probeError).toBe('上游探测网关无响应')
    expect(vmOf(wrapper).lastProbe[7].error_code).toBeNull()
  })

  it('抓图成功后在预开窗口里导航到对象 URL', async () => {
    const objectUrl = 'blob:device-capture'
    const createObjectURL = vi.fn(() => objectUrl)
    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      writable: true,
      value: createObjectURL,
    })
    const win = { location: { href: '' } }
    const open = vi.spyOn(window, 'open').mockImplementation(() => win as unknown as Window)
    const blob = new Blob(['jpeg'], { type: 'image/jpeg' })
    mocks.capture.mockImplementation(() => Promise.resolve(URL.createObjectURL(blob)))

    const wrapper = await mountPage()
    await vmOf(wrapper).handleCapture(7)

    expect(open).toHaveBeenCalledTimes(1)
    expect(open).toHaveBeenCalledWith('', '_blank')
    expect(mocks.capture).toHaveBeenCalledTimes(1)
    expect(mocks.capture).toHaveBeenCalledWith(7)
    expect(createObjectURL).toHaveBeenCalledTimes(1)
    expect(createObjectURL).toHaveBeenCalledWith(blob)
    expect(win.location.href).toBe(objectUrl)
    expect(vmOf(wrapper).probeMessage).toBe('抓图已在新窗口打开')
  })

  it('浏览器拦截新窗口时直接提示且不发起抓图', async () => {
    const open = vi.spyOn(window, 'open').mockImplementation(() => null)

    const wrapper = await mountPage()
    await vmOf(wrapper).handleCapture(7)

    expect(open).toHaveBeenCalledTimes(1)
    expect(open).toHaveBeenCalledWith('', '_blank')
    expect(mocks.capture).not.toHaveBeenCalled()
    expect(vmOf(wrapper).probeError).toBe('浏览器拦截了新窗口，请允许弹窗后重试')
  })
})
