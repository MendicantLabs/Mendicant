import { ReviewChat, type ReviewTarget } from '@/components/ReviewChat'
import { ActivityMonitor } from '@/components/ActivityMonitor'
import { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Pencil, X } from 'lucide-react'
import { apiGet, apiSend, type Page } from '@/api/client'
import type { ApprovalItem, RetestItem, TaskItem } from '@/api/types'
import { fmtCost, fmtNum, fmtTime } from '@/lib/format'
import { useToast } from '@/components/Toaster'
import { ApprovalCard } from '@/components/ApprovalCard'
import { useAssessment } from '@/components/AssessmentContext'
import { AssessmentGraphPanel } from '@/components/AssessmentGraphPanel'
import { AssignmentDetailsModal } from '@/components/AssignmentDetailsModal'
import { ImportAssetsModal } from '@/components/ImportAssetsModal'
import { OversightWorkspace } from '@/components/oversight/OversightWorkspace'
import { ReportBuilder } from '@/components/ReportBuilder'
import { Button } from '@/components/ui/button'
import { Field, Input, Select, Textarea } from '@/components/ui/controls'
import { EmptyState, ErrorBanner, JsonBlock, LoadingBlock, StatusPill } from '@/components/ui/common'
import { Modal } from '@/components/ui/modal'
import { ChatPanel } from './ChatPage'
import { FindingsPanel } from './FindingsPage'
import { TrafficPanel } from './TrafficPage'
import { WorkspaceBrowser } from './WorkspacePage'

const TABS: { slug: string; label: string }[] = [
  { slug: 'overview', label: 'Overview' },
  { slug: 'agents', label: 'Agent workspace' },
  { slug: 'graph', label: 'Graph & lineage' },
  { slug: 'coverage', label: 'Coverage' },
  { slug: 'assets', label: 'Assets' },
  { slug: 'findings', label: 'Findings' },
  { slug: 'retests', label: 'Retests' },
  { slug: 'approvals', label: 'Approvals' },
  { slug: 'traces', label: 'Traces' },
  { slug: 'traffic', label: 'Traffic' },
  { slug: 'plan', label: 'Plan & goals' },
  { slug: 'workspace', label: 'Workspace' },
  { slug: 'report', label: 'Report' },
]

const sections = [
  {title:'Live', tabs:['overview','agents','approvals','workspace']},
  {title:'Plan', tabs:['plan']},
  {title:'Evidence', tabs:['findings','assets','graph','coverage','retests']},
  {title:'History', tabs:['traces','traffic']},
  {title:'Report', tabs:['report']},
]

interface IntentRow {
  goal_id?: string
  id: string
  instruction?: string
  title?: string
  status?: string
  priority?: number
  worker_id?: string | null
  attempts?: number
  created_at?: string
}

interface OverviewData {
  coverage?: { coverage_pct?: number; pct?: number; tested?: number; tested_count?: number; total?: number; in_scope_total?: number; in_progress_count?: number; untested_count?: number; assets?: Record<string, unknown>[] }
  queue_counts?: Record<string, number>
  workers?: Record<string, unknown>[]
  worker_allocation?: { configured?: number; configured_workers?: number; allocated?: number; allocated_workers?: number; executing?: number; executing_workers?: number; available_slots?: number; target?: number; source?: string }
  budget?: { tokens_used?: number; token_budget?: number | null; cost_usd?: number | null; cost_budget_usd?: number | null; elapsed_s?: number }
  sandbox?: { state?: string; image?: string | null }
  emergency_stop?: boolean
  [key: string]: unknown
}

interface ExecutionReadiness {
  ready: boolean
  task_id?: string | null
  executor_type?: string
  image?: string | null
  resolved_image?: string | null
  image_digest?: string | null
  network_mode?: string
  available_tools?: string[]
  errors?: { code?: string; message?: string }[]
  tools?: Record<string, { ready: boolean; reason?: string | null }>
}

