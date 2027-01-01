import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Activity, MessageSquare, PanelRightOpen, Pause, Play, RefreshCw, ShieldAlert, Square } from 'lucide-react'
import { Link, useSearchParams } from 'react-router-dom'
import { apiGet, apiSend } from '@/api/client'
import { AssessmentGraphPanel } from '@/components/AssessmentGraphPanel'
import { useToast } from '@/components/Toaster'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { ErrorBanner, LoadingBlock, StatusPill } from '@/components/ui/common'
import { Modal } from '@/components/ui/modal'
import { cn } from '@/lib/utils'
import { ActivityInspector } from './ActivityInspector'
import { ActivityTimeline, type ActivityScope } from './ActivityTimeline'
import { AgentRoster } from './AgentRoster'
import { ConversationDrawer } from './ConversationDrawer'
import type { OversightActivity, OversightActivityEntry, OversightAgent, OversightSnapshot, OversightWorkspaceProps } from './types'
import { displayTimestamp, encodedParticipantKey, matchesParticipantParam, oversightBasePath, participantKey } from './utils'

type ControlAction = 'start' | 'pause' | 'resume' | 'stop' | 'emergency-stop'
type ConfirmAction = Extract<ControlAction, 'stop' | 'emergency-stop'>
type WorkspaceView = 'chat' | 'graph'
type ExecutionReadiness = {
  ready: boolean
  task_id?: string | null
  executor_type?: string
  image?: string | null
  image_digest?: string | null
  network_mode?: string
  errors?: { code?: string; message?: string }[]
  tools?: Record<string, { ready: boolean; reason?: string | null }>
}

const CONTROL_COPY: Record<ControlAction, { title: string; success: string }> = {
  start: { title: 'Start assessment', success: 'Assessment start requested' },
  pause: { title: 'Pause assessment', success: 'Assessment pause requested' },
  resume: { title: 'Resume assessment', success: 'Assessment resume requested' },
  stop: { title: 'Stop assessment', success: 'Assessment stop requested' },
  'emergency-stop': { title: 'Emergency stop', success: 'Emergency stop requested' },
}

const ACTIVITY_WIDTH_KEY = 'mendicant:live:activity-width'
const ACTIVITY_OPEN_KEY = 'mendicant:live:activity-open'
const MIN_ACTIVITY_WIDTH = 288
const MAX_ACTIVITY_WIDTH = 560

function storedActivityWidth(): number {
  try {
    const value = Number(window.localStorage.getItem(ACTIVITY_WIDTH_KEY))
    return Number.isFinite(value) && value >= MIN_ACTIVITY_WIDTH && value <= MAX_ACTIVITY_WIDTH ? value : 360
  } catch {
    return 360
  }
}

function storedActivityOpen(): boolean {
  try {
    return window.localStorage.getItem(ACTIVITY_OPEN_KEY) !== 'false'
  } catch {
    return true
  }
}

function activityFromEntry(agent: OversightAgent, entry: OversightActivityEntry): OversightActivity {
  return {
    id: entry.id,
    timestamp: entry.timestamp,
    kind: entry.kind,
    agent_role: agent.role,
    agent_subject_id: agent.subject_id,
    summary: entry.summary,
    details: entry.details || {},
    record_type: 'historical_record',
  }
}

function CompactConversationActivity({ agent, onInspect }: {
  agent: OversightAgent
  onInspect: (item: OversightActivity) => void
}) {
  const entries = agent.recent_activity.slice(0, 3)
  return (
    <div className="border-b border-border bg-card px-3 py-2" aria-label={`Live activity in conversation with ${agent.display_name}`}>
      <div className="flex items-center gap-2 overflow-x-auto pb-1">
        <span className="flex shrink-0 items-center gap-1.5 font-mono text-[9px] font-semibold uppercase tracking-[0.16em] text-cyan-700 dark:text-cyan-300">
          <span className="h-1.5 w-1.5 rounded-full bg-cyan-500 motion-safe:animate-pulse motion-reduce:animate-none" aria-hidden="true" />
          Live activity
        </span>
        {entries.length ? entries.map((entry) => (
          <button
            key={String(entry.id)}
            type="button"
            className="flex min-h-11 min-w-0 shrink-0 cursor-pointer items-center gap-1.5 rounded-sm border border-border bg-background px-2 text-left text-[10px] hover:border-cyan-600 hover:text-cyan-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring dark:hover:text-cyan-200 sm:min-h-8"
            onClick={() => onInspect(activityFromEntry(agent, entry))}
            aria-label={`Inspect live activity: ${entry.summary}`}
          >
            <Activity className="h-3 w-3 shrink-0 text-cyan-600 dark:text-cyan-300" aria-hidden="true" />
            <span className="max-w-56 truncate">{entry.summary}</span>
            {typeof entry.details?.exit_status === 'string' ? <StatusPill status={entry.details.exit_status} /> : null}
          </button>
        )) : <span className="text-[10px] text-muted-foreground">No activity recorded for this participant.</span>}
      </div>
    </div>
  )
}

