import { ApiError, api } from '@/api/http'
import type { PageResult } from '@/api/types'

/** GET /dashboard/summary 的响应；窗口内统计与全量计数分列。 */
export interface DashboardSummary {
  generated_at: string
  window_hours: number
  counts: {
    agents: { total: number; active: number }
    workflows: { total: number; published: number }
    runs: {
      total: number
      running: number
      waiting_approval: number
      succeeded: number
      failed: number
    }
    events: {
      total: number
      new: number
      high_severity: number
      window_total: number
      window_high_severity: number
    }
    nodes: { total: number; online: number }
    devices: { total: number; online: number }
    knowledge: { documents: number; chunks: number }
  }
  events_trend: Array<Record<string, unknown>>
  recent_runs: Array<{
    id: number
    workflow_name: string
    status: string
    trigger_type: string
    created_at: string | null
    duration_ms: number | null
    trace_id: string | null
  }>
}

/** GET /nodes 的列表项。 */
export interface EdgeNodeItem {
  id: number
  node_key: string
  name: string
  os: string | null
  arch: string | null
  agent_version: string | null
  status: string
  ip: string | null
  labels: Record<string, unknown> | null
  metrics: Record<string, unknown> | null
  last_heartbeat_at: string | null
  created_at: string | null
  updated_at: string | null
}

/** GET /devices 的列表项。 */
export interface DeviceItem {
  id: number
  node_id: number | null
  name: string
  kind: string
  config: Record<string, unknown> | null
  status: string
  last_seen_at: string | null
  created_at: string | null
  updated_at: string | null
}

/** GET /devices/{id}/connections 的列表项。 */
export interface DeviceConnectionItem {
  id: number
  protocol: string
  endpoint: string
  capabilities: string[]
  params: Record<string, unknown>
  is_active: boolean
  has_secret: boolean
  version: number
  points: Array<{
    key: string
    direction: string
    address: Record<string, unknown>
    data_type: string | null
    unit: string | null
    scale: number
    deadband: number
    enabled: boolean
  }>
}

/** POST /devices/{id}/probe 的探测结果。 */
export interface DeviceProbeResult {
  ok: boolean
  condition: string
  error_code: string | null
  width: number | null
  height: number | null
  codec: string | null
  fps: number | null
  bitrate: number | null
  latency_ms: number | null
}

/** GET /devices/{id}/probes 的历史探测记录。 */
export interface DeviceProbeRecord {
  id: number
  ok: boolean
  condition: string
  error_code: string | null
  width: number | null
  height: number | null
  codec: string | null
  latency_ms: number | null
  checked_at: string
}

/** GET /agents 的列表项。 */
export interface AgentItem {
  id: number
  name: string
  agent_type: string
  model_config_id: number | null
  prompt_template_id: number | null
  prompt_version: number | null
  config: Record<string, unknown> | null
  status: string
  current_version: number
  created_at: string | null
  updated_at: string | null
}

export interface ListQuery {
  page?: number
  size?: number
}

function query(params: ListQuery): Record<string, string> {
  return {
    page: String(params.page ?? 1),
    size: String(params.size ?? 50),
  }
}

export const platformApi = {
  summary: (hours = 24): Promise<DashboardSummary> =>
    api.get<DashboardSummary>('/dashboard/summary', { params: { hours } }),

  nodes: (params: ListQuery = {}): Promise<PageResult<EdgeNodeItem>> =>
    api.get<PageResult<EdgeNodeItem>>('/nodes', { params: query(params) }),

  devices: (params: ListQuery = {}): Promise<PageResult<DeviceItem>> =>
    api.get<PageResult<DeviceItem>>('/devices', { params: query(params) }),

  agents: (params: ListQuery = {}): Promise<PageResult<AgentItem>> =>
    api.get<PageResult<AgentItem>>('/agents', { params: query(params) }),
}

/**
 * 抓图接口用 `responseType: 'blob'`，错误响应体也会被读成 Blob。
 * 这里把 Blob 里的统一信封解析出来，让页面仍能拿到 `error_code`。
 */
async function readCaptureError(cause: unknown): Promise<unknown> {
  if (!(cause instanceof ApiError) || !(cause.data instanceof Blob)) {
    return cause
  }
  try {
    const text = await cause.data.text()
    const payload = JSON.parse(text) as {
      message?: unknown
      data?: { error_code?: unknown }
    }
    const errorCode = payload?.data?.error_code
    if (typeof errorCode !== 'string') {
      return cause
    }
    return new ApiError(
      cause.status,
      cause.code,
      typeof payload.message === 'string' && payload.message ? payload.message : cause.message,
      cause.traceId,
      { error_code: errorCode },
    )
  } catch {
    return cause
  }
}

/**
 * 设备接入适配层的读写接口。
 *
 * 探测失败时后端用 4xx/5xx 信封返回 `data.error_code`，错误码为字符串；
 * 抓图成功返回 `image/jpeg`，这里直接转成可用于 `window.open` 的对象 URL。
 */
