import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  eventTaskQuery,
  filterDetections,
  findFrameAt,
  fitVideoRect,
  isUploadEvent,
  readVideoDuration,
  resolveEventJump,
  scaleBBox,
} from '../src/utils/vision'

/**
 * 本地夹具类型只描述本次测试用到的字段：
 * 帧结构来自 vision-service 结果 artifact，顺序固定为 timestamp 升序。
 */
interface TestBBox {
  x1: number
  y1: number
  x2: number
  y2: number
}

interface TestDetection {
  detection_id: string
  class_id: number
  class_name: string
  confidence: number
  bbox: TestBBox
}

interface TestFrame {
  frame_id: number
  timestamp_ms: number
  inference_ms: number
  detections: TestDetection[]
}

function makeDetection(overrides: Partial<TestDetection> = {}): TestDetection {
  return {
    detection_id: '0-0',
    class_id: 0,
    class_name: 'person',
    confidence: 0.9,
    bbox: { x1: 10, y1: 10, x2: 50, y2: 90 },
    ...overrides,
  }
}

function makeFrame(overrides: Partial<TestFrame> = {}): TestFrame {
  return {
    frame_id: 0,
    timestamp_ms: 0,
    inference_ms: 42,
    detections: [],
    ...overrides,
  }
}

describe('findFrameAt', () => {
  it('在下一采样帧到来前保持当前帧', () => {
    const frames = [
      makeFrame({ frame_id: 0, timestamp_ms: 0 }),
      makeFrame({ frame_id: 5, timestamp_ms: 200 }),
    ]

    expect(findFrameAt(frames, 0)?.frame_id).toBe(0)
    expect(findFrameAt(frames, 199)?.frame_id).toBe(0)
    expect(findFrameAt(frames, 200)?.frame_id).toBe(5)
  })

  it('播放时间早于第一帧时返回第一帧，晚于最后一帧时返回最后一帧', () => {
    const frames = [
      makeFrame({ frame_id: 10, timestamp_ms: 500 }),
      makeFrame({ frame_id: 15, timestamp_ms: 800 }),
    ]

    expect(findFrameAt(frames, 0)?.frame_id).toBe(10)
    expect(findFrameAt(frames, 499)?.frame_id).toBe(10)
    expect(findFrameAt(frames, 800)?.frame_id).toBe(15)
    expect(findFrameAt(frames, 10_000)?.frame_id).toBe(15)
  })

  it('空帧数组没有可返回的帧，不伪造第一帧', () => {
    expect(findFrameAt([], 0)).toBeFalsy()
    expect(findFrameAt([], 1000)).toBeFalsy()
  })
})

describe('fitVideoRect', () => {
  it('横向黑边：100x100 视频放进 200x100 容器，左右各 50px', () => {
    expect(fitVideoRect(100, 100, 200, 100)).toEqual({
      scale: 1,
      offsetX: 50,
      offsetY: 0,
    })
  })

  it('纵向黑边：640x360 视频放进 640x480 容器，上下各 60px', () => {
    expect(fitVideoRect(640, 360, 640, 480)).toEqual({
      scale: 1,
      offsetX: 0,
      offsetY: 60,
    })
  })

  it('宽视频放进窄容器：640x480 在 640x360 内按 0.75 缩放并左右留 80px', () => {
    // 4:3 源（640x480）放进 16:9 容器（640x360）时，contain 后实际显示 480x360，
    // 黑边在左右各 80px；这里按 object-fit: contain 的数学语义断言。
    expect(fitVideoRect(640, 480, 640, 360)).toEqual({
      scale: 0.75,
      offsetX: 80,
      offsetY: 0,
    })
  })

  it('显示区域与视频比例一致时不产生偏移', () => {
    expect(fitVideoRect(1280, 720, 640, 360)).toEqual({
      scale: 0.5,
      offsetX: 0,
      offsetY: 0,
    })
  })
})

