import { api } from './http'

export interface ModelConfigItem {
  id: number
  name: string
  model_type: string
  provider: string
  model_name: string
  base_url?: string | null
  has_api_key: boolean
  status: string
  params?: Record<string, unknown>
  created_at?: string | null
  updated_at?: string | null
}

export interface ModelConfigPayload {
  name: string
  model_type: string
  provider: string
  model_name: string
  base_url?: string
  api_key?: string
  params?: Record<string, unknown>
}

export interface ModelConfigListResult {
  items: ModelConfigItem[]
  total: number
  page: number
  size: number
}

export interface ModelTestResult {
  ok: boolean
  latency_ms: number
  error_code?: string
  model?: string
}

export const listModels = () => api.get<ModelConfigListResult>('/models')
export const createModel = (payload: ModelConfigPayload) =>
  api.post<ModelConfigItem>('/models', payload)
export const updateModel = (id: number, payload: Partial<ModelConfigPayload>) =>
  api.patch<ModelConfigItem>(`/models/${id}`, payload)
export const testModel = (id: number) =>
  api.post<ModelTestResult>(`/models/${id}/test`)
