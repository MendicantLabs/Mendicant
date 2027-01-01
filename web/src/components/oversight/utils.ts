import type { OversightAgent, OversightConversation, OversightConversationHistory, OversightRole } from './types'

export function participantKey(agent: Pick<OversightAgent, 'role' | 'subject_id'>): string {
  return `${agent.role}:${agent.subject_id}`
}

export function encodedParticipantKey(agent: Pick<OversightAgent, 'role' | 'subject_id'>): string {
  return encodeURIComponent(participantKey(agent))
}

export function matchesParticipantParam(agent: OversightAgent, value: string): boolean {
  const key = participantKey(agent)
  if (value === key || value === encodedParticipantKey(agent)) return true
  try {
    return decodeURIComponent(value) === key
  } catch {
    return false
  }
}

export function roleLabel(role: OversightRole | string | null | undefined): string {
  switch (role) {
    case 'worker': return 'Worker'
    case 'retester': return 'Retester'
    case 'reporter': return 'Report writer'
    case 'coordinator': return 'Coordinator'
    default: return role || 'System'
  }
}

export function oversightBasePath(taskId: string): string {
  return `/api/tasks/${encodeURIComponent(taskId)}/oversight`
}

export function oversightDraftKey(taskId: string, role: OversightRole, subjectId: string): string {
  return `mendicant:oversight:draft:${encodeURIComponent(taskId)}:${role}:${encodeURIComponent(subjectId)}`
}

export function readDraft(storageKey: string): string {
  try {
    return window.localStorage.getItem(storageKey) || ''
  } catch {
    return ''
  }
}

export function writeDraft(storageKey: string, value: string): void {
  try {
    if (value) window.localStorage.setItem(storageKey, value)
    else window.localStorage.removeItem(storageKey)
  } catch {
    // Storage can be unavailable in private browsing; the in-memory draft still works.
  }
}

export function unwrapConversation(
  response: OversightConversation | { conversation: OversightConversation },
): OversightConversation {
  if ('conversation' in response) return response.conversation
  return response
}

export function validConversationHistory(value: OversightConversationHistory): OversightConversationHistory {
  if (!value || !value.conversation || !Array.isArray(value.messages)) {
    throw new Error('The conversation response was incomplete. Please retry.')
  }
  return value
}

export function displayTimestamp(value: string | null | undefined): string {
  if (!value) return 'Not recorded'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

export function relativeTimestamp(value: string | null | undefined): string {
  if (!value) return 'No heartbeat recorded'
  const time = new Date(value).getTime()
  if (Number.isNaN(time)) return value
  const seconds = Math.max(0, Math.floor((Date.now() - time) / 1000))
  if (seconds < 60) return `${seconds}s ago`
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes}m ago`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours}h ago`
  return `${Math.floor(hours / 24)}d ago`
}

export function humanLabel(value: string): string {
  const label = value.replace(/[_-]+/g, ' ').replace(/([a-z])([A-Z])/g, '$1 $2').trim()
  return label ? label.charAt(0).toUpperCase() + label.slice(1) : 'Value'
}
