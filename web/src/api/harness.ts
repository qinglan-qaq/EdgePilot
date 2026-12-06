import { api } from '@/api/http'

/** Harness 运行状态；后端与控制面使用同一组大写枚举。未知值原样保留。 */
export type HarnessRunStatus =
  | 'INIT'
  | 'PLANNING'
  | 'EXECUTING_TOOL'
  | 'OBSERVING'
  | 'INTERRUPTED'
  | 'WAITING_APPROVAL'
  | 'COMPLETED'
  | 'FAILED'
  | (string & {})

/** GET /harness/runs/{id} 的运行投影。 */
export interface HarnessRun {
  run_id: string
  workspace_id: string
  trace_id: string
  status: HarnessRunStatus
  current_step_id?: string | null
  budget?: Record<string, unknown> | null
  workspace_commit?: string | null
  updated_at: string | null
  [key: string]: unknown
}

/** Span 类型与状态；后端按控制面字段透传，不做二次映射。 */
export type HarnessSpanType =
  | 'LLM_CALL'
  | 'TOOL_EXEC'
  | 'STATE_TRANSITION'
  | 'SYNC_EVENT'
  | 'INTERRUPT'
  | 'MERGE_VERIFY'
  | (string & {})

/** Trace 树节点；children 由后端递归返回。 */
export interface HarnessSpan {
  span_id: string
  parent_span_id: string | null
  type: HarnessSpanType
  name: string
  status: string
  start_time: string
  end_time: string
  workspace_commit_before?: string | null
  workspace_commit_after?: string | null
  children: HarnessSpan[]
  [key: string]: unknown
}

/** GET /harness/runs/{id}/trace 的响应。 */
export interface HarnessTrace {
  trace_id: string
  manifest: Record<string, unknown>
  tree: HarnessSpan[]
  [key: string]: unknown
}

/** 工作区 checkpoint；缺失字段保持可选，不伪造。 */
export interface WorkspaceCheckpoint {
  step_id?: string | null
  commit_hash?: string | null
  created_at?: string | null
  noop?: boolean | null
  [key: string]: unknown
}

export interface HarnessCheckpointList {
  checkpoints: WorkspaceCheckpoint[]
  [key: string]: unknown
}

/** GET /harness/runs/{id}/workspace/diff 的响应；diff 可能被后端截断。 */
export interface HarnessDiff {
  diff: string
  truncated?: boolean | null
  [key: string]: unknown
}

/** POST /harness/runs/{id}/replay 的回放报告。 */
export interface ReplayResult {
  trace_id: string
  mode: string
  status: string
  final_state: string
  final_workspace_commit?: string | null
  tool_calls?: number | null
  tool_errors?: number | null
  total_tokens?: number | null
  duration_ms?: number | null
  recovery_ms?: number | null
  mismatches?: Array<Record<string, unknown>> | null
  [key: string]: unknown
}

/** 读取 Harness 运行投影。 */
export function getHarnessRun(id: string): Promise<HarnessRun> {
  return api.get<HarnessRun>(`/harness/runs/${encodeURIComponent(id)}`)
}

/** 读取 Harness trace（manifest + span 树）。 */
export function getHarnessTrace(id: string): Promise<HarnessTrace> {
  return api.get<HarnessTrace>(`/harness/runs/${encodeURIComponent(id)}/trace`)
}

/** 读取两个 commit 之间的 unified diff。 */
export function getHarnessDiff(
  id: string,
  fromHash: string,
  toHash: string,
): Promise<HarnessDiff> {
  return api.get<HarnessDiff>(`/harness/runs/${encodeURIComponent(id)}/workspace/diff`, {
    params: { from_hash: fromHash, to_hash: toHash },
  })
}

/** 列出工作区 checkpoint。 */
export function listHarnessCheckpoints(
  workspaceId: string,
): Promise<HarnessCheckpointList> {
  return api.get<HarnessCheckpointList>(
    `/harness/workspaces/${encodeURIComponent(workspaceId)}/checkpoints`,
  )
}

/** 回滚到指定 step 的 checkpoint。 */
export function rollbackHarnessCheckpoint(
  workspaceId: string,
  stepId: string,
): Promise<Record<string, unknown>> {
  return api.post<Record<string, unknown>>(
    `/harness/workspaces/${encodeURIComponent(workspaceId)}/rollback`,
    { step_id: stepId },
  )
}

/** 按 Mock / Live 模式回放运行；LLM 默认使用录制结果。 */
export function replayHarnessRun(
  id: string,
  mode: string,
  llmMode = 'recorded',
): Promise<ReplayResult> {
  return api.post<ReplayResult>(`/harness/runs/${encodeURIComponent(id)}/replay`, {
    mode,
    llm_mode: llmMode,
  })
}