function TaskRetestsTab({ taskId, review }: { taskId: string; review:(target:ReviewTarget)=>void }) {
  const qc = useQueryClient()
  const { pushToast } = useToast()
  const q = useQuery({ queryKey: ['retests', 'task', taskId], queryFn: () => apiGet<{ items: RetestItem[] }>(`/api/tasks/${encodeURIComponent(taskId)}/retests`) })
  const items = q.data?.items || []

  return (
    <div className="space-y-3">
      {q.isLoading ? <LoadingBlock /> : null}
      {items.length === 0 && q.data ? <EmptyState title="No retests for this task yet" description="Run a one-click retest from the Findings tab." /> : null}
      {items.length > 0 ? (
        <div className="overflow-x-auto rounded-lg border border-border bg-card">
          <table className="w-full text-left text-sm">
            <thead className="border-b border-border bg-muted/50 text-xs text-muted-foreground"><tr><th className="px-3 py-2">Finding title</th><th className="px-3 py-2">Conclusion</th><th className="px-3 py-2">Started</th><th className="px-3 py-2">Duration</th><th className="px-3 py-2">Session</th><th className="px-3 py-2">Action</th></tr></thead>
            <tbody>
              {items.map((r) => {
                const dur = r.created_at ? Math.max(0, Math.round(((r.finished_at ? new Date(r.finished_at).getTime() : Date.now()) - new Date(r.created_at).getTime()) / 1000)) : 0
                return (
                  <tr key={r.id} className="border-b border-border last:border-0">
                    <td className="px-3 py-2 text-sm">{r.finding_title || r.finding_id}</td>
                    <td className="px-3 py-2"><StatusPill status={r.conclusion || r.status} /></td>
                    <td className="px-3 py-2 text-xs text-muted-foreground">{fmtTime(r.created_at)}</td>
                    <td className="px-3 py-2 text-xs">{dur}s</td>
                    <td className="px-3 py-2 text-xs"><Button size="sm" variant="outline" onClick={()=>review({role:'retester',subject:r.id,title:'Retest · '+(r.finding_title || r.finding_id),session:r.session_id})}>Retest Q&A</Button></td>
                    <td className="px-3 py-2">
                      {r.status === 'running' ? (
                        <Button size="sm" variant="outline" onClick={() => apiSend('POST', `/api/retests/${r.id}/cancel`, {}).then(() => void qc.invalidateQueries({ queryKey: ['retests'] })).catch((e) => pushToast({ title: String(e), tone: 'error' }))}>Cancel</Button>
                      ) : null}
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      ) : null}
    </div>
  )
}

export function TaskDetailPage() {
  const { taskId = '' } = useParams()
  return <AssessmentDetail key={taskId} taskId={taskId}/>
}

function AssessmentDetail({taskId}:{taskId:string}) {
  const [searchParams, setSearchParams] = useSearchParams()
  const tabParam = searchParams.get('tab') || 'overview'
  const chatOpen = tabParam === 'chat' || searchParams.get('chat') === 'open'
  const [review,setReview] = useState<ReviewTarget|null>(null)
  const [visitedChat, setVisitedChat] = useState(chatOpen)
  const closeChat = useRef<HTMLButtonElement>(null)
  const chatReturnFocus = useRef<HTMLElement | null>(null)
  const taskNav = useRef<HTMLElement | null>(null)
  const wasChatOpen = useRef(chatOpen)
  const toggleChat = (open: boolean) => {
    if (open && !chatOpen) {
      const active = document.activeElement
      chatReturnFocus.current = active instanceof HTMLElement ? active : null
    }
    const next = new URLSearchParams(searchParams)
    if (tabParam === 'chat') next.set('tab', 'overview')
    if (open) next.set('chat', 'open')
    else next.delete('chat')
    setSearchParams(next, { replace: true })
  }
  useEffect(() => {
    const previouslyOpen = wasChatOpen.current
    wasChatOpen.current = chatOpen
    if (!chatOpen) {
      if (previouslyOpen) {
        const returnTarget = chatReturnFocus.current
        const fallback = taskNav.current?.querySelector<HTMLElement>('button:not([disabled])')
        requestAnimationFrame(() => {
          const target = returnTarget?.isConnected ? returnTarget : fallback
          target?.focus({ preventScroll: true })
        })
      }
      return
    }
    setVisitedChat(true)
    closeChat.current?.focus({ preventScroll: true })
  }, [chatOpen])
  const activeTab = tabParam !== 'chat' && TABS.some((t) => t.slug === tabParam) ? tabParam : 'overview'
  const traceIntentId = activeTab === 'traces' ? searchParams.get('intent_id') : null
  const qc = useQueryClient()
  const { pushToast } = useToast()
  const { selection, setSelection } = useAssessment()

  const [renameOpen, setRenameOpen] = useState(false)
  const [newName, setNewName] = useState('')
  const [scopeOpen, setScopeOpen] = useState(false)
  const [scopeText, setScopeText] = useState('')
  const [autoModeOpen, setAutoModeOpen] = useState(false)
  const [autoAck, setAutoAck] = useState(false)
  const [modeChoice, setModeChoice] = useState<'recon' | 'guided' | 'auto'>('guided')
  const [intentId, setIntentId] = useState<string | null>(null)
  useEffect(() => {
    if (traceIntentId) setIntentId(traceIntentId)
  }, [traceIntentId])
  const closeIntent = () => {
    setIntentId(null)
    if (!searchParams.has('intent_id')) return
    const next = new URLSearchParams(searchParams)
    next.delete('intent_id')
    setSearchParams(next, { replace: true })
  }
  const [importOpen, setImportOpen] = useState(false)
  const [anchorOpen, setAnchorOpen] = useState(false)
  const [anchorValue, setAnchorValue] = useState('')
  const [anchorType, setAnchorType] = useState('domain')
  const [goalTitle, setGoalTitle] = useState('')
  const [addGoalOpen, setAddGoalOpen] = useState(false)
  const [scaleConcurrency, setScaleConcurrency] = useState('4')
  const [scalingBusy, setScalingBusy] = useState(false)
  const [pendingTaskAction, setPendingTaskAction] = useState<string | null>(null)
  const pendingTaskActionRef = useRef<string | null>(null)
  const section = sections.find(g=>g.tabs.includes(activeTab)) || sections[0]
  const [proof,setProof] = useState<{goal:string; ids:string} | null>(null)
  const [savingProof,setSavingProof] = useState(false)

  const taskQ = useQuery({ queryKey: ['task', taskId], refetchInterval: 5000, queryFn: () => apiGet<TaskItem>(`/api/tasks/${encodeURIComponent(taskId)}`) })
  const overviewQ = useQuery({ queryKey: ['overview', taskId], refetchInterval: 5000, queryFn: () => apiGet<OverviewData>(`/api/tasks/${encodeURIComponent(taskId)}/overview`), enabled: Boolean(taskId) })
  const serviceReadyQ = useQuery({
    queryKey: ['readiness'],
    queryFn: ({ signal }) => apiGet<{ ready: boolean }>('/api/ready', signal),
    enabled: activeTab === 'overview',
    refetchInterval: 30000,
  })
  const proxyStatusQ = useQuery({
    queryKey: ['proxy', 'status'],
    queryFn: ({ signal }) => apiGet<{ configured: boolean; ok: boolean }>('/api/proxy/status', signal),
    enabled: activeTab === 'overview',
    refetchInterval: 30000,
  })
  const intentsQ = useQuery({
    queryKey: ['task', taskId, 'intents'],
    queryFn: () => apiGet<Page<IntentRow>>(`/api/tasks/${encodeURIComponent(taskId)}/intents?limit=100`),
    enabled: ['overview','traces','plan'].includes(activeTab), refetchInterval: 5000,
  })
  const pendingApprovalsQ = useQuery({
    queryKey: ['approvals', 'task', taskId], refetchInterval: 10000,
    queryFn: () => apiGet<Page<ApprovalItem>>(`/api/approvals?status=pending&limit=50&task_id=${encodeURIComponent(taskId)}`),
  })
  const historyApprovalsQ = useQuery({
    queryKey: ['approvals', 'task-history', taskId],
    queryFn: () => apiGet<Page<ApprovalItem>>(`/api/approvals?status=approved,rejected&limit=20&task_id=${encodeURIComponent(taskId)}`),
    enabled: activeTab === 'approvals',
  })
  const goalsQ = useQuery({
    queryKey: ['task', taskId, 'goals'],
    queryFn: () => apiGet<Page<Record<string, unknown>>>(`/api/tasks/${encodeURIComponent(taskId)}/goals`),
    enabled: activeTab === 'plan', refetchInterval: 10000,
  })
  const planQ = useQuery({
    queryKey: ['task', taskId, 'plan'],
    queryFn: () => apiGet<{ items?: Record<string, unknown>[] } | Record<string, unknown>[]>(`/api/tasks/${encodeURIComponent(taskId)}/plan`),
    enabled: activeTab === 'plan', refetchInterval: 10000,
  })
  const blockedQ = useQuery({
    queryKey: ['tool-executions', 'task-blocked', taskId],
    queryFn: () => apiGet<Page<{ id: string; tool_name: string; target_summary?: string; created_at?: string }>>(`/api/tool-executions?task_id=${encodeURIComponent(taskId)}&blocked_by_scope=true&limit=10`),
    enabled: activeTab === 'overview', refetchInterval: 10000,
  })
  const readinessMut = useMutation({
    mutationFn: () => apiSend<ExecutionReadiness>('POST', `/api/tasks/${encodeURIComponent(taskId)}/execution/readiness`, {}),
    onSuccess: async (report) => {
      pushToast({ title: report.ready ? 'Execution environment ready' : 'Execution environment not ready', tone: report.ready ? 'success' : 'error' })
      await qc.invalidateQueries({ queryKey: ['overview', taskId] })
    },
    onError: (error) => {
      pushToast({ title: 'Readiness check failed', description: error instanceof Error ? error.message : String(error), tone: 'error' })
    },
  })

  const task = taskQ.data
  useEffect(() => {
    const c = taskQ.data?.concurrency
    if (c) setScaleConcurrency(String(c))
  }, [taskQ.data?.concurrency])
  const ov = overviewQ.data
  const ovCov = ov?.coverage
  const covAssets = useMemo(() => ((ov?.coverage?.assets || []) as Record<string, unknown>[]), [ov])
  const [covFilter, setCovFilter] = useState('all')
  const filteredCovAssets = covAssets.filter((a) => covFilter === 'all' || String(a.state || a.coverage_state || 'untested') === covFilter)
  const planItems = useMemo(() => {
    if (!planQ.data) return []
    return Array.isArray(planQ.data) ? planQ.data : planQ.data.items || []
  }, [planQ.data])

  const taskAction = async (action: string, extraBody: Record<string, unknown> = {}) => {
    if (pendingTaskActionRef.current) return
    pendingTaskActionRef.current = action
    setPendingTaskAction(action)
    const versionedBody = ['start', 'pause', 'resume', 'stop'].includes(action) && task?.state_version !== undefined
      ? { expected_state_version: task.state_version, ...extraBody }
      : extraBody
    try {
      await apiSend('POST', `/api/tasks/${encodeURIComponent(taskId)}/${action}`, versionedBody)
      await Promise.all([
        qc.invalidateQueries({ queryKey: ['task', taskId] }),
        qc.invalidateQueries({ queryKey: ['overview', taskId] }),
        qc.invalidateQueries({ queryKey: ['tasks'] }),
        qc.invalidateQueries({ queryKey: ['oversight', taskId] }),
      ])
      pushToast({ title: `Task ${action} succeeded`, tone: 'success' })
    } catch (err) {
      pushToast({ title: `Task ${action} failed`, description: err instanceof Error ? err.message : String(err), tone: 'error' })
    } finally {
      pendingTaskActionRef.current = null
      setPendingTaskAction(null)
    }
  }

  const patchTask = async (body: Record<string, unknown>) => {
    try {
      await apiSend('PATCH', `/api/tasks/${encodeURIComponent(taskId)}`, body)
      void qc.invalidateQueries({ queryKey: ['task', taskId] })
      setRenameOpen(false)
      setAutoModeOpen(false)
      pushToast({ title: 'Task settings updated', tone: 'success' })
    } catch (err) {
      pushToast({ title: 'Update failed', description: err instanceof Error ? err.message : String(err), tone: 'error' })
    }
  }

  const runScaleWorkers = async () => {
    const n = Number(scaleConcurrency)
    if (!Number.isInteger(n) || n < 1 || n > 16) {
      pushToast({ title: 'Worker concurrency must be an integer 1-16', tone: 'error' })
      return
    }
    setScalingBusy(true)
    try {
      await apiSend('PATCH', `/api/tasks/${encodeURIComponent(taskId)}`, { concurrency: n })
      void qc.invalidateQueries({ queryKey: ['task', taskId] })
      void qc.invalidateQueries({ queryKey: ['tasks'] })
      await qc.invalidateQueries({ queryKey: ['overview', taskId] })
      const fresh = await overviewQ.refetch()
      const alloc = fresh.data?.worker_allocation?.allocated ?? fresh.data?.worker_allocation?.allocated_workers
      const exec = fresh.data?.worker_allocation?.executing ?? fresh.data?.worker_allocation?.executing_workers
      pushToast({
        title: `Worker concurrency saved (${n})`,
        description: alloc !== undefined ? `Observed runtime now: ${alloc} allocated, ${exec ?? 0} executing` : 'Saved to assessment; runtime workers apply when running',
        tone: 'success',
      })
    } catch (err) {
      pushToast({ title: 'Worker scaling failed', description: err instanceof Error ? err.message : String(err), tone: 'error' })
    } finally {
      setScalingBusy(false)
    }
  }

  if (taskQ.isLoading) return <LoadingBlock rows={4} />
  if (!task && taskQ.error) return <ErrorBanner error={taskQ.error} onRetry={() => void taskQ.refetch()} />
  if (!task) return null

  const networks = task.scope?.allowed_networks || []
  const domains = task.scope?.allowed_domains || []
  const pendingForTask = pendingApprovalsQ.data?.total ?? pendingApprovalsQ.data?.items.length ?? 0
  const stopped = Boolean(task.policy_stopped || ov?.emergency_stop)

  const openReview = (target:ReviewTarget) => {
    if (target.role === 'retester') {
      setReview(null)
      const next = new URLSearchParams(searchParams)
      next.set('tab', 'agents')
      next.set('agent', encodeURIComponent(`retester:${target.subject}`))
      next.delete('chat')
      setSearchParams(next, { replace: true })
      return
    }
    setReview(target)
    toggleChat(true)
  }

  const setTab = (slug: string) => {
    const next = new URLSearchParams(searchParams)
    next.set('tab', slug)
    setSearchParams(next, { replace: true })
  }

  return (
    <div className="space-y-4" data-testid="task-detail-page" data-task-id={task.id}>
      <div className="space-y-3 rounded-lg border border-border bg-card p-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="space-y-1.5">
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="text-xl font-bold">{task.name}</h1>
              <Button size="sm" variant="ghost" aria-label="Rename task" onClick={() => { setNewName(task.name); setRenameOpen(true) }}><Pencil className="h-3.5 w-3.5" aria-hidden="true" /></Button>
              <StatusPill status={task.status} />
              <BadgeModeDropdown mode={task.mode} onSelect={(m) => {
                if (m === 'auto' && task.mode !== 'auto') { setModeChoice(m); setAutoModeOpen(true) }
                else void patchTask({ mode: m })
              }} />
            </div>
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <button type="button" onClick={() => { void navigator.clipboard?.writeText(task.id); pushToast({ title: 'Task ID copied', tone: 'info' }) }} className="rounded bg-muted px-2 py-0.5 font-mono" title="Copy task ID">{task.id.slice(0, 13)}...</button>
              {networks.slice(0, 4).map((n) => <span key={n} className="rounded bg-secondary px-2 py-0.5 font-mono">{n}</span>)}
              {domains.slice(0, 3).map((d) => <span key={d} className="rounded bg-secondary px-2 py-0.5 font-mono">{d}</span>)}
              <Button size="sm" variant="outline" onClick={() => { setScopeText(JSON.stringify(task.scope, null, 2)); setScopeOpen(true) }}>Edit scope</Button>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <Button size="sm" variant="ghost" disabled={selection === task.id} onClick={() => { setSelection(task.id); pushToast({ title: `Selected context: ${task.name}`, tone: 'info' }) }}>
              {selection === task.id ? 'Selected context' : 'Select context'}
            </Button>
            {task.status === 'draft' ? <Button size="sm" data-testid="task-start-button" disabled={pendingTaskAction !== null} onClick={() => void taskAction('start')}>{pendingTaskAction === 'start' ? 'Starting…' : 'Start assessment'}</Button> : null}
            {['paused', 'interrupted'].includes(task.status) ? <Button size="sm" disabled={pendingTaskAction !== null} onClick={() => void taskAction('resume')}>{pendingTaskAction === 'resume' ? 'Resuming…' : 'Resume'}</Button> : null}
            {task.status === 'running' ? <Button size="sm" variant="outline" disabled={pendingTaskAction !== null} onClick={() => void taskAction('pause')}>{pendingTaskAction === 'pause' ? 'Pausing…' : 'Pause'}</Button> : null}
            {['running', 'paused', 'starting'].includes(task.status) ? <Button size="sm" variant="outline" disabled={pendingTaskAction !== null} onClick={() => void taskAction('stop')}>Stop</Button> : null}
            {task.status !== 'completed' ? <Button size="sm" variant="outline" disabled={pendingTaskAction !== null} onClick={() => void taskAction('complete')}>Complete</Button> : null}
            <Button size="sm" variant="ghost" disabled={pendingTaskAction !== null} onClick={() => void taskAction('archive')}>Archive</Button>
          </div>
        </div>

        {stopped ? (
          <div role="alert" className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-red-600 bg-red-50 p-3 text-sm text-red-950 dark:bg-red-950 dark:text-red-50">
            <span>Emergency stop is active on this task. External tool execution is halted.</span>
            <div className="flex gap-2">
              <Button size="sm" variant="outline" onClick={() => apiSend('POST', '/api/emergency-stop/clear', {}).then(() => { void qc.invalidateQueries({ queryKey: ['task', taskId] }); void qc.invalidateQueries({ queryKey: ['overview', taskId] }) })}>Clear stop flag</Button>
              <Button size="sm" onClick={() => void taskAction('resume')}>Resume</Button>
            </div>
          </div>
        ) : null}
      </div>

      <nav ref={taskNav} aria-label="Assessment sections" data-testid="task-tabs" className="flex flex-wrap items-center gap-1 border-b border-border pb-2">
        {sections.map(g=><Button size="sm" key={g.title} variant={g===section?'default':'ghost'} aria-current={g===section?'page':undefined} onClick={()=>setTab(g.tabs[0])}>{g.title}</Button>)}
        {section.tabs.length>1 && <Select className="ml-auto h-8 w-40 text-xs" aria-label={section.title+' view'} value={activeTab} onChange={e=>setTab(e.target.value)}>
          {section.tabs.map(t=><option key={t} value={t}>{TABS.find(x=>x.slug===t)?.label}</option>)}
        </Select>}
        {pendingForTask>0 && <Button size="sm" variant="outline" onClick={()=>setTab('approvals')}>{pendingForTask} pending</Button>}
      </nav>
      {(visitedChat || chatOpen) && <aside id="assessment-chat" aria-label="Assessment chat" hidden={!chatOpen}
        className="fixed bottom-0 right-0 z-30 !mt-0 w-full max-w-[26rem] 2xl:max-w-[30rem] border-l border-border bg-background p-3 shadow-2xl top-16"
        onKeyDown={e=>{if(e.key==='Escape' && !e.defaultPrevented && !e.currentTarget.querySelector('[role=dialog]')) toggleChat(false)}}>
        <div className="flex h-full min-h-0 flex-col gap-2">
          <header className="flex items-center justify-between gap-2">
            <h2 className="truncate font-semibold">{task.name} · {review ? review.role==='reporter'?'Report writer':'Review chat' : 'Assessment chat'}</h2>
            <Button ref={closeChat} aria-label="Close assessment chat" size="sm" variant="ghost" onClick={()=>toggleChat(false)}><X className="h-4 w-4"/></Button>
          </header>
          <ReviewChat taskId={taskId} target={review}/>
          <div className={review?'hidden':'flex min-h-0 flex-1 flex-col'}>{!review || visitedChat ? <ChatPanel fixedTaskId={taskId} embedded /> : null}</div>
        </div>
      </aside>}

      {(taskQ.isError || overviewQ.isError) && <p role="alert">Assessment refresh failed. Displayed status may be stale.</p>}
      {['traces'].includes(activeTab) && <div className="space-y-3">
        {activeTab!=='traces' && <div className="flex flex-wrap items-center gap-3 text-xs">
          <strong>{ov?.worker_allocation?.executing ?? '—'} executing</strong>
          <span>{ov?.worker_allocation?.allocated ?? '—'} allocated</span>
          <span>{ov?.queue_counts?.queued ?? '—'} queued</span>
          {activeTab==='overview' && blockedQ.data?.total ? <a href="#policy-alerts" className="text-amber-700 underline dark:text-amber-300">{blockedQ.data.total} recorded scope denials</a> : null}
        </div>}
        <ActivityMonitor key={taskId+activeTab} taskId={taskId} history={activeTab==='traces'} intents={intentsQ.data?.items || []} onReview={id=>openReview({role:'worker',subject:id,title:'Worker · '+id})} showIntent={setIntentId} sandbox={ov?.sandbox?.state}/>
      </div>}
      {activeTab === 'overview' ? <OversightWorkspace taskId={taskId} taskName={task.name} secondaryContent={ov ? (
        <div className="space-y-4">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
            <div className="rounded-lg border border-border bg-card p-4">
              <p className="text-xs text-muted-foreground">Coverage</p>
              <p className="mt-1 text-2xl font-bold">{Math.round(Number(ovCov?.coverage_pct ?? ovCov?.pct ?? task.coverage?.pct ?? 0))}%</p>
              <p className="text-xs text-muted-foreground">{ovCov?.tested_count ?? ovCov?.tested ?? task.coverage?.tested ?? 0} / {ovCov?.in_scope_total ?? ovCov?.total ?? task.coverage?.total ?? 0} in-scope assets tested</p>
            </div>
            <div className="rounded-lg border border-border bg-card p-4">
              <p className="text-xs text-muted-foreground">Open intents</p>
              <p className="mt-1 text-2xl font-bold">{(ov?.queue_counts?.queued || 0) + (ov?.queue_counts?.running || 0)}</p>
              <p className="text-xs text-muted-foreground">Queued {ov?.queue_counts?.queued || 0} / Running {ov?.queue_counts?.running || 0}</p>
            </div>
            <div className="rounded-lg border border-border bg-card p-4">
              <p className="text-xs text-muted-foreground">Workers allocated</p>
              <p className="mt-1 text-2xl font-bold">{ov?.worker_allocation?.allocated ?? ov?.worker_allocation?.allocated_workers ?? (ov?.workers || []).filter((w) => w.status !== 'stopped').length}</p>
              <p className="text-xs text-muted-foreground">
                Executing {ov?.worker_allocation?.executing ?? ov?.worker_allocation?.executing_workers ?? 0} · Configured {task.concurrency}
              </p>
            </div>
            <div className="rounded-lg border border-border bg-card p-4">
              <p className="text-xs text-muted-foreground">Tokens & cost</p>
              <p className="mt-1 text-2xl font-bold">{fmtNum(ov?.budget?.tokens_used ?? task.tokens_used ?? 0)}</p>
              <p className="text-xs text-muted-foreground">{ov?.budget?.token_budget ? `Budget ${fmtNum(ov.budget.token_budget)}` : 'No token budget'} · {fmtCost(ov?.budget?.cost_usd ?? task.cost_usd)}</p>
            </div>
          </div>

          <div className="rounded-lg border border-border bg-card p-4 text-sm" data-testid="worker-scaling-card">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h2 className="text-sm font-semibold">Worker allocation &amp; scaling</h2>
                <p className="text-xs text-muted-foreground">Independent of per-profile LLM concurrency. Live scaling uses the existing runtime worker scaler.</p>
              </div>
              <div className="flex flex-wrap gap-3 text-xs text-muted-foreground">
                <span>Configured: <strong className="text-foreground">{task.concurrency}</strong></span>
                <span>Allocated: <strong className="text-foreground">{ov?.worker_allocation?.allocated ?? 0}</strong></span>
                <span>Executing: <strong className="text-foreground">{ov?.worker_allocation?.executing ?? 0}</strong></span>
                <span>Free slots: <strong className="text-foreground">{ov?.worker_allocation?.available_slots ?? Math.max(0, task.concurrency - (ov?.worker_allocation?.allocated ?? 0))}</strong></span>
              </div>
            </div>
            <div className="mt-3 flex flex-wrap items-end gap-3">
              <div className="w-48">
                <Field label="Worker concurrency (1-16)" htmlFor="detail-worker-concurrency">
                  <Input id="detail-worker-concurrency" type="number" min={1} max={16} value={scaleConcurrency} onChange={(e) => setScaleConcurrency(e.target.value)} />
                </Field>
              </div>
              <Button size="sm" onClick={() => void runScaleWorkers()} disabled={scalingBusy} data-testid="scale-workers-button">
                {scalingBusy ? 'Applying...' : task.status === 'running' ? 'Scale workers now' : 'Save worker concurrency'}
              </Button>
              {task.status !== 'running' ? <span className="text-xs text-muted-foreground">Not running: updates configured concurrency; live workers scale when running.</span> : null}
            </div>
          </div>

          <div className="rounded-lg border border-border bg-card p-4 text-sm">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-3">
                <span className="font-semibold">Sandbox:</span>
                <StatusPill status={ov?.sandbox?.state || 'not_started_m2'} />
                <code className="break-all text-xs">{ov?.sandbox?.image || 'default image'}</code>
              </div>
              <div className="flex flex-wrap gap-2">
                <Button size="sm" variant="outline" onClick={() => setTab('workspace')}>Open workspace</Button>
                <Button size="sm" variant="outline" disabled={readinessMut.isPending} onClick={() => readinessMut.mutate()} data-testid="overview-execution-readiness-button">
                  {readinessMut.isPending ? 'Checking readiness…' : 'Check execution readiness'}
                </Button>
                <Button size="sm" variant="outline" onClick={() => apiSend('POST', `/api/tasks/${task.id}/sandbox/ensure`, {}).then(() => pushToast({ title: 'Sandbox ensure requested', tone: 'success' })).catch((e) => pushToast({ title: 'Sandbox error', description: String(e), tone: 'error' }))}>Ensure sandbox</Button>
              </div>
            </div>
            <p className="mt-2 text-xs text-muted-foreground">Readiness explicitly provisions the selected executor and checks declared binaries. Opening this assessment does not provision execution infrastructure.</p>
            {readinessMut.data ? (
              <div className="mt-3 rounded-md border border-border bg-background p-3 text-xs" data-testid="overview-execution-readiness-report">
                <div className="flex flex-wrap items-center gap-2"><strong>Execution readiness</strong><StatusPill status={readinessMut.data.ready ? 'ready' : 'not_ready'} /></div>
                <p className="mt-2 break-all font-mono">Executor: {readinessMut.data.executor_type || 'unknown'} · Task: {readinessMut.data.task_id || taskId}</p>
                <p className="mt-1 break-all font-mono">Resolved image: {readinessMut.data.resolved_image || readinessMut.data.image || 'not applicable'}</p>
                <p className="mt-1 break-all font-mono">Digest: {readinessMut.data.image_digest || 'not resolved'} · Network: {readinessMut.data.network_mode || 'unknown'}</p>
                <p className="mt-1">Available tools: {readinessMut.data.available_tools?.length ?? Object.values(readinessMut.data.tools || {}).filter((tool) => tool.ready).length} / {Object.keys(readinessMut.data.tools || {}).length}</p>
                {(readinessMut.data.errors || []).length > 0 ? <p className="mt-1 text-red-700 dark:text-red-300">{(readinessMut.data.errors || []).map((error) => error.code || error.message).join(', ')}</p> : null}
              </div>
            ) : null}
          </div>

          <div className="grid gap-4 lg:grid-cols-2">
            <div className="rounded-lg border border-border bg-card p-4">
              <h2 className="mb-3 text-sm font-semibold">Active & recent assignments</h2>
              {(intentsQ.data?.items || []).length === 0 ? <p className="text-xs text-muted-foreground">{intentsQ.isError?'Assignments unavailable':intentsQ.isLoading?'Loading assignments…':'No assignments recorded.'}</p> : (
                <ul className="space-y-2 text-xs">
                  {(intentsQ.data?.items || []).slice(0, 20).map((it) => (
                    <li key={it.id}>
                      <button type="button" onClick={() => setIntentId(it.id)} className="flex w-full items-center justify-between gap-2 rounded border border-border p-2 text-left hover:bg-accent">
                        <span className="line-clamp-1">{it.instruction || it.title || it.id}</span>
                        <StatusPill status={it.status} />
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </div>
            <div className="space-y-3 rounded-lg border border-border bg-card p-4 text-xs">
              <h2 className="text-sm font-semibold">Budgets & health</h2>
              <div className="flex flex-wrap gap-x-4 gap-y-1" data-testid="live-service-health">
                <span>API & database · {serviceReadyQ.isError ? 'Check failed' : serviceReadyQ.data?.ready ? 'Ready' : 'Checking…'}</span>
                <span>Proxy · {proxyStatusQ.isError ? 'Unavailable' : !proxyStatusQ.data ? 'Checking…' : proxyStatusQ.data.ok ? 'Reachable' : proxyStatusQ.data.configured ? 'Unreachable' : 'Unconfigured'}</span>
                <Link className="underline" to="/settings/llm">Model connections</Link>
              </div>
              <div className="flex flex-wrap gap-3">{Object.entries(ov.queue_counts || {}).map(([state,n])=><span key={state}>{state} · {n}</span>)}</div>
              <p id="policy-alerts">Scope checks apply to individual requests. A denial does not indicate a network outage.</p>
              {(blockedQ.data?.items || []).length > 0 ? (
                <div>
                  <p className="font-semibold text-red-700 dark:text-red-300">Recent scope-blocked alerts</p>
                  <ul className="mt-1 space-y-1 text-red-700 dark:text-red-300">
                    {blockedQ.data!.items.map((b) => <li key={b.id}>{b.tool_name}: {b.target_summary || 'blocked'}</li>)}
                  </ul>
                </div>
              ) : <p className="text-muted-foreground">{blockedQ.isError?'Policy history unavailable':blockedQ.data?'No recorded scope denials':'Loading policy history…'}</p>}
            </div>
          </div>
        </div>
      ) : undefined} /> : null}

      {activeTab === 'agents' ? <OversightWorkspace taskId={taskId} taskName={task.name} /> : null}

      {activeTab === 'graph' ? <AssessmentGraphPanel taskId={taskId} taskStatus={task.status} readOnly={Boolean(task.archived_at)} /> : null}

      {activeTab === 'coverage' ? (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap gap-2 text-sm">
              <span className="rounded border border-emerald-600 px-2.5 py-1">Tested: {ov?.coverage?.tested_count ?? ov?.coverage?.tested ?? 0}</span>
              <span className="rounded border border-blue-600 px-2.5 py-1">In progress: {ov?.coverage?.in_progress_count || 0}</span>
              <span className="rounded border border-border px-2.5 py-1">Untested: {ov?.coverage?.untested_count || 0}</span>
              <span className="rounded border border-border px-2.5 py-1 font-semibold">Coverage: {ov?.coverage?.coverage_pct ?? 0}%</span>
            </div>
            <Button size="sm" onClick={() => setImportOpen(true)}>Import assets</Button>
          </div>
          <div className="flex flex-wrap gap-1">
            {['all', 'tested', 'in_progress', 'untested'].map((s) => (
              <Button key={s} size="sm" variant={covFilter === s ? 'default' : 'outline'} onClick={() => setCovFilter(s)}>{s}</Button>
            ))}
          </div>
          <div className="overflow-x-auto rounded-lg border border-border bg-card">
            <table className="w-full text-left text-xs">
              <thead className="bg-muted/50"><tr><th className="p-2">Value</th><th className="p-2">State</th><th className="p-2">Completed intents</th><th className="p-2">Facts</th><th className="p-2">Findings</th></tr></thead>
              <tbody>
                {filteredCovAssets.map((a, i) => (
                  <tr key={String(a.id || a.asset_id || i)} className="border-t border-border">
                    <td className="p-2 font-mono">{String(a.value || a.label || a.asset_id || a.id)}</td>
                    <td className="p-2">{String(a.state || a.coverage_state || 'untested')}</td>
                    <td className="p-2">{String(a.completed_intents ?? a.intents_count ?? 0)}</td>
                    <td className="p-2">{String(a.facts_count ?? 0)}</td>
                    <td className="p-2">{String(a.findings_count ?? 0)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      ) : null}

      {activeTab === 'assets' ? (
        <div className="space-y-3">
          <div className="flex justify-end gap-2">
            <Button size="sm" onClick={() => setAnchorOpen(true)}>Anchor new asset</Button>
            <Button size="sm" variant="outline" onClick={() => setImportOpen(true)}>Import assets</Button>
          </div>
          <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
            {covAssets.map((a, i) => (
              <div key={String(a.id || a.asset_id || i)} className="rounded-md border border-border bg-card p-3 text-xs">
                <p className="font-mono font-medium">{String(a.value || a.label || a.asset_id || a.id)}</p>
                <p className="mt-1 text-muted-foreground">{String(a.state || a.coverage_state || 'untested')}</p>
                <Button
                  size="sm"
                  variant="ghost"
                  className="mt-2"
                  onClick={() => {
                    const aid = String(a.asset_id || a.id || '')
                    if (!aid) return
                    apiSend('PATCH', `/api/assets/${encodeURIComponent(aid)}`, { in_scope: false })
                      .then(() => { void qc.invalidateQueries({ queryKey: ['overview', taskId] }); pushToast({ title: 'Removed from scope view (audited)', tone: 'success' }) })
                      .catch((e) => pushToast({ title: 'Update failed', description: String(e), tone: 'error' }))
                  }}
                >
                  Remove from scope view
                </Button>
              </div>
            ))}
          </div>
        </div>
      ) : null}

      {activeTab === 'findings' ? <FindingsPanel fixedTaskId={taskId} /> : null}
      {activeTab === 'retests' ? <TaskRetestsTab taskId={taskId} review={openReview} /> : null}

      {activeTab === 'approvals' ? (
        <div className="space-y-3">
          {pendingForTask === 0 ? <EmptyState title="No pending approvals for this task" /> : null}
          {(pendingApprovalsQ.data?.items || []).map((a) => <ApprovalCard key={a.id} approval={a} taskName={task.name} />)}
          <h3 className="pt-2 text-sm font-semibold">Recent decision history</h3>
          {(historyApprovalsQ.data?.items || []).map((h) => (
            <div key={h.id} className="flex items-center justify-between rounded border border-border bg-card p-2 text-xs"><span className="font-mono">{h.tool_name}</span><StatusPill status={h.status} /></div>
          ))}
        </div>
      ) : null}

      {activeTab === 'traffic' ? <TrafficPanel fixedTaskId={taskId} /> : null}


      {activeTab === 'plan' ? (
        <div className="grid gap-4 lg:grid-cols-2">
          <div className="space-y-2 rounded-lg border border-border bg-card p-4">
            <div className="flex items-center justify-between">
              <h2 className="text-sm font-semibold">Objectives</h2>
              <Button size="sm" onClick={() => setAddGoalOpen(true)}>+ Add goal</Button>
            </div>
            {goalsQ.isError && <p role="alert">Objectives unavailable</p>}
            {goalsQ.data?.total===0 && <p className="text-xs">No objectives recorded.</p>}
            {(goalsQ.data?.items || []).map((g) => (
              <div key={String(g.id)} className="rounded border border-border p-2 text-xs">
                <div className="flex items-center justify-between gap-2"><span className="font-medium">{String(g.title)}</span><StatusPill status={String(g.status || 'pending')} /></div>
                {g.description ? <p className="my-2">{String(g.description)}</p> : null}
                {Array.isArray(g.completion_criteria) ? g.completion_criteria.length>0 && <p className="my-2">Completion criteria · {g.completion_criteria.join(' · ')}</p> : g.completion_criteria ? <p className="my-2">Completion criteria · {String(g.completion_criteria)}</p> : null}
                {intentsQ.data?.items.filter(it=>it.goal_id===g.id).map(it=><button key={it.id} className="my-2 block w-full rounded bg-muted p-2 text-left" onClick={()=>setIntentId(it.id)}>{it.worker_id || 'Unassigned'} · {it.status} · {it.instruction}</button>)}
                {g.status==='proven' ? <details className="mt-2"><summary>Evidence references</summary><JsonBlock value={g.proven_by}/></details> :
                  <Button size="sm" variant="outline" className="mt-2" onClick={()=>setProof({goal:String(g.id),ids:''})}>Verify with evidence</Button>}
              </div>
            ))}
          </div>
          <div className="space-y-2 rounded-lg border border-border bg-card p-4">
            <h2 className="text-sm font-semibold">Plan steps</h2>
            {planQ.isError && <p role="alert">Plan unavailable</p>}
            {planItems.length>0 && <div className="space-y-1 text-xs"><p>{planItems.filter(s=>s.status==='done').length} of {planItems.length} done · {planItems.filter(s=>s.status==='blocked').length} blocked</p><progress aria-label="Plan completion" className="w-full accent-teal-500" value={planItems.filter(s=>s.status==='done').length} max={planItems.length}/></div>}
            {planItems.map((s, i) => {
              const key = String(s.step_key || s.id || i)
              return (
                <div key={key} className="flex items-center justify-between gap-2 rounded border border-border p-2 text-xs">
                  <div><strong>{i+1}. {String(s.title || s.description || key)}</strong>
                    {Array.isArray(s.depends_on_keys) && s.depends_on_keys.length>0 && <p className="mt-1 text-muted-foreground">Depends on {s.depends_on_keys.map(k=>planItems.find(x=>x.step_key===k)?.title||k).join(', ')}</p>}
                    {s.intent_id ? <button className="mt-1 block underline" onClick={()=>setIntentId(String(s.intent_id))}>{intentsQ.data?.items.find(it=>it.id===s.intent_id)?.worker_id || 'View assignment'}</button> : null}</div>
                  <Select aria-label={`Status for plan step ${key}`} className="h-8 w-28 text-xs" value={String(s.status || 'pending')} onChange={(e) => apiSend('PATCH', `/api/tasks/${taskId}/plan/${encodeURIComponent(key)}`, { status: e.target.value }).then(() => void qc.invalidateQueries({ queryKey: ['task', taskId, 'plan'] })).catch(e=>pushToast({title:'Plan update failed',description:String(e),tone:'error'}))}>
                    {['pending', 'in_progress', 'done', 'blocked', 'skipped'].map((st) => <option key={st} value={st}>{st.replace('_',' ')}</option>)}
                  </Select>
                </div>
              )
            })}
            {planQ.isSuccess && planItems.length === 0 ? <p className="text-xs text-muted-foreground">No steps have been recorded yet.</p> : null}
          </div>
        </div>
      ) : null}

      {activeTab === 'workspace' ? <WorkspaceBrowser taskId={taskId} /> : null}
      {activeTab === 'report' ? <><div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border bg-card p-3"><span className="text-sm">Draft and revise an executive summary for {task.name}</span><Button onClick={()=>openReview({role:'reporter',subject:taskId,title:'Report writer · '+task.name})}>Chat with report writer</Button></div><ReportBuilder defaultTaskId={taskId} /></> : null}

      <Modal open={!!proof} title="Verify objective" onClose={()=>setProof(null)}>
        {proof && <form className="space-y-3 text-sm" onSubmit={async e=>{
          e.preventDefault()
          const evidence_ids = proof.ids.split(/[\s,]+/).filter(Boolean)
          if(!evidence_ids.length || savingProof) return
          setSavingProof(true)
          try {
            await apiSend('POST','/api/goals/'+encodeURIComponent(proof.goal)+'/prove',{evidence_ids})
            setProof(null)
            void qc.invalidateQueries({queryKey:['task',taskId,'goals']})
          } catch(err){pushToast({title:'Verification failed',description:String(err),tone:'error'})}
          finally {setSavingProof(false)}
        }}>
          <strong>{String(goalsQ.data?.items.find(g=>g.id===proof.goal)?.title||'')}</strong>
          <p>Review the evidence linked to a finding. Enter its evidence IDs below to mark this objective proven.</p>
          <Link className="block underline" target="_blank" to={'/tasks/'+taskId+'?tab=findings'}>Open findings in a new tab</Link>
          <Field label="Evidence IDs, separated by commas" htmlFor="proof-ids"><Input id="proof-ids" required value={proof.ids} onChange={e=>setProof({...proof,ids:e.target.value})}/></Field>
          <Button type="submit" disabled={savingProof||!proof.ids.replace(/[\s,]/g,'')}>Confirm verification</Button>
        </form>}
      </Modal>
      <Modal open={renameOpen} onClose={() => setRenameOpen(false)} title="Rename task">
        <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); void patchTask({ name: newName }) }}>
          <Field label="Task name" htmlFor="rename-task-input"><Input id="rename-task-input" value={newName} onChange={(e) => setNewName(e.target.value)} required /></Field>
          <div className="flex justify-end gap-2"><Button variant="outline" onClick={() => setRenameOpen(false)}>Cancel</Button><Button type="submit">Save name</Button></div>
        </form>
      </Modal>

      <Modal open={scopeOpen} onClose={() => setScopeOpen(false)} title="Edit task scope" wide>
        <div className="space-y-3 text-sm">
          {task.status === 'running' ? <p role="note" className="rounded border border-amber-600 bg-amber-50 p-2 text-xs dark:bg-amber-950">Warning: Applying changes bumps policy revision and invalidates {pendingForTask} pending approvals.</p> : null}
          <label htmlFor="scope-json-editor" className="text-xs font-medium">Scope JSON (allowed_networks, allowed_domains, denied_targets, allowed_ports)</label>
          <Textarea id="scope-json-editor" rows={8} className="font-mono text-xs" value={scopeText} onChange={(e) => setScopeText(e.target.value)} />
          <div className="flex justify-end gap-2">
            <Button variant="outline" onClick={() => setScopeOpen(false)}>Cancel</Button>
            <Button onClick={async () => {
              try {
                const parsed = JSON.parse(scopeText) as Record<string, unknown>
                await apiSend('PUT', `/api/tasks/${task.id}/scope`, { scope: parsed })
                void qc.invalidateQueries({ queryKey: ['task', taskId] })
                setScopeOpen(false)
                pushToast({ title: 'Scope updated (policy revision bumped)', tone: 'success' })
              } catch (err) { pushToast({ title: 'Scope update failed', description: err instanceof Error ? err.message : String(err), tone: 'error' }) }
            }}>Apply scope</Button>
          </div>
        </div>
      </Modal>

      <Modal open={autoModeOpen} onClose={() => setAutoModeOpen(false)} title="Confirm Auto mode switch">
        <div className="space-y-3 text-sm">
          <p>Switching task mode to Auto enables autonomous tool execution within scope.</p>
          <div className="flex items-center gap-2"><input id="task-mode-auto-ack" type="checkbox" checked={autoAck} onChange={(e) => setAutoAck(e.target.checked)} className="h-4 w-4" /><label htmlFor="task-mode-auto-ack">I have authorization for autonomous execution in this scope</label></div>
          <div className="flex justify-end gap-2"><Button variant="outline" onClick={() => setAutoModeOpen(false)}>Cancel</Button><Button disabled={!autoAck} onClick={() => { void patchTask({ mode: modeChoice, autonomy_acknowledged: true }); setAutoAck(false) }}>Switch to Auto</Button></div>
        </div>
      </Modal>

      <AssignmentDetailsModal
        taskId={taskId}
        taskStatus={task.status}
        archived={Boolean(task.archived_at)}
        intentId={intentId}
        onClose={closeIntent}
      />

      <Modal open={anchorOpen} onClose={() => setAnchorOpen(false)} title="Anchor new asset">
        <div className="space-y-3">
          <Field label="Asset value" htmlFor="anchor-asset-value" required><Input id="anchor-asset-value" value={anchorValue} onChange={(e) => setAnchorValue(e.target.value)} placeholder="example.com or 10.0.0.1" /></Field>
          <Field label="Node type" htmlFor="anchor-asset-type"><Select id="anchor-asset-type" value={anchorType} onChange={(e) => setAnchorType(e.target.value)}><option value="domain">domain</option><option value="host">host / IP</option><option value="endpoint">endpoint</option></Select></Field>
          <Button disabled={!anchorValue.trim()} onClick={() => apiSend('POST', `/api/tasks/${task.id}/assets`, { value: anchorValue, node_type: anchorType, in_scope: true }).then(() => { setAnchorOpen(false); setAnchorValue(''); void qc.invalidateQueries({ queryKey: ['overview', taskId] }); pushToast({ title: 'Asset anchored', tone: 'success' }) }).catch((e) => pushToast({ title: 'Anchor failed', description: String(e), tone: 'error' }))}>Anchor asset</Button>
        </div>
      </Modal>

      <Modal open={addGoalOpen} onClose={() => setAddGoalOpen(false)} title="Add goal">
        <div className="space-y-3">
          <Field label="Goal title" htmlFor="add-goal-title" required><Input id="add-goal-title" value={goalTitle} onChange={(e) => setGoalTitle(e.target.value)} /></Field>
          <Button disabled={!goalTitle.trim()} onClick={() => apiSend('POST', `/api/tasks/${task.id}/goals`, { title: goalTitle }).then(() => { setGoalTitle(''); setAddGoalOpen(false); void qc.invalidateQueries({ queryKey: ['task', taskId, 'goals'] }); pushToast({ title: 'Goal added', tone: 'success' }) }).catch((e) => pushToast({ title: 'Add goal failed', description: String(e), tone: 'error' }))}>Add goal</Button>
        </div>
      </Modal>

      <ImportAssetsModal open={importOpen} onClose={() => setImportOpen(false)} defaultTaskId={taskId} />
    </div>
  )
}

function BadgeModeDropdown({ mode, onSelect }: { mode: string; onSelect: (m: 'recon' | 'guided' | 'auto') => void }) {
  return (
    <label className="inline-flex items-center text-xs">
      <span className="sr-only">Task autonomy mode</span>
      <Select aria-label="Task autonomy mode" className="h-7 w-24 text-xs" value={mode} onChange={(e) => onSelect(e.target.value as 'recon' | 'guided' | 'auto')}>
        {['recon', 'guided', 'auto'].map((m) => <option key={m} value={m}>{m.charAt(0).toUpperCase() + m.slice(1)}</option>)}
      </Select>
    </label>
  )
}