export const platformApiDeviceLink = {
  listConnections: (id: number): Promise<DeviceConnectionItem[]> =>
    api.get<DeviceConnectionItem[]>(`/devices/${id}/connections`),

  probe: (id: number): Promise<DeviceProbeResult> =>
    api.post<DeviceProbeResult>(`/devices/${id}/probe`),

  capture: async (id: number): Promise<string> => {
    try {
      const blob = await api.post<Blob>(`/devices/${id}/capture`, null, {
        responseType: 'blob',
        timeout: 10_000,
      })
      return URL.createObjectURL(blob)
    } catch (cause) {
      throw await readCaptureError(cause)
    }
  },

  probes: (id: number, size = 10): Promise<{ items: DeviceProbeRecord[] }> =>
    api.get<{ items: DeviceProbeRecord[] }>(`/devices/${id}/probes`, {
      params: { size },
    }),
}

/** GET /events 的列表项。 */
export interface EventItem {
  id: number
  node_id: number | null
  device_id: number | null
  event_type: string
  severity: string | null
  occurred_at: string
  received_at: string | null
  confidence: number | null
  track_id: string | null
  snapshot_path: string | null
  has_snapshot: boolean
  bbox: Record<string, unknown> | null
  model_version: string | null
  payload: Record<string, unknown> | null
  dedup_key: string
  status: string
}

export interface EventQuery extends ListQuery {
  event_type?: string
  severity?: string
  status?: string
}

/** GET /knowledge/documents 的列表项。 */
export interface KnowledgeDocumentItem {
  doc_id: string
  title: string | null
  source: string | null
  chunk_count: number
  created_at: string | null
}

/** 检索各腿分数；null 表示该腿未参与或不可用。 */
export interface KnowledgeScores {
  vector: number | null
  fts: number | null
  trigram: number | null
  rrf: number | null
  rerank: number | null
}

/** POST /knowledge/search 的单条命中。 */
export interface KnowledgeHit {
  chunk_id: number
  doc_id: string
  title: string | null
  source: string | null
  chunk_no: number
  snippet: string
  score: number
  scores: KnowledgeScores
}

export interface KnowledgeSearchResponse {
  query: string
  results: KnowledgeHit[]
  retrieved_documents?: KnowledgeHit[]
  total_candidates?: number
  empty_reason?: string | null
  degraded: string[]
  note?: string | null
  strategy?: string
  embedding_model?: string | null
  reranker_model?: string | null
}

export interface KnowledgeAskResponse extends KnowledgeSearchResponse {
  answer: string
  citations: KnowledgeHit[]
  provider?: string | null
  model_name?: string | null
  error_code?: string | null
}

/** POST /knowledge/documents 的上传结果。 */
export interface KnowledgeUploadOut {
  doc_id: string
  title: string
  source: string
  chunk_count: number
  created: boolean
  duplicate: boolean
  embedding_available: boolean
  embedding_model: string | null
}

/** DELETE /knowledge/documents/{doc_id} 的删除结果。 */
export interface KnowledgeDeleteOut {
  doc_id: string
  deleted_chunks: number
}

/** POST /agents/{id}/test 的工具调用记录。 */
export interface AgentToolCall {
  tool: string
  status: string
  arguments?: Record<string, unknown>
}

/** POST /agents/{id}/test 的响应；knowledge 类型会带工具调用与检索证据。 */
export interface AgentTestResponse {
  agent_id: number
  status: string
  output: { answer?: string; citations?: KnowledgeHit[] } & Record<string, unknown>
  error?: string | null
  tool_calls?: AgentToolCall[]
  retrieval?: Partial<KnowledgeSearchResponse>
}

export const platformApiExtra = {
  events: (params: EventQuery = {}): Promise<PageResult<EventItem>> =>
    api.get<PageResult<EventItem>>('/events', {
      params: {
        ...query(params),
        ...(params.event_type ? { event_type: params.event_type } : {}),
        ...(params.severity ? { severity: params.severity } : {}),
        ...(params.status ? { status: params.status } : {}),
      },
    }),

  knowledgeDocuments: (
    params: ListQuery = {},
  ): Promise<PageResult<KnowledgeDocumentItem>> =>
    api.get<PageResult<KnowledgeDocumentItem>>('/knowledge/documents', {
      params: query(params),
    }),

  knowledgeSearch: (q: string, topK = 8): Promise<KnowledgeSearchResponse> =>
    api.post<KnowledgeSearchResponse>('/knowledge/search', {
      query: q,
      top_k: topK,
    }),

  knowledgeUpload: (file: File, title?: string): Promise<KnowledgeUploadOut> => {
    const form = new FormData()
    form.append('file', file)
    if (title) {
      form.append('title', title)
    }
    return api.post<KnowledgeUploadOut>('/knowledge/documents', form)
  },

  knowledgeDelete: (docId: string): Promise<KnowledgeDeleteOut> =>
    api.delete<KnowledgeDeleteOut>(`/knowledge/documents/${docId}`),

  knowledgeAsk: (q: string, topK = 5): Promise<KnowledgeAskResponse> =>
    api.post<KnowledgeAskResponse>('/knowledge/ask', { query: q, top_k: topK }),

  testAgent: (agentId: number, task: Record<string, unknown>): Promise<AgentTestResponse> =>
    api.post<AgentTestResponse>(`/agents/${agentId}/test`, { task }),
}
