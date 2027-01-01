import { useEffect, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Archive, ArchiveRestore, Check, Ellipsis, Eye, ListChecks, Maximize2, MessageSquare, Pause, Play, Plus, Search, Square, Trash2 } from 'lucide-react'
import { apiGet, apiSend, type Page } from '@/api/client'
import type { TaskItem } from '@/api/types'
import { fmtNum, fmtTime } from '@/lib/format'
import { assessmentChatPath, cn } from '@/lib/utils'
import { useToast } from '@/components/Toaster'
import { TaskWizard } from '@/components/TaskWizard'
import { useAssessment } from '@/components/AssessmentContext'
import { Badge } from '@/components/ui/badge'
import { ApiClientError } from '@/api/client'
import { Button } from '@/components/ui/button'
import { Field, Input, Select } from '@/components/ui/controls'
import { EmptyState, ErrorBanner, LoadingBlock, PageHeader, StatusPill } from '@/components/ui/common'
import { Modal } from '@/components/ui/modal'

const severityStyles = {
  critical: 'bg-critical/10 text-critical',
  high: 'bg-high/10 text-high',
  medium: 'bg-medium/10 text-medium',
  low: 'bg-low/10 text-low',
}

function FindingCounts({ counts }: { counts: TaskItem['findings_counts'] }) {
  if (!counts) return <span className="text-muted-foreground">—</span>
  return (
    <div className="flex flex-wrap gap-1 font-mono text-xs xl:w-max xl:flex-nowrap">
      {Object.entries(severityStyles).map(([severity, color]) => (
        <span
          key={severity}
          className={cn('min-w-5 rounded px-1 py-0.5 text-center', counts[severity] ? color : 'bg-muted text-muted-foreground')}
          title={`${counts[severity] || 0} ${severity}`}
        >
          {counts[severity] || 0}<span className="sr-only"> {severity}</span>
        </span>
      ))}
    </div>
  )
}

