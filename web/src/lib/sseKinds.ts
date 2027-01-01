// Generated from mendicant record_event kinds plus lifecycle event names.
// Browser EventSource only fires onmessage for unnamed events; every named
// kind below must be subscribed via addEventListener(kind, fn).
export const SSE_EVENT_KINDS: readonly string[] = [
  'approval.decided', 'approval.requested', 'approval.resolved',
  'asset.anchored', 'asset.engagement_scope_updated', 'asset.import_completed',
  'asset.imported', 'asset.updated', 'asset.upserted',
  'chat.delta_batch', 'chat.message_created', 'chat.run_cancelled',
  'chat.run_completed', 'chat.run_failed', 'chat.run_started',
  'decomposer_fallback', 'fact.created', 'fact.recorded', 'fact.retracted',
  'finding.assigned', 'finding.created', 'finding.evidence_linked',
  'finding.evidence_unlinked', 'finding.proposed', 'finding.retracted',
  'finding.updated', 'finding.verified', 'goal.created', 'goal.proven',
  'goal.updated', 'graph.changed', 'intent.claimed', 'intent.completed',
  'intent.created', 'intent.enqueued', 'intent.failed', 'intent.finished',
  'intent.interrupted', 'intent.requeued_as_new', 'llm.usage_recorded',
  'oversight.directive_answered', 'oversight.directive_consumed',
  'oversight.directive_expired', 'oversight.directive_failed',
  'oversight.directive_recorded', 'oversight.directives_expired',
  'oversight.message_sent', 'oversight.response_failed',
  'oversight.response_generated', 'plan.updated', 'planner.wake',
  'policy.emergency_stop', 'policy.stop_cleared', 'report.generated',
  'retest.cancelled', 'retest.completed', 'retest.failed', 'retest.started',
  'scope.updated', 'system.recovered', 'task.budget_warning', 'task.completed',
  'task.failed', 'task.paused', 'task.resumed', 'task.scope_updated',
  'task.started', 'task.status_changed', 'task.stopped', 'tool.finished',
  'tool.scope_blocked', 'tool.started', 'traffic.recorded',
] as const
