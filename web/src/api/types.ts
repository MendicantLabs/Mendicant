interface UserInfo {
  id: number
  username: string
  token_version?: number
}

export interface MeResponse {
  username: string
  setup_complete?: boolean
  csrf_token?: string
  user?: UserInfo
  session_expires_at?: string
}

export interface TaskItem {
  id: string
  name: string
  company: string
  objective: string
  rules_of_engagement?: string
  mode: string
  status: string
  status_reason?: string | null
  state_version: number
  concurrency: number
  network_mode: string
  scope: ScopeDict
  config?: Record<string, unknown>
  policy_revision?: number
  policy_stopped?: boolean
  autonomy_acknowledged?: boolean
  tokens_used?: number
  token_budget?: number | null
  cost_usd?: number | null
  cost_budget_usd?: number | null
  time_budget_s?: number | null
  archived?: boolean
  created_at?: string | null
  updated_at?: string | null
  coverage?: { tested: number; total: number; pct: number }
  findings_counts?: { critical: number; high: number; medium: number; low: number; [k: string]: number }
  active_workers?: number
  description?: string
  started_at?: string | null
  last_activity_at?: string | null
  [key: string]: unknown
}

interface ScopeDict {
  allowed_networks: string[]
  allowed_domains: string[]
  denied_targets: string[]
  allowed_ports?: number[] | null
  starts_at?: string | null
  ends_at?: string | null
}

export interface ApprovalItem {
  id: string
  tool_name: string
  args: Record<string, unknown>
  args_sha256?: string | null
  policy_revision?: number | null
  category?: string | null
  safety_class?: string | null
  intent_id?: string | null
  worker_id?: string | null
  summary_of_risk?: string
  status: string
  decided_by?: string | null
  decided_at?: string | null
  decided_via?: string | null
  created_at?: string | null
  engagement_id?: string | null
  task_id?: string | null
  metadata?: Record<string, unknown> & { input_schema?: Record<string, unknown>; invalidation_reason?: string }
}

export interface FindingItem {
  id: string
  title: string
  description?: string | null
  severity: string
  status: string
  engagement_id?: string | null
  task_id?: string | null
  vuln_type?: string | null
  retest_status?: string | null
  verified_by?: string | null
  verified_at?: string | null
  created_at?: string | null
  updated_at?: string | null
  cvss_score?: number | null
  asset_ids: string[]
  asset_values?: string[]
  metadata?: Record<string, unknown>
}

interface FindingEvidenceItem {
  id: string
  sha256?: string | null
  source?: string | null
  tool_name?: string
  content_preview?: string | null
  artifact_id?: string | null
  traffic_interaction_id?: number | null
}

export interface RetestItem {
  id: string
  retest_id?: string
  finding_id: string
  finding_title?: string
  status: string
  conclusion?: string | null
  context_note?: string | null
  constraints?: string | null
  notes?: string | null
  session_id?: string | null
  run_id?: string | null
  evidence_ids?: string[]
  created_at?: string | null
  finished_at?: string | null
  session_url?: string | null
  engagement_id?: string | null
  evidence_artifacts?: { id: string; tool_name: string; artifact_id?: string | null; exit_status?: string; download_url?: string | null }[]
}

export interface FindingDetail extends FindingItem {
  remediation?: string | null
  reproduction_steps?: string | null
  assets?: { id: string; value: string; node_type?: string }[]
  evidence?: FindingEvidenceItem[]
  retests?: RetestItem[]
  traffic?: { id: number; method: string; host: string; path: string; status_code?: number | null }[]
  verifications?: Record<string, unknown>[]
}

export interface LlmProfile {
  id: string
  name: string
  provider?: string
  provider_type?: string
  protocol?: string
  model: string
  base_url?: string
  temperature?: number | null
  max_tokens?: number | null
  timeout_s?: number
  max_concurrent?: number
  context_window_k?: number | null
  has_api_key?: boolean
  api_key_last4?: string | null
  api_key_env?: string | null
  auth_method?: string
  reasoning_effort?: string | null
  reasoning_budget_tokens?: number | null
  extra_params?: Record<string, unknown>
  is_default?: boolean
  is_planner_default?: boolean
  is_worker_default?: boolean
  enabled?: boolean
  health?: string | null
}

export interface LlmTestResult {
  ok: boolean
  latency_ms?: number | null
  model?: string
  tool_calling_ok?: boolean
  tool_choice_mode?: string | null
  warning?: string | null
  error_redacted?: string | null
  models?: string[]
  suggested_max_tokens?: number
}

interface LlmModelInfo {
  id: string
  label?: string | null
  supports_tools?: boolean | null
  context_window?: number | null
}

export interface LlmModelDiscoveryResult {
  ok: boolean
  models: LlmModelInfo[]
  model_ids?: string[]
  count: number
  checked_at: string
  error_redacted?: string | null
}

interface LlmCapabilityStatus {
  status: 'supported' | 'unsupported' | 'unknown' | string
  reason?: string
}

export interface LlmCapabilitiesResult {
  ok: boolean
  protocol: string
  model: string
  capabilities: Record<string, LlmCapabilityStatus>
  error_redacted?: string | null
}

export interface RoleConfigItem {
  role: string
  system_prompt: string
  prompt_is_custom: boolean
  llm_profile_id?: string | null
  max_steps?: number | null
  temperature?: number | null
  extra?: Record<string, unknown>
  estimated_tokens?: number
  updated_at?: string | null
}

