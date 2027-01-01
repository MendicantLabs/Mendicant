import type { ReactNode } from 'react'

export type OversightRole = 'worker' | 'retester' | 'reporter' | 'coordinator'
type ConversationMode = 'read_only' | 'direct' | 'directive'
export type DeliveryStatus = 'processing' | 'delivered' | 'failed' | 'recorded' | 'queued' | 'consumed' | 'answered' | 'expired'

interface OversightAssessment {
  id: string
  name: string
  status: string
  objective: string
  state_version: number
  [key: string]: unknown
}

export interface OversightActivityEntry {
  id: string | number
  summary: string
  kind: string
  timestamp: string | null
  record_type?: 'historical_record'
  record_id?: string | number
  details?: Record<string, unknown>
}

interface OversightBlocker {
  kind: string
  record_id: string | number
  summary: string
}

interface OversightRuntime {
  present: boolean
  state: string
  source: string
}

export interface OversightAgent {
  role: OversightRole
  subject_id: string
  display_name: string
  assigned_objective: string | null
  resolved_model_name: string | null
  runtime: OversightRuntime | null
  runtime_state: string
  heartbeat_at: string | null
  current_state: Record<string, unknown>
  incarnation_id?: string | null
  identity?: {
    name: string
    role: OversightRole
    subject_id: string
    incarnation_id?: string | null
  }
  blockers: OversightBlocker[]
  recent_activity: OversightActivityEntry[]
  conversation_mode: ConversationMode
}

interface OversightApprovalRecord {
  id: string
  tool_name: string
  status: string
  category?: string | null
  safety_class?: string | null
  summary_of_risk?: string
  created_at?: string | null
  policy_revision?: number | null
  intent_id?: string | null
  worker_id?: string | null
  engagement_id?: string | null
  task_id?: string | null
}

export interface OversightSnapshot {
  assessment: OversightAssessment
  agents: OversightAgent[]
  pending_approvals: OversightApprovalRecord[]
  snapshot_at: string
}

export interface OversightConversation {
  id: string | number
  task_id: string
  assessment_id: string
  role: OversightRole
  subject_id: string
  conversation_mode: ConversationMode
  participant_incarnation_id?: string | null
  created_at: string
  updated_at: string
  created?: boolean
  title?: string
}

interface MessageProvenance {
  snapshot_at?: string
  sources?: unknown[]
  directive_id?: string | null
  incarnation_id?: string | null
}

export interface OversightMessage {
  id: string | number
  role: 'user' | 'assistant' | 'system'
  kind: 'operator_message' | 'generated_status' | 'direct_response' | 'historical_record' | 'worker_directive_response'
  content: string
  delivery_status: DeliveryStatus
  status_detail?: string | null
  provenance: MessageProvenance | null
  record_type?: 'historical_record'
  created_at: string
  updated_at?: string
}

export interface OversightConversationHistory {
  conversation: OversightConversation
  messages: OversightMessage[]
  has_more?: boolean
  next_before_id?: number | null
  limit?: number
}

export interface OversightMessageSendResponse extends OversightConversationHistory {
  operator_message?: OversightMessage
  assistant_message?: OversightMessage
  delivery_status?: DeliveryStatus
  delivery_state?: { status: DeliveryStatus; status_detail?: string | null }
  directive_id?: string
  directive?: { id: string; state: DeliveryStatus; target_incarnation_id?: string | null }
  error?: { code?: string; message?: string } | string | null
}

export interface OversightActivity {
  id: string | number
  timestamp: string | null
  kind: string
  agent_role: OversightRole | string | null
  agent_subject_id: string | null
  summary: string
  details: Record<string, unknown>
  record_type: 'historical_record'
}

export interface OversightActivityPage {
  items: OversightActivity[]
  total: number
}

export interface OversightWorkspaceProps {
  taskId: string
  taskName?: string
  className?: string
  secondaryContent?: ReactNode
}