describe('scaleBBox', () => {
  it('横向 letterbox 时叠加左侧黑边偏移', () => {
    // 100x100 视频放进 200x100 容器：contain 后左右各 50px 黑边。
    expect(
      scaleBBox({ x1: 10, y1: 20, x2: 30, y2: 40 }, 100, 100, 200, 100),
    ).toEqual({ x1: 60, y1: 20, x2: 80, y2: 40 })
  })

  it('纵向 letterbox 时叠加顶部黑边偏移', () => {
    // 640x360 视频放进 640x480 容器：scale=1，上下各 60px 黑边。
    expect(
      scaleBBox({ x1: 0, y1: 0, x2: 640, y2: 360 }, 640, 360, 640, 480),
    ).toEqual({ x1: 0, y1: 60, x2: 640, y2: 420 })
  })

  it('4:3 视频放进 16:9 容器时按 contain 叠加左右黑边', () => {
    // 640x480 视频放进 640x360 容器：scale=0.75，显示宽 480，左右各 80px 黑边。
    expect(
      scaleBBox({ x1: 0, y1: 0, x2: 640, y2: 480 }, 640, 480, 640, 360),
    ).toEqual({ x1: 80, y1: 0, x2: 560, y2: 360 })
  })

  it('缩小显示区域时坐标按比例换算', () => {
    expect(
      scaleBBox({ x1: 10, y1: 20, x2: 30, y2: 40 }, 200, 200, 100, 100),
    ).toEqual({ x1: 5, y1: 10, x2: 15, y2: 20 })
  })
})

describe('filterDetections', () => {
  it('按最低置信度过滤，阈值本身保留，原顺序不变', () => {
    const frame = makeFrame({
      detections: [
        makeDetection({ detection_id: 'a', confidence: 0.9 }),
        makeDetection({ detection_id: 'b', confidence: 0.5, class_name: 'car' }),
        makeDetection({ detection_id: 'c', confidence: 0.49 }),
      ],
    })

    expect(
      filterDetections(frame, 0.5).map(
        (detection: TestDetection) => detection.detection_id,
      ),
    ).toEqual(['a', 'b'])
  })

  it('类别与阈值同时生效', () => {
    const frame = makeFrame({
      detections: [
        makeDetection({ detection_id: 'person-high', class_name: 'person', confidence: 0.92 }),
        makeDetection({ detection_id: 'car-high', class_name: 'car', confidence: 0.88 }),
        makeDetection({ detection_id: 'person-low', class_name: 'person', confidence: 0.3 }),
      ],
    })

    expect(
      filterDetections(frame, 0.5, 'person').map(
        (detection: TestDetection) => detection.detection_id,
      ),
    ).toEqual(['person-high'])
    expect(
      filterDetections(frame, 0.3, 'person').map(
        (detection: TestDetection) => detection.detection_id,
      ),
    ).toEqual(['person-high', 'person-low'])
  })

  it('空帧或空检测返回空数组，不构造假目标', () => {
    expect(filterDetections(makeFrame(), 0.5)).toEqual([])
    expect(filterDetections(makeFrame(), 0.5, 'person')).toEqual([])
  })
})

describe('事件深链与 payload 解析', () => {
  it('只识别 video_upload 且 task_uid 有效的事件', () => {
    expect(isUploadEvent({ source: 'video_upload', task_uid: 't1' })).toBe(true)
    expect(isUploadEvent({ source: 'mqtt', task_uid: 't1' })).toBe(false)
    expect(isUploadEvent(null)).toBe(false)
    expect(eventTaskQuery({ payload: { source: 'video_upload' } })).toBeNull()
    expect(eventTaskQuery({ payload: { source: 'video_upload', task_uid: 't1', frame_id: 7, timestamp_ms: 280 } }))
      .toEqual({ task_uid: 't1', frame: 7, t: 280 })
  })

  it('空字符串时间戳不当作 0，按 frame 回退', () => {
    const frames = [
      { frame_id: 0, timestamp_ms: 0, detections: [{ detection_id: '0-0' }] },
      { frame_id: 7, timestamp_ms: 280, detections: [{ detection_id: '7-0' }] },
    ]
    expect(resolveEventJump({ t: '' }, frames)).toBeNull()
    expect(resolveEventJump({ t: '  ' }, frames)).toBeNull()
    expect(resolveEventJump({ t: '', frame: '7' }, frames)).toEqual({
      timestampMs: 280,
      detectionId: '7-0',
    })
    expect(
      eventTaskQuery({
        payload: {
          source: 'video_upload',
          task_uid: 't1',
          frame_id: '',
          timestamp_ms: '',
        },
      }),
    ).toEqual({ task_uid: 't1', frame: null, t: null })
  })

  it('优先按 t 定位，缺失时按 frame 反查', () => {
    const frames = [
      { frame_id: 0, timestamp_ms: 0, detections: [{ detection_id: '0-0' }] },
      { frame_id: 7, timestamp_ms: 280, detections: [{ detection_id: '7-0' }, { detection_id: '7-1' }] },
    ]
    expect(resolveEventJump({ t: '280' }, frames)).toEqual({
      timestampMs: 280,
      detectionId: '7-0',
    })
    expect(resolveEventJump({ frame: '7' }, frames)).toEqual({
      timestampMs: 280,
      detectionId: '7-0',
    })
    expect(resolveEventJump({ t: 'abc' }, frames)).toBeNull()
    expect(resolveEventJump({}, frames)).toBeNull()
  })
})

