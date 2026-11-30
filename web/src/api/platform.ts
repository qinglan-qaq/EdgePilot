import { api } from '@/api/http'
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