function DateLabel({ value }: { value?: string | null }) {
  if (!value) return <>—</>
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return <>{value}</>
  return <time dateTime={value} title={fmtTime(value)}>{date.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' })}</time>
}

export function TasksPage() {
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()
  const requestedSessionId = searchParams.get('session') || ''
  const qc = useQueryClient()
  const { pushToast } = useToast()
  const { selection, setSelection } = useAssessment()
  const [wizardOpen, setWizardOpen] = useState(false)
  const [statusFilter, setStatusFilter] = useState('')
  const [archivedView, setArchivedView] = useState(false)
  const [search, setSearch] = useState('')
  const [actionTaskId, setActionTaskId] = useState<string | null>(null)
  const [deleteTarget, setDeleteTarget] = useState<TaskItem | null>(null)
  const [deleteConfirmText, setDeleteConfirmText] = useState('')
  const [deleteVolume, setDeleteVolume] = useState(false)

  const tasksQ = useQuery({
    queryKey: ['tasks', 'management', statusFilter, archivedView],
    queryFn: () => apiGet<Page<TaskItem>>(`/api/tasks?limit=200&archived=${archivedView ? 'true' : 'false'}${statusFilter ? `&status=${encodeURIComponent(statusFilter)}` : ''}`),
  })

  useEffect(() => {
    if (!requestedSessionId || tasksQ.isLoading || tasksQ.isError) return
    const available = (tasksQ.data?.items || []).filter((task) => !task.archived)
    const target = available.find((task) => task.id === selection) || available[0]
    if (target) navigate(assessmentChatPath(target.id, requestedSessionId), { replace: true })
  }, [requestedSessionId, tasksQ.data, tasksQ.isLoading, tasksQ.isError, selection, navigate])

  const actionMut = useMutation({
    mutationFn: ({ id, action }: { id: string; action: string }) => apiSend('POST', `/api/tasks/${encodeURIComponent(id)}/${action}`, {}),
    onSuccess: (_d, vars) => {
      void qc.invalidateQueries({ queryKey: ['tasks'] })
      pushToast({ title: `Assessment ${vars.action} requested`, tone: 'success' })
    },
    onError: (err) => {
      if (err instanceof ApiClientError && err.code === 'max_running_tasks_reached') {
        pushToast({ title: 'Another assessment is active or draining', description: err.message, tone: 'error' })
        return
      }
      pushToast({ title: 'Assessment action failed', description: err instanceof Error ? err.message : String(err), tone: 'error' })
    },
  })

  const deleteMut = useMutation({
    mutationFn: (t: TaskItem) => apiSend('DELETE', `/api/tasks/${encodeURIComponent(t.id)}?purge_workspace=${deleteVolume}`),
    onSuccess: () => {
      setDeleteTarget(null)
      setDeleteConfirmText('')
      void qc.invalidateQueries({ queryKey: ['tasks'] })
      pushToast({ title: 'Task deleted', tone: 'success' })
    },
    onError: (err) => pushToast({ title: 'Delete failed', description: err instanceof Error ? err.message : String(err), tone: 'error' }),
  })

  const items = (tasksQ.data?.items || []).filter((t) => !search.trim() || `${t.name} ${t.company} ${t.objective}`.toLowerCase().includes(search.toLowerCase()))

  const filtered = Boolean(search.trim() || statusFilter)
  const actionTask = items.find((task) => task.id === actionTaskId)
  const requestAction = (action: string) => {
    if (!actionTask) return
    actionMut.mutate({ id: actionTask.id, action })
    setActionTaskId(null)
  }

  return (
    <div className="space-y-5" data-testid="tasks-page">
      <PageHeader
        title="Assessments"
        subtitle="Only one assessment can run at a time."
        actions={
          <>
            <Button variant="outline" onClick={() => navigate('/tasks/new')}><Maximize2 className="mr-1.5 h-4 w-4" aria-hidden="true" />Full-page wizard</Button>
            <Button onClick={() => setWizardOpen(true)} data-testid="open-new-task-wizard"><Plus className="mr-1 h-4 w-4" aria-hidden="true" />New assessment</Button>
          </>
        }
      />

      <div className="flex flex-wrap items-center gap-3">
        <div className="flex gap-1 rounded-lg border bg-card p-1" role="group" aria-label="Assessment library">
          {[
            { label: 'Saved', archived: false, Icon: ListChecks },
            { label: 'Archived', archived: true, Icon: Archive },
          ].map(({ label, archived, Icon }) => (
            <Button
              key={label}
              size="sm"
              variant="ghost"
              className={cn('h-8 gap-2 text-[13px]', archivedView === archived ? 'bg-accent text-foreground' : 'text-muted-foreground')}
              aria-pressed={archivedView === archived}
              onClick={() => setArchivedView(archived)}
            >
              <Icon className="h-4 w-4" aria-hidden="true" />{label}
            </Button>
          ))}
        </div>
        <div className="relative min-w-0 basis-full sm:ml-auto sm:max-w-sm sm:flex-1 sm:basis-56">
          <label htmlFor="tasks-search" className="sr-only">Search assessments by name, company or objective</label>
          <Search className="pointer-events-none absolute left-3 top-3 h-4 w-4 text-muted-foreground" aria-hidden="true" />
          <Input type="search" id="tasks-search" className="bg-card pl-9" placeholder="Search assessments…" value={search} onChange={(e) => setSearch(e.target.value)} />
        </div>
        <Select aria-label="Filter assessments by status" className="w-full bg-card sm:w-36" value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
          <option value="">All statuses</option>
          {['draft', 'starting', 'running', 'pausing', 'paused', 'stopping', 'completed', 'stopped', 'interrupted', 'failed'].map((status) => (
            <option key={status} value={status}>{status[0].toUpperCase() + status.slice(1)}</option>
          ))}
        </Select>
      </div>

      {tasksQ.isLoading ? <LoadingBlock /> : null}
      {tasksQ.error ? <ErrorBanner error={tasksQ.error} onRetry={() => void tasksQ.refetch()} /> : null}
      {tasksQ.isSuccess && items.length === 0 ? (
        filtered ? (
          <EmptyState
            title="No matching assessments"
            description="Try a different name, company, objective or status."
            actionLabel="Clear filters"
            onAction={() => { setSearch(''); setStatusFilter('') }}
          />
        ) : archivedView ? (
          <EmptyState title="No archived assessments" description="Assessments you archive will appear here." />
        ) : (
          <EmptyState
            title="No assessments yet"
            description="Create a draft to review before starting. Saving or selecting an assessment never starts a run."
            actionLabel="Create an assessment"
            onAction={() => setWizardOpen(true)}
          />
        )
      ) : null}

      {items.length > 0 ? (
        <div className="xl:overflow-x-auto xl:rounded-lg xl:border xl:bg-card">
          <table className="block w-full text-left text-sm xl:table">
            <thead className="sr-only border-b bg-muted/50 text-xs text-muted-foreground xl:not-sr-only">
              <tr className="[&>th]:px-2 [&>th]:py-3 [&>th]:font-medium">
                <th className="!pl-5">Assessment</th>
                <th>Status</th>
                <th title="Configured workers">Workers</th>
                <th>Targets tested</th>
                <th>Findings</th>
                <th>Usage</th>
                <th>Updated</th>
                <th className="text-center">Actions</th>
              </tr>
            </thead>
            <tbody className="block space-y-3 xl:table-row-group xl:space-y-0">
              {items.map((t) => {
                const cov = t.coverage || { tested: 0, total: 0, pct: 0 }
                const taskPath = `/tasks/${encodeURIComponent(t.id)}`
                const selected = selection === t.id
                const networks = t.scope?.allowed_networks?.length || 0
                const domains = t.scope?.allowed_domains?.length || 0
                return (
                  <tr
                    key={t.id}
                    className={cn(
                      'grid cursor-pointer grid-cols-2 items-center gap-4 rounded-lg border bg-card p-4 text-xs transition-colors hover:bg-accent/40 sm:grid-cols-4 xl:table-row xl:rounded-none xl:border-x-0 xl:border-t-0 xl:last:border-0 xl:[&>td]:px-2 xl:[&>td]:py-4',
                      selected && 'bg-primary/5 shadow-[inset_3px_0_0_hsl(var(--primary))]',
                    )}
                    onClick={() => navigate(taskPath)}
                    data-testid={`task-row-${t.id}`}
                  >
                    <td className="col-span-full min-w-0 sm:col-span-3 xl:max-w-[19rem] xl:!pl-5">
                      <Link to={taskPath} aria-label={`Open ${t.name}`} onClick={(e) => e.stopPropagation()} className="text-sm font-semibold [overflow-wrap:anywhere] hover:underline">{t.name}</Link>
                      <p className="mt-1 line-clamp-1 break-all text-muted-foreground" title={t.description || t.objective}>{t.description || t.objective || 'No description'}</p>
                      <p className="mt-1 text-[11px] text-muted-foreground">
                        {networks} {networks === 1 ? 'network' : 'networks'} · {domains} {domains === 1 ? 'domain' : 'domains'} · <span className="xl:sr-only 2xl:not-sr-only">Created </span><DateLabel value={t.created_at} />
                      </p>
                    </td>
                    <td className="col-span-full sm:col-span-1">
                      <div className="flex flex-wrap items-center gap-1.5 sm:justify-end xl:flex-col xl:items-start">
                        <StatusPill status={t.status} />
                        {selected ? <Badge variant="outline" className="border-primary/30 text-primary">Selected</Badge> : null}
                      </div>
                    </td>
                    <td data-testid={`concurrency-cell-${t.id}`}>
                      <span className="font-mono font-medium">{t.concurrency}</span> {t.concurrency === 1 ? 'worker' : 'workers'}
                      <p className="mt-1 whitespace-nowrap capitalize text-muted-foreground">{t.mode}<span className="sr-only"> mode</span></p>
                    </td>
                    <td>
                      <div className="min-w-24" title={`${cov.pct}% of in-scope targets tested`}>
                        <span className="mb-1 block text-muted-foreground xl:hidden">Targets tested</span>
                        <div className="flex flex-wrap justify-between gap-1 font-mono tabular-nums">
                          <span>{cov.tested}/{cov.total}<span className="sr-only"> tested</span></span>
                          <span className="text-muted-foreground">{cov.pct}%</span>
                        </div>
                        <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-muted">
                          <div className="h-full rounded-full bg-primary" style={{ width: `${Math.min(100, cov.pct || 0)}%` }} />
                        </div>
                      </div>
                    </td>
                    <td>
                      <span className="mb-1 block text-muted-foreground xl:hidden">Findings</span>
                      <FindingCounts counts={t.findings_counts} />
                    </td>
                    <td className="whitespace-nowrap tabular-nums">
                      <p>{fmtNum(t.tokens_used)} tokens</p>
                      {t.cost_usd != null ? <p className="mt-1 text-muted-foreground">${t.cost_usd.toFixed(2)}</p> : null}
                    </td>
                    <td className="col-span-full xl:whitespace-nowrap">
                      <span className="xl:hidden">Updated </span><DateLabel value={t.updated_at} />
                      <p className="mt-1 text-[11px] text-muted-foreground">
                        {t.last_activity_at ? <>Active <DateLabel value={t.last_activity_at} /></> : 'No activity'}
                      </p>
                    </td>
                    <td className="col-span-full border-t pt-3 xl:w-20 xl:border-0 xl:!pr-4" onClick={(e) => e.stopPropagation()}>
                      <div className="flex items-center gap-1 text-muted-foreground xl:min-w-max xl:justify-end">
                        {['running', 'pausing', 'paused', 'starting'].includes(t.status) ? (
                          <Button size="icon" variant="ghost" className="text-critical hover:bg-critical/10 hover:text-critical" title="Stop assessment" aria-label={`Stop ${t.name}`} onClick={() => actionMut.mutate({ id: t.id, action: 'stop' })}>
                            <Square className="h-4 w-4" aria-hidden="true" />
                          </Button>
                        ) : null}
                        <Button size="icon" variant="ghost" className="ml-auto" title="Open chat" aria-label={`Open chat for ${t.name}`} onClick={() => navigate(`${taskPath}?chat=open`)}>
                          <MessageSquare className="h-4 w-4" aria-hidden="true" />
                        </Button>
                        <Button size="icon" variant="ghost" title="More actions" aria-label={`More actions for ${t.name}`} aria-haspopup="dialog" onClick={() => setActionTaskId(t.id)}>
                          <Ellipsis className="h-5 w-5" aria-hidden="true" />
                        </Button>
                      </div>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      ) : null}

      {actionTask ? (
        <Modal open onClose={() => setActionTaskId(null)} title={actionTask.name}>
          <div className="mb-3 flex flex-wrap items-center gap-2">
            <StatusPill status={actionTask.status} />
            {actionTask.archived ? <Badge variant="outline">Archived</Badge> : null}
          </div>
          <div className="grid gap-1 [&>button]:justify-start [&>button]:gap-3 [&_svg]:size-4">
            <Button variant="ghost" onClick={() => navigate(`/tasks/${encodeURIComponent(actionTask.id)}`)}>
              <Eye aria-hidden="true" />Open assessment
            </Button>
            <Button
              variant="ghost"
              aria-label={`Select assessment ${actionTask.name}`}
              aria-pressed={selection === actionTask.id}
              onClick={() => {
                setSelection(actionTask.id)
                setActionTaskId(null)
                pushToast({ title: `Selected context: ${actionTask.name}`, tone: 'info' })
              }}
            >
              <Check aria-hidden="true" />Use as assessment filter
            </Button>
            <hr className="my-1" />
            {['draft', 'paused', 'stopped', 'interrupted', 'failed', 'completed'].includes(actionTask.status) ? (
              <Button variant="ghost" aria-label={`Start or resume ${actionTask.name}`} onClick={() => requestAction(actionTask.status === 'draft' ? 'start' : 'resume')}>
                <Play aria-hidden="true" />{actionTask.status === 'draft' ? 'Start assessment' : 'Resume assessment'}
              </Button>
            ) : null}
            {['running', 'starting'].includes(actionTask.status) ? (
              <Button variant="ghost" aria-label={`Pause ${actionTask.name}`} onClick={() => requestAction('pause')}>
                <Pause aria-hidden="true" />Pause assessment
              </Button>
            ) : null}
            {['running', 'pausing', 'paused', 'starting'].includes(actionTask.status) ? (
              <Button variant="ghost" className="text-critical hover:bg-critical/10 hover:text-critical" onClick={() => requestAction('stop')}>
                <Square aria-hidden="true" />Stop assessment
              </Button>
            ) : null}
            {actionTask.archived ? (
              <Button variant="ghost" aria-label={`Unarchive ${actionTask.name}`} onClick={() => requestAction('unarchive')}>
                <ArchiveRestore aria-hidden="true" />Unarchive assessment
              </Button>
            ) : (
              <Button variant="ghost" aria-label={`Archive ${actionTask.name}`} onClick={() => requestAction('archive')}>
                <Archive aria-hidden="true" />Archive assessment
              </Button>
            )}
            <hr className="my-1" />
            <Button
              variant="ghost"
              className="text-critical hover:bg-critical/10 hover:text-critical"
              aria-label={`Delete ${actionTask.name}`}
              onClick={() => { setActionTaskId(null); setDeleteTarget(actionTask); setDeleteConfirmText('') }}
            >
              <Trash2 aria-hidden="true" />Delete assessment
            </Button>
          </div>
        </Modal>
      ) : null}

      <Modal open={wizardOpen} onClose={() => setWizardOpen(false)} title="New assessment wizard" wide>
        <TaskWizard onDone={() => setWizardOpen(false)} />
      </Modal>

      <Modal open={Boolean(deleteTarget)} onClose={() => setDeleteTarget(null)} title="Delete assessment">
        <div className="space-y-3 text-sm">
          <p>This deletes task metadata and SQL records for <strong>{deleteTarget?.name}</strong>. This action requires typing the exact task name.</p>
          <Field label={`Type "${deleteTarget?.name}" to confirm`} htmlFor="delete-task-confirm">
            <Input id="delete-task-confirm" value={deleteConfirmText} onChange={(e) => setDeleteConfirmText(e.target.value)} />
          </Field>
          <div className="flex items-center gap-2">
            <input id="delete-vol" type="checkbox" checked={deleteVolume} onChange={(e) => setDeleteVolume(e.target.checked)} className="h-4 w-4" />
            <label htmlFor="delete-vol">Also delete sandbox workspace volume</label>
          </div>
          <div className="flex justify-end gap-2">
            <Button variant="outline" onClick={() => setDeleteTarget(null)}>Cancel</Button>
            <Button variant="destructive" disabled={deleteConfirmText !== deleteTarget?.name || deleteMut.isPending} onClick={() => deleteTarget && deleteMut.mutate(deleteTarget)}>
              Delete permanently
            </Button>
          </div>
        </div>
      </Modal>
    </div>
  )
}

export function NewTaskPage() {
  return (
    <div className="mx-auto max-w-3xl space-y-4">
      <PageHeader title="New assessment" subtitle="Review your authorization and save a draft in four steps. Starting a run is a separate action." />
      <div className="rounded-lg border border-border bg-card p-5">
        <TaskWizard />
      </div>
    </div>
  )
}