export interface ChatSessionItem {
  id: string
  engagement_id?: string | null
  kind: string
  participant_role?: string | null
  participant_subject_id?: string | null
  participant_incarnation_id?: string | null
  title: string
  mode: string
  llm_profile_id?: string | null
  archived?: boolean
  active_run_id?: string | null
  updated_at?: string | null
  created_at?: string | null
}

export interface ChatMessageItem {
  id: number
  session_id?: string
  run_id?: string | null
  role: string
  content?: string | null
  payload?: {
    tool_name?: string
    tool_call_id?: string
    is_error?: boolean
    partial?: boolean
    tool_execution_id?: string | null
    artifact_id?: string | null
    conclusion?: string
    is_verdict_tool?: boolean
    exit_status?: string
    exit_code?: number | null
    timed_out?: boolean
    blocked_by_scope?: boolean
    retrieval_status?: string
    source_tool_execution_id?: string | null
    source_exit_status?: string | null
    source_exit_code?: number | null
    source_timed_out?: boolean | null
    source_blocked_by_scope?: boolean | null
    args?: Record<string, unknown>
    [key: string]: unknown
  }
  created_at?: string | null
}

export interface GraphNodeData {
  id: string
  type: string
  kind?: string
  label: string
  status?: string
  data?: Record<string, unknown>
  depth_hint?: number
}

export interface GraphEdgeData {
  src: string
  dst: string
  relation: string
  src_type?: string
  dst_type?: string
}

export interface GraphPayload {
  nodes: GraphNodeData[]
  edges: GraphEdgeData[]
  truncated?: boolean
}

export interface AssetItem {
  id: string
  node_type: string
  value: string
  label?: string
  company?: string
  in_scope?: boolean
  metadata?: Record<string, unknown>
  last_seen_at?: string | null
}

export interface TrafficSummary {
  id: number
  engagement_id?: string | null
  task_id?: string | null
  tool_execution_id?: string | null
  method: string
  scheme: string
  host: string
  port: number
  path: string
  status_code?: number | null
  duration_ms?: number | null
  created_at?: string | null
  req_truncated?: boolean
  res_truncated?: boolean
}

export interface TrafficDetail extends TrafficSummary {
  req_headers: Record<string, string>
  res_headers: Record<string, string>
  sensitive_headers_masked?: boolean
  req_body_artifact_id?: string | null
  res_body_artifact_id?: string | null
  req_body_url?: string | null
  res_body_url?: string | null
}

export interface ToolExecutionItem {
  id: string
  tool_name: string
  record_kind?: 'execution' | 'retrieval'
  exit_status: string
  exit_code?: number | null
  timed_out?: boolean
  duration_ms?: number
  diagnostics?: Record<string, unknown>
  retrieval_status?: string | null
  source_tool_execution_id?: string | null
  source_exit_status?: string | null
  source_exit_code?: number | null
  source_timed_out?: boolean | null
  source_blocked_by_scope?: boolean | null
  blocked_by_scope?: boolean
  args_display?: string | null
  target_summary?: string | null
  intent_id?: string | null
  engagement_id?: string | null
  approval_id?: string | null
  artifact_id?: string | null
  created_at?: string | null
  args?: Record<string, unknown>
  args_sha256?: string
  stderr_artifact_id?: string | null
}

export interface LlmCallItem {
  id: string
  role: string
  model?: string
  llm_profile_id?: string
  engagement_id?: string | null
  session_id?: string | null
  status: string
  latency_ms?: number | null
  created_at?: string | null
  input_tokens?: number
  output_tokens?: number
  cache_read_tokens?: number
  cost_usd?: number | null
  tool_calls?: unknown
  request?: Record<string, unknown> | null
  response?: Record<string, unknown> | null
}

export interface DashboardSummary {
  active_tasks: { running: number; paused: number; completed_today: number; total_non_archived?: number }
  confirmed_findings: { total: number; critical: number; high: number; medium: number; low: number; info?: number; pending?: number; candidate?: number }
  asset_nodes: { total: number; in_scope: number }
  tool_executions: { last_24h: number; total: number; blocked_by_scope?: number }
  token_usage: { input_tokens: number; output_tokens: number; cache_read_tokens: number; cache_hit_rate_pct?: number; cost_usd?: number | null }
  token_series: { date: string; input_tokens: number; output_tokens: number; cache_read_tokens?: number; cost_usd?: number | null }[]
  top_findings: Record<string, unknown>[]
  recent_activity: ActivityItem[]
  max_running_tasks?: number
  scope?: { mode: 'all' | 'standalone' | 'assessment'; task_id: string | null; engagement_id: string | null }
  active_assessment?: AssessmentRuntimeBrief | null
  selected_assessment?: AssessmentRuntimeBrief | null
}

interface AssessmentRuntimeBrief {
  id: string
  task_id: string
  engagement_id: string
  name: string
  status: string
  concurrency: number
  configured_workers: number
  target_workers: number
  allocated_workers: number
  executing_workers: number
  available_worker_slots: number
  worker_source: string
  elapsed_s: number
  progress: { tested: number; total: number; pct: number }
  progress_pct: number
  tokens_used: number
  cost_usd?: number | null
  created_at?: string | null
  updated_at?: string | null
  last_activity_at?: string | null
  description?: string
}

export interface ActivityItem {
  id: number
  kind: string
  engagement_id?: string | null
  session_id?: string | null
  actor?: string
  created_at?: string
  payload?: Record<string, unknown>
}
