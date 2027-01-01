import { useId } from 'react'
import { useQuery } from '@tanstack/react-query'
import { apiGet } from '@/api/client'
import type { ToolExecutionItem } from '@/api/types'
import { Button } from '@/components/ui/button'
import { JsonBlock, StatusPill } from '@/components/ui/common'
import { LabeledFields } from './LabeledFields'
import type { OversightActivity, OversightAgent } from './types'
import { displayTimestamp, participantKey, roleLabel } from './utils'

type ToolExecutionDetail = ToolExecutionItem & {
  args?: Record<string, unknown>
  artifact?: {
    artifact_id?: string | null
    sha256?: string | null
    size_bytes?: number | null
  } | null
  output_preview?: string | null
  traffic_ids?: (string | number)[]
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function hasContent(value: unknown): boolean {
  if (value === null || value === undefined || value === '') return false
  if (Array.isArray(value)) return value.length > 0
  if (isRecord(value)) return Object.keys(value).length > 0
  return true
}

function presentFields(value: Record<string, unknown>): Record<string, unknown> {
  return Object.fromEntries(Object.entries(value).filter(([, entry]) => entry !== undefined && entry !== null))
}

function ExecutionDetail({ taskId, detail }: { taskId: string; detail: ToolExecutionDetail }) {
  const redactedArgs = detail.args ?? detail.args_display
  const diagnostics = detail.diagnostics
  const sourceFields = presentFields({
    source_tool_execution_id: detail.source_tool_execution_id,
    source_exit_status: detail.source_exit_status,
    source_exit_code: detail.source_exit_code,
    source_timed_out: detail.source_timed_out,
    source_blocked_by_scope: detail.source_blocked_by_scope,
  })
  const artifactFields = presentFields({
    artifact_id: detail.artifact?.artifact_id ?? detail.artifact_id,
    sha256: detail.artifact?.sha256,
    size_bytes: detail.artifact?.size_bytes,
  })
  const trafficIds = Array.isArray(detail.traffic_ids)
    ? detail.traffic_ids.filter((id): id is string | number => (typeof id === 'string' && id.length > 0) || typeof id === 'number')
    : []

  return (
    <div className="mt-4 space-y-4 border-t border-border pt-4" data-testid="activity-execution-detail">
      <div>
        <h4 className="font-mono text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">Tool execution evidence</h4>
        <div className="mt-2 flex flex-wrap items-center gap-2 text-xs">
          {detail.record_kind === 'retrieval' || detail.retrieval_status ? (
            <span data-testid="retrieval-outcome-badge">Retrieval <StatusPill status={detail.retrieval_status || detail.exit_status} /></span>
          ) : detail.exit_status ? <span data-testid="execution-outcome-badge">Execution <StatusPill status={detail.exit_status} /></span> : null}
          {detail.source_exit_status ? (
            <span data-testid="source-outcome-badge">Source <StatusPill status={detail.source_exit_status} /></span>
          ) : null}
        </div>
        <div className="mt-3">
          <LabeledFields value={{
            tool_name: detail.tool_name,
            exit_code: detail.exit_code,
            timed_out: detail.timed_out,
            duration_ms: detail.duration_ms,
            blocked_by_scope: detail.blocked_by_scope,
          }} />
        </div>
      </div>

      <section aria-labelledby="activity-redacted-inputs-heading">
        <h4 id="activity-redacted-inputs-heading" className="mb-2 text-xs font-semibold">Redacted inputs / arguments</h4>
        {hasContent(redactedArgs)
          ? <JsonBlock value={redactedArgs} maxHeight="220px" />
          : <p className="text-xs text-muted-foreground">No redacted inputs or arguments recorded.</p>}
      </section>

      <section aria-labelledby="activity-diagnostics-heading">
        <h4 id="activity-diagnostics-heading" className="mb-2 text-xs font-semibold">Diagnostics and errors</h4>
        {hasContent(diagnostics)
          ? <LabeledFields value={diagnostics} />
          : <p className="text-xs text-muted-foreground">No diagnostics or errors recorded.</p>}
      </section>

      <section aria-labelledby="activity-output-heading">
        <h4 id="activity-output-heading" className="mb-2 text-xs font-semibold">Output preview</h4>
        {typeof detail.output_preview === 'string' && detail.output_preview.length > 0
          ? <pre className="max-h-80 overflow-auto whitespace-pre-wrap break-words rounded-md border border-border bg-muted p-3 font-mono text-xs">{detail.output_preview}</pre>
          : <p className="text-xs text-muted-foreground">No output preview is available for this execution.</p>}
      </section>

      {Object.keys(sourceFields).length > 0 ? (
        <section aria-labelledby="activity-source-outcome-heading" className="rounded-md border border-border p-3">
          <h4 id="activity-source-outcome-heading" className="text-xs font-semibold">Source execution outcome</h4>
          {detail.source_exit_status ? <div className="mt-2 text-xs">Source <StatusPill status={detail.source_exit_status} /></div> : null}
          <div className="mt-3"><LabeledFields value={sourceFields} /></div>
        </section>
      ) : null}

      <section aria-labelledby="activity-artifact-heading">
        <h4 id="activity-artifact-heading" className="mb-2 text-xs font-semibold">Artifact evidence metadata</h4>
        {Object.keys(artifactFields).length > 0
          ? <LabeledFields value={artifactFields} />
          : <p className="text-xs text-muted-foreground">No artifact metadata recorded.</p>}
        <p className="mt-2 text-xs text-muted-foreground">Raw artifact downloads are not exposed in oversight activity.</p>
      </section>

      <section aria-labelledby="activity-traffic-heading">
        <h4 id="activity-traffic-heading" className="mb-2 text-xs font-semibold">Traffic evidence</h4>
        {trafficIds.length > 0 ? (
          <ul className="space-y-2">
            {trafficIds.map((id, index) => (
              <li key={`${String(id)}-${index}`}>
                <a
                  className="inline-flex min-h-11 items-center rounded-md border border-border px-3 text-xs font-medium underline hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:min-h-9"
                  href={`/tasks/${encodeURIComponent(taskId)}?tab=traffic&interaction=${encodeURIComponent(String(id))}`}
                >
                  Open traffic interaction {String(id)}
                </a>
              </li>
            ))}
          </ul>
        ) : <p className="text-xs text-muted-foreground">No traffic interactions recorded.</p>}
      </section>
    </div>
  )
}

export function ActivityInspector({ taskId, item, agents, onClose, onOpenParticipant }: {
  taskId: string
  item: OversightActivity
  agents: OversightAgent[]
  onClose: () => void
  onOpenParticipant: (agent: OversightAgent) => void
}) {
  const headingId = useId()
  const candidateId = item.details.tool_execution_id
  const toolExecutionId = typeof candidateId === 'string' && candidateId.trim().length > 0 ? candidateId : null
  const executionQ = useQuery({
    queryKey: ['oversight', 'activity', 'tool-execution', taskId, toolExecutionId],
    queryFn: ({ signal }) => apiGet<ToolExecutionDetail>(`/api/tool-executions/${encodeURIComponent(toolExecutionId || '')}`, signal),
    enabled: toolExecutionId !== null,
  })
  const detail = executionQ.data?.engagement_id === taskId ? executionQ.data : null
  const participant = agents.find((agent) => participantKey(agent) === `${item.agent_role || ''}:${item.agent_subject_id || ''}`)

  return (
    <section aria-labelledby={headingId} className="h-full min-w-0 overflow-y-auto border-l-2 border-cyan-700/60 bg-card p-4 text-sm" data-testid="activity-inspector">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="font-mono text-[10px] font-semibold uppercase tracking-[0.18em] text-cyan-700 dark:text-cyan-300">Historical record</p>
          <h3 id={headingId} className="mt-1 text-base font-semibold">Activity inspector</h3>
        </div>
        <Button type="button" variant="ghost" size="sm" className="min-h-11 sm:min-h-9" onClick={onClose}>Close inspector</Button>
      </div>

      <div className="mt-3">
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          <code>{item.kind}</code>
          <time dateTime={item.timestamp || undefined}>{displayTimestamp(item.timestamp)}</time>
        </div>
        <p className="mt-2 break-words font-medium leading-relaxed">{item.summary}</p>
        <p className="mt-1 text-xs text-muted-foreground">
          {roleLabel(item.agent_role)}{item.agent_subject_id ? ` · ${item.agent_subject_id}` : ''}
        </p>
      </div>

      <div className="mt-4">
        <h4 className="mb-2 font-mono text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">Recorded details</h4>
        <LabeledFields value={item.details} />
      </div>

      {participant ? (
        <Button type="button" variant="outline" size="sm" className="mt-3 min-h-11 sm:min-h-9" onClick={() => onOpenParticipant(participant)}>
          Open participant conversation
        </Button>
      ) : null}

      {toolExecutionId && executionQ.isLoading ? <p role="status" className="mt-4 text-xs text-muted-foreground">Loading execution detail…</p> : null}
      {toolExecutionId && executionQ.isError ? (
        <div role="alert" className="mt-4 border-l-2 border-red-600 pl-3 text-sm">
          <p className="font-medium">Execution detail unavailable</p>
          <p className="mt-1 text-xs text-muted-foreground">{executionQ.error instanceof Error ? executionQ.error.message : 'The execution detail could not be loaded.'}</p>
          <Button type="button" variant="outline" size="sm" className="mt-3 min-h-11 sm:min-h-9" onClick={() => void executionQ.refetch()}>Retry execution detail</Button>
        </div>
      ) : null}
      {toolExecutionId && executionQ.isSuccess && !detail ? (
        <p role="alert" className="mt-4 border-l-2 border-amber-600 pl-3 text-xs">Execution detail is unavailable for this assessment.</p>
      ) : null}
      {detail ? <ExecutionDetail taskId={taskId} detail={detail} /> : null}
    </section>
  )
}