describe('resolveEventJump 边界', () => {
  const frames = [
    { frame_id: 0, timestamp_ms: 0, detections: [{ detection_id: '0-0' }] },
    { frame_id: 7, timestamp_ms: 280, detections: [] },
  ]

  it('t=0 命中首帧；负 t 与非法 t 视为无目标', () => {
    expect(resolveEventJump({ t: 0 }, frames)).toEqual({
      timestampMs: 0,
      detectionId: '0-0',
    })
    expect(resolveEventJump({ t: -1 }, frames)).toBeNull()
    expect(resolveEventJump({ t: 'abc' }, frames)).toBeNull()
  })

  it('frame 命中但无检测时 detectionId 为 null', () => {
    expect(resolveEventJump({ frame: 7 }, frames)).toEqual({
      timestampMs: 280,
      detectionId: null,
    })
  })

  it('t 有效但没有帧时仍返回定位点；未知 frame 返回 null', () => {
    expect(resolveEventJump({ t: 100 }, [])).toEqual({
      timestampMs: 100,
      detectionId: null,
    })
    expect(resolveEventJump({ frame: 99 }, frames)).toBeNull()
  })
})

describe('readVideoDuration', () => {
  const createObjectURL = vi.fn(() => 'blob:video')
  const revokeObjectURL = vi.fn()

  beforeEach(() => {
    Object.defineProperty(URL, 'createObjectURL', {
      value: createObjectURL,
      configurable: true,
    })
    Object.defineProperty(URL, 'revokeObjectURL', {
      value: revokeObjectURL,
      configurable: true,
    })
    createObjectURL.mockClear()
    revokeObjectURL.mockClear()
  })

  function installVideo(duration: number, fail = false) {
    const video = {
      preload: '',
      duration,
      onloadedmetadata: null as null | (() => void),
      onerror: null as null | (() => void),
      removeAttribute: vi.fn(),
      load: vi.fn(),
    }
    Object.defineProperty(video, 'src', {
      configurable: true,
      set() {
        queueMicrotask(() => {
          if (fail) {
            video.onerror?.()
          } else {
            video.onloadedmetadata?.()
          }
        })
      },
    })
    const spy = vi
      .spyOn(document, 'createElement')
      .mockReturnValue(video as unknown as HTMLElement)
    return { video, spy }
  }

  it('读到时长并回收 objectURL', async () => {
    const { spy } = installVideo(12.5)
    await expect(readVideoDuration(new File(['x'], 'a.mp4'))).resolves.toBeCloseTo(12.5)
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:video')
    spy.mockRestore()
  })

  it('元数据错误返回 null', async () => {
    const { spy } = installVideo(0, true)
    await expect(readVideoDuration(new File(['x'], 'a.mp4'))).resolves.toBeNull()
    spy.mockRestore()
  })

  it('超时返回 null 并回收', async () => {
    vi.useFakeTimers()
    const video = {
      preload: '',
      duration: Number.NaN,
      onloadedmetadata: null,
      onerror: null,
      removeAttribute: vi.fn(),
      load: vi.fn(),
    }
    const spy = vi
      .spyOn(document, 'createElement')
      .mockReturnValue(video as unknown as HTMLElement)
    const promise = readVideoDuration(new File(['x'], 'a.mp4'), 3000)
    await vi.advanceTimersByTimeAsync(3000)
    await expect(promise).resolves.toBeNull()
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:video')
    spy.mockRestore()
    vi.useRealTimers()
  })
})