export function OversightWorkspace({ taskId, taskName, className, secondaryContent }: OversightWorkspaceProps) {
  const qc = useQueryClient()
  const { pushToast } = useToast()
  const [searchParams, setSearchParams] = useSearchParams()
  const [confirmAction, setConfirmAction] = useState<ConfirmAction | null>(null)
  const [controlError, setControlError] = useState<string | null>(null)
  const [workspaceView, setWorkspaceView] = useState<WorkspaceView>('chat')
  const [readiness, setReadiness] = useState<ExecutionReadiness | null>(null)
  const [activityOpen, setActivityOpen] = useState(storedActivityOpen)
  const [activityWidth, setActivityWidth] = useState(storedActivityWidth)
  const [activityScope, setActivityScope] = useState<ActivityScope>('selected')
  const [inspectedActivity, setInspectedActivity] = useState<OversightActivity | null>(null)
  const triggerRefs = useRef(new Map<string, HTMLButtonElement>())
  const resizeCleanupRef = useRef<(() => void) | null>(null)
  const drawerId = `oversight-conversation-${taskId.replace(/[^a-zA-Z0-9_-]/g, '-')}`

  const oversightQ = useQuery({
    queryKey: ['oversight', taskId],
    queryFn: ({ signal }) => apiGet<OversightSnapshot>(oversightBasePath(taskId), signal),
    refetchInterval: 5000,
  })
  const agents = useMemo(() => oversightQ.data?.agents || [], [oversightQ.data?.agents])
  const selectedParam = searchParams.get('agent') || ''
  const selectedAgent = selectedParam
    ? agents.find((agent) => matchesParticipantParam(agent, selectedParam)) || null
    : agents.find((agent) => agent.role === 'coordinator') || agents[0] || null
  const selectedKey = selectedAgent ? participantKey(selectedAgent) : null

  const invalidateOversight = useCallback(async () => {
    await Promise.all([
      qc.invalidateQueries({ queryKey: ['oversight'] }),
      qc.invalidateQueries({ queryKey: ['task'] }),
      qc.invalidateQueries({ queryKey: ['tasks'] }),
      qc.invalidateQueries({ queryKey: ['approvals'] }),
      qc.invalidateQueries({ queryKey: ['dashboard'] }),
    ])
  }, [qc])

  const controlMut = useMutation({
    mutationFn: (action: ControlAction) => {
      const assessment = oversightQ.data?.assessment
      if (!assessment) throw new Error('The assessment snapshot is not ready.')
      return apiSend('POST', `/api/tasks/${encodeURIComponent(taskId)}/${action}`, {
        expected_state_version: assessment.state_version,
      })
    },
    onSuccess: async (_response, action) => {
      setConfirmAction(null)
      setControlError(null)
      pushToast({ title: CONTROL_COPY[action].success, description: taskName || oversightQ.data?.assessment.name, tone: action === 'emergency-stop' ? 'info' : 'success' })
      await invalidateOversight()
    },
    onError: (error) => {
      const message = error instanceof Error ? error.message : String(error)
      setControlError(message)
      pushToast({ title: 'Assessment control failed', description: message, tone: 'error' })
    },
  })

  const readinessMut = useMutation({
    mutationFn: () => apiSend<ExecutionReadiness>('POST', `/api/tasks/${encodeURIComponent(taskId)}/execution/readiness`, {}),
    onSuccess: (report) => {
      setReadiness(report)
      setControlError(null)
      pushToast({ title: report.ready ? 'Execution environment ready' : 'Execution environment not ready', tone: report.ready ? 'success' : 'error' })
    },
    onError: (error) => {
      const message = error instanceof Error ? error.message : String(error)
      setControlError(message)
      pushToast({ title: 'Readiness check failed', description: message, tone: 'error' })
    },
  })

  const registerTrigger = useCallback((key: string, element: HTMLButtonElement | null) => {
    if (element) triggerRefs.current.set(key, element)
    else triggerRefs.current.delete(key)
  }, [])

  const openAgent = useCallback((agent: OversightAgent, trigger?: HTMLButtonElement) => {
    const key = participantKey(agent)
    if (trigger) triggerRefs.current.set(key, trigger)
    const next = new URLSearchParams(searchParams)
    next.set('agent', encodedParticipantKey(agent))
    setWorkspaceView('chat')
    setActivityScope('selected')
    setInspectedActivity(null)
    setSearchParams(next, { preventScrollReset: true })
  }, [searchParams, setSearchParams])

  const clearInvalidSelection = useCallback(() => {
    const next = new URLSearchParams(searchParams)
    next.delete('agent')
    setWorkspaceView('chat')
    setSearchParams(next, { preventScrollReset: true })
  }, [searchParams, setSearchParams])

  const inspectActivity = useCallback((item: OversightActivity) => {
    setInspectedActivity(item)
    setActivityOpen(true)
  }, [])

  useEffect(() => {
    try { window.localStorage.setItem(ACTIVITY_WIDTH_KEY, String(activityWidth)) } catch { /* In-memory width still works. */ }
  }, [activityWidth])

  useEffect(() => {
    try { window.localStorage.setItem(ACTIVITY_OPEN_KEY, String(activityOpen)) } catch { /* In-memory state still works. */ }
  }, [activityOpen])

  useEffect(() => () => resizeCleanupRef.current?.(), [])

  useEffect(() => {
    setControlError(null)
    setConfirmAction(null)
    setWorkspaceView('chat')
    setReadiness(null)
    setInspectedActivity(null)
    setActivityScope('selected')
  }, [taskId])

  const beginActivityResize = (startX: number) => {
    resizeCleanupRef.current?.()
    const initialWidth = activityWidth
    const onMove = (event: PointerEvent) => {
      const next = Math.min(MAX_ACTIVITY_WIDTH, Math.max(MIN_ACTIVITY_WIDTH, initialWidth + startX - event.clientX))
      setActivityWidth(next)
    }
    const onUp = () => {
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', onUp)
      resizeCleanupRef.current = null
    }
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp)
    resizeCleanupRef.current = () => {
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', onUp)
      resizeCleanupRef.current = null
    }
  }

  if (oversightQ.isLoading) {
    return <div className={className} aria-label="Loading oversight"><LoadingBlock rows={4} /></div>
  }
  if (oversightQ.isError || !oversightQ.data) {
    return <div className={className}><ErrorBanner error={oversightQ.error || 'Oversight snapshot unavailable'} onRetry={() => void oversightQ.refetch()} /></div>
  }

  const { assessment, pending_approvals: pendingApprovals } = oversightQ.data
  const historical = Boolean(assessment.archived_at) || !['draft', 'starting', 'running', 'paused', 'interrupted'].includes(assessment.status)
  const primaryAction: ControlAction | null = historical
    ? null
    : assessment.status === 'draft'
      ? 'start'
      : ['paused', 'interrupted'].includes(assessment.status)
        ? 'resume'
        : assessment.status === 'running'
          ? 'pause'
          : null
  const busy = controlMut.isPending

  return (
    <section
      aria-labelledby="oversight-workspace-heading"
      className={cn('overflow-hidden rounded-lg border border-border bg-background text-foreground', className)}
      data-testid="oversight-workspace"
    >
      <header className="border-b border-border bg-card px-3 py-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <span className="h-2 w-2 rounded-full bg-cyan-500" aria-hidden="true" />
              <p className="font-mono text-[10px] font-semibold uppercase tracking-[0.18em] text-cyan-700 dark:text-cyan-300">{historical ? 'Historical oversight · read-only' : 'Live conversation · 5s sync'}</p>
              <StatusPill status={assessment.status} />
            </div>
            <h2 id="oversight-workspace-heading" className="mt-1 text-base font-semibold">{taskName || assessment.name}</h2>
            <p className="mt-0.5 truncate text-[10px] text-muted-foreground" title={oversightQ.data.snapshot_at}>
              Snapshot <time dateTime={oversightQ.data.snapshot_at}>{displayTimestamp(oversightQ.data.snapshot_at)}</time> · State version {assessment.state_version}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Live workspace controls">
            {primaryAction ? (
              <Button
                variant={primaryAction === 'start' || primaryAction === 'resume' ? 'default' : 'outline'}
                size="sm"
                className="min-h-11 sm:min-h-9"
                disabled={busy}
                onClick={() => { setControlError(null); controlMut.mutate(primaryAction) }}
              >
                {primaryAction === 'pause' ? <Pause className="mr-2 h-4 w-4" aria-hidden="true" /> : <Play className="mr-2 h-4 w-4" aria-hidden="true" />}
                {controlMut.isPending && controlMut.variables === primaryAction ? 'Submitting…' : CONTROL_COPY[primaryAction].title}
              </Button>
            ) : null}
            {workspaceView === 'graph' ? (
              <Button variant="outline" size="sm" className="min-h-11 sm:min-h-9" onClick={() => setWorkspaceView('chat')}>
                <MessageSquare className="mr-2 h-4 w-4" aria-hidden="true" />Return to chat
              </Button>
            ) : (
              <Button variant="outline" size="sm" className="min-h-11 sm:min-h-9" onClick={() => setWorkspaceView('graph')}>Attack graph</Button>
            )}
            {!activityOpen ? (
              <Button variant="outline" size="sm" className="min-h-11 sm:min-h-9" onClick={() => setActivityOpen(true)} aria-expanded={false}>
                <PanelRightOpen className="mr-2 h-4 w-4" aria-hidden="true" />Activity
              </Button>
            ) : null}
            <Button variant="ghost" size="sm" className="min-h-11 min-w-11 px-2 sm:min-h-9" onClick={() => void oversightQ.refetch()} disabled={oversightQ.isFetching} aria-label="Refresh snapshot">
              <RefreshCw className={`h-4 w-4 ${oversightQ.isFetching ? 'motion-safe:animate-spin' : ''}`} aria-hidden="true" />
            </Button>
          </div>
        </div>
        {controlError ? <p role="alert" className="mt-3 border-l-2 border-red-600 pl-3 text-xs text-red-800 dark:text-red-200">{controlError}</p> : null}
      </header>

      <div className="border-b border-border bg-card">
        <details>
          <summary className="flex min-h-11 cursor-pointer items-center justify-between gap-3 px-3 py-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
            <span className="text-xs font-medium">Execution controls &amp; readiness</span>
            <span className="font-mono text-[9px] uppercase tracking-wider text-muted-foreground">Secondary panel</span>
          </summary>
          <div className="border-t border-border p-3">
            <div className="flex flex-wrap gap-2" role="group" aria-label="Assessment execution controls">
              {!historical && ['running', 'paused', 'starting'].includes(assessment.status) ? (
                <Button variant="outline" size="sm" className="min-h-11 sm:min-h-9" disabled={busy} onClick={() => { setControlError(null); setConfirmAction('stop') }}>
                  <Square className="mr-2 h-4 w-4" aria-hidden="true" />Stop assessment
                </Button>
              ) : null}
              {!historical ? (
                <>
                  <Button variant="outline" size="sm" className="min-h-11 sm:min-h-9" disabled={readinessMut.isPending} onClick={() => { setControlError(null); readinessMut.mutate() }} data-testid="execution-readiness-button">
                    {readinessMut.isPending ? 'Checking readiness…' : 'Check execution readiness'}
                  </Button>
                  <Button variant="destructive" size="sm" className="min-h-11 sm:min-h-9" disabled={busy} onClick={() => { setControlError(null); setConfirmAction('emergency-stop') }}>
                    <ShieldAlert className="mr-2 h-4 w-4" aria-hidden="true" />Emergency stop
                  </Button>
                </>
              ) : <p role="status" className="text-xs text-muted-foreground" data-testid="oversight-historical-state">Recorded controls, conversations, evidence, and approval history are read-only.</p>}
            </div>
            {readiness ? (
              <div className="mt-3 rounded-md border border-border bg-background p-3 text-xs" data-testid="execution-readiness-report">
                <div className="flex flex-wrap items-center gap-2"><strong>Execution readiness</strong><StatusPill status={readiness.ready ? 'ready' : 'not_ready'} /></div>
                <p className="mt-2 break-all font-mono">Executor: {readiness.executor_type || 'unknown'} · Task: {readiness.task_id || taskId}</p>
                <p className="mt-1 break-all font-mono">Image: {readiness.image || 'not applicable'}</p>
                <p className="mt-1 break-all font-mono">Digest: {readiness.image_digest || 'not resolved'} · Network: {readiness.network_mode || 'unknown'}</p>
                <p className="mt-1">Available tools: {Object.values(readiness.tools || {}).filter((tool) => tool.ready).length} / {Object.keys(readiness.tools || {}).length}</p>
                {(readiness.errors || []).length > 0 ? <p className="mt-1 text-red-700 dark:text-red-300">{(readiness.errors || []).map((error) => error.code || error.message).join(', ')}</p> : null}
              </div>
            ) : null}
          </div>
        </details>
        <details className="border-t border-border">
          <summary className="flex min-h-11 cursor-pointer items-center justify-between gap-3 px-3 py-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
            <span className="text-xs font-medium">Pending approvals</span>
            <Badge variant={pendingApprovals.length ? 'high' : 'outline'}>{pendingApprovals.length}</Badge>
          </summary>
          <div className="border-t border-border p-3">
            {pendingApprovals.length ? (
              <div className="space-y-3">
                {pendingApprovals.map((approval) => (
                  <article key={approval.id} aria-label={`Oversight approval record ${approval.tool_name}`} className="border-l-2 border-amber-600 bg-card py-3 pl-3">
                    <div className="flex flex-wrap items-center gap-2">
                      <code className="font-mono text-sm font-semibold">{approval.tool_name}</code>
                      <Badge variant="secondary">{approval.category || approval.safety_class || 'tool'}</Badge>
                      <StatusPill status={approval.status} />
                    </div>
                    <p className="mt-2 text-sm leading-relaxed">{approval.summary_of_risk || `Approval required for ${approval.tool_name}.`}</p>
                    <p className="mt-2 text-xs leading-relaxed text-muted-foreground">This oversight record intentionally omits arguments. Open the informed workflow to review the exact request and decide through the existing audited controls.</p>
                    {historical ? (
                      <p className="mt-3 text-xs text-muted-foreground">Approval decisions are unavailable in historical oversight.</p>
                    ) : (
                      <Link to={`/approvals?task_id=${encodeURIComponent(taskId)}&approval=${encodeURIComponent(approval.id)}`} className="mt-3 inline-flex min-h-11 items-center rounded-md border border-border bg-background px-3 text-sm font-medium hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:min-h-9">
                        Review exact arguments and decide
                      </Link>
                    )}
                  </article>
                ))}
              </div>
            ) : <p className="text-sm text-muted-foreground">No pending approval decisions. Recorded requests will appear here when operator review is required.</p>}
          </div>
        </details>
        {secondaryContent ? (
          <details className="border-t border-border" data-testid="live-secondary-panels">
            <summary className="flex min-h-11 cursor-pointer items-center justify-between gap-3 px-3 py-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
              <span className="text-xs font-medium">Service health, budgets, workers &amp; sandbox</span>
              <span className="font-mono text-[9px] uppercase tracking-wider text-muted-foreground">Secondary panel</span>
            </summary>
            <div className="border-t border-border p-3">{secondaryContent}</div>
          </details>
        ) : null}
      </div>

      {selectedParam && !selectedAgent ? (
        <div role="alert" className="flex flex-wrap items-center justify-between gap-3 border-b border-amber-600 bg-amber-50 px-4 py-3 text-xs text-amber-950 dark:bg-amber-950/30 dark:text-amber-100">
          <span>The agent selected in the URL is not present in this assessment snapshot.</span>
          <Button variant="outline" size="sm" className="min-h-11 sm:min-h-9" onClick={clearInvalidSelection}>Use coordinator</Button>
        </div>
      ) : null}

      <div className="flex min-w-0 flex-col xl:flex-row">
        <AgentRoster
          agents={agents}
          selectedKey={selectedKey}
          drawerId={drawerId}
          onOpen={openAgent}
          onInspectActivity={(agent, entry) => inspectActivity(activityFromEntry(agent, entry))}
          registerTrigger={registerTrigger}
        />

        <main className="order-1 min-w-0 flex-1 bg-background xl:order-2" aria-label="Live primary workspace">
          {workspaceView === 'graph' ? (
            <AssessmentGraphPanel taskId={taskId} taskStatus={assessment.status} readOnly={historical} className="h-[clamp(34rem,calc(100dvh-18rem),64rem)] overflow-y-auto bg-card p-4" />
          ) : selectedAgent ? (
            <ConversationDrawer
              key={`${taskId}:${selectedKey}`}
              taskId={taskId}
              agent={selectedAgent}
              drawerId={drawerId}
              readOnly={historical}
              presentation="central"
              activitySlot={<CompactConversationActivity agent={selectedAgent} onInspect={inspectActivity} />}
            />
          ) : (
            <div className="flex h-[clamp(34rem,calc(100dvh-18rem),64rem)] items-center justify-center p-6 text-center">
              <div>
                <MessageSquare className="mx-auto h-6 w-6 text-muted-foreground" aria-hidden="true" />
                <h3 className="mt-3 text-sm font-semibold">Select a conversation participant</h3>
                <p className="mt-1 text-xs text-muted-foreground">Choose the coordinator or an assigned agent. Opening a thread does not start assessment execution.</p>
              </div>
            </div>
          )}
        </main>

        {activityOpen ? (
          <aside
            aria-label="Activity panel"
            className="relative order-2 min-w-0 shrink-0 border-t border-border bg-card xl:order-3 xl:border-l xl:border-t-0"
            style={{ '--live-activity-width': `${activityWidth}px` } as CSSProperties}
          >
            <button
              type="button"
              role="separator"
              aria-label="Resize activity panel"
              aria-orientation="vertical"
              aria-valuemin={MIN_ACTIVITY_WIDTH}
              aria-valuemax={MAX_ACTIVITY_WIDTH}
              aria-valuenow={activityWidth}
              className="absolute -left-1.5 top-0 z-10 hidden h-full w-3 cursor-col-resize focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring xl:block"
              onPointerDown={(event) => { event.preventDefault(); beginActivityResize(event.clientX) }}
              onKeyDown={(event) => {
                if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return
                event.preventDefault()
                const delta = event.key === 'ArrowLeft' ? 16 : -16
                setActivityWidth((current) => Math.min(MAX_ACTIVITY_WIDTH, Math.max(MIN_ACTIVITY_WIDTH, current + delta)))
              }}
            >
              <span className="mx-auto block h-full w-px bg-border hover:bg-cyan-500" aria-hidden="true" />
            </button>
            <div className="h-[clamp(34rem,calc(100dvh-18rem),64rem)] w-full xl:w-[var(--live-activity-width)]">
              {inspectedActivity ? (
                <ActivityInspector
                  taskId={taskId}
                  item={inspectedActivity}
                  agents={agents}
                  onClose={() => setInspectedActivity(null)}
                  onOpenParticipant={(agent) => { setInspectedActivity(null); openAgent(agent) }}
                />
              ) : (
                <ActivityTimeline
                  taskId={taskId}
                  agents={agents}
                  selectedAgent={selectedAgent}
                  scope={activityScope}
                  onScopeChange={setActivityScope}
                  onInspect={inspectActivity}
                  onCollapse={() => setActivityOpen(false)}
                />
              )}
            </div>
          </aside>
        ) : (
          <div className="order-2 flex shrink-0 items-center justify-center border-t border-border bg-card p-2 xl:order-3 xl:w-12 xl:border-l xl:border-t-0">
            <Button variant="ghost" size="sm" className="min-h-11 xl:h-32 xl:w-9 xl:px-0" onClick={() => setActivityOpen(true)} aria-label="Expand activity panel" aria-expanded={false}>
              <PanelRightOpen className="h-4 w-4 xl:mr-0" aria-hidden="true" />
              <span className="ml-2 xl:hidden">Open activity</span>
            </Button>
          </div>
        )}
      </div>

      <Modal
        open={!historical && confirmAction !== null}
        onClose={() => { if (!busy) setConfirmAction(null) }}
        persistent={busy}
        title={confirmAction === 'emergency-stop' ? 'Confirm emergency stop' : 'Confirm assessment stop'}
      >
        <p className="text-sm leading-relaxed">
          {confirmAction === 'emergency-stop'
            ? 'Emergency stop requests immediate termination of active execution for this assessment. Use this only when continued activity presents an operational or safety risk.'
            : 'Stop requests an orderly end to this assessment. Active work may not be resumable after the stop is recorded.'}
        </p>
        <p className="mt-3 text-xs text-muted-foreground">The request includes state version {assessment.state_version} to reject stale control decisions.</p>
        <div className="mt-5 flex flex-wrap justify-end gap-2">
          <Button variant="outline" className="min-h-11 sm:min-h-10" disabled={busy} onClick={() => setConfirmAction(null)}>Cancel</Button>
          <Button variant="destructive" className="min-h-11 sm:min-h-10" disabled={busy} onClick={() => { if (confirmAction) controlMut.mutate(confirmAction) }}>
            {busy ? 'Submitting…' : confirmAction === 'emergency-stop' ? 'Confirm emergency stop' : 'Confirm stop'}
          </Button>
        </div>
      </Modal>
    </section>
  )
}

