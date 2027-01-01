import { useEffect, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Archive, Check, Eye, MessageSquare, Pause, Play, Plus, Square, Trash2 } from 'lucide-react'
import { apiGet, apiSend, type Page } from '@/api/client'
import type { TaskItem } from '@/api/types'
import { fmtNum, fmtTime } from '@/lib/format'
import { assessmentChatPath } from '@/lib/utils'
import { useToast } from '@/components/Toaster'
import { TaskWizard } from '@/components/TaskWizard'
import { useAssessment } from '@/components/AssessmentContext'
import { Badge } from '@/components/ui/badge'
import { ApiClientError } from '@/api/client'
import { Button } from '@/components/ui/button'
import { Field, Input, Select } from '@/components/ui/controls'
import { EmptyState, ErrorBanner, LoadingBlock, PageHeader, StatusPill } from '@/components/ui/common'
import { Modal } from '@/components/ui/modal'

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

  return (
    <div className="space-y-4" data-testid="tasks-page">
      <PageHeader
        title="Assessments"
        subtitle="Saved assessments and single-active execution (starting or resuming is only possible when no other assessment is active)"
        actions={
          <>
            <Button variant="outline" onClick={() => navigate('/tasks/new')}>Full-page wizard</Button>
            <Button onClick={() => setWizardOpen(true)} data-testid="open-new-task-wizard"><Plus className="mr-1 h-4 w-4" aria-hidden="true" />New assessment</Button>
          </>
        }
      />

      <div className="flex flex-wrap gap-3 rounded-lg border border-border bg-card p-3">
        <div className="min-w-56 flex-1">
          <label htmlFor="tasks-search" className="sr-only">Search assessments</label>
          <Input id="tasks-search" placeholder="Search name, company, objective..." value={search} onChange={(e) => setSearch(e.target.value)} />
        </div>
        <label className="flex items-center gap-2 text-sm">
          <span className="text-xs text-muted-foreground">Status</span>
          <Select aria-label="Filter assessments by status" className="h-10 w-40" value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
            <option value="">All statuses</option>
            {['draft', 'starting', 'running', 'pausing', 'paused', 'stopping', 'completed', 'stopped', 'interrupted', 'failed'].map((s) => <option key={s} value={s}>{s}</option>)}
          </Select>
        </label>
        <Button size="sm" variant={archivedView ? 'default' : 'outline'} className="h-10" onClick={() => setArchivedView((v) => !v)}>
          {archivedView ? 'Back to saved assessments' : 'View archived'}
        </Button>
      </div>

      {tasksQ.isLoading ? <LoadingBlock /> : null}
      {tasksQ.error ? <ErrorBanner error={tasksQ.error} onRetry={() => void tasksQ.refetch()} /> : null}
      {!tasksQ.isLoading && items.length === 0 ? (
        <EmptyState title={archivedView ? "No archived assessments" : "No assessments saved yet"} description={archivedView ? "Archived assessments appear here." : "Save an assessment as a draft and start it later. Creating or selecting an assessment never starts execution automatically."} actionLabel={archivedView ? undefined : "Create an assessment"} onAction={archivedView ? undefined : () => setWizardOpen(true)} />
      ) : null}

      {items.length > 0 ? (
        <div className="overflow-x-auto rounded-lg border border-border bg-card">
          <table className="w-full text-left text-sm">
            <thead className="border-b border-border bg-muted/50 text-xs text-muted-foreground">
              <tr>
                <th className="px-3 py-3 font-medium">Assessment</th>
                <th className="px-3 py-3 font-medium">Status</th>
                <th className="px-3 py-3 font-medium">Workers (configured)</th>
                <th className="px-3 py-3 font-medium">Target progress</th>
                <th className="px-3 py-3 font-medium">Findings</th>
                <th className="px-3 py-3 font-medium">Tokens / cost</th>
                <th className="px-3 py-3 font-medium">Updated</th>
                <th className="px-3 py-3 font-medium">Actions</th>
              </tr>
            </thead>
            <tbody>
              {items.map((t) => {
                const cov = t.coverage || { tested: 0, total: 0, pct: 0 }
                const fc = t.findings_counts
                return (
                  <tr
                    key={t.id}
                    className="cursor-pointer border-b border-border last:border-0 hover:bg-accent/40"
                    onClick={() => navigate(`/tasks/${encodeURIComponent(t.id)}`)}
                    data-testid={`task-row-${t.id}`}
                  >
                    <td className="max-w-xs px-3 py-3">
                      <p className="font-medium">{t.name}</p>
                      <p className="line-clamp-1 text-xs text-muted-foreground" title={t.description || t.objective}>{t.description || t.objective || 'No description'}</p>
                      <p className="mt-0.5 font-mono text-[11px] text-muted-foreground">
                        {(t.scope?.allowed_networks || []).length} nets, {(t.scope?.allowed_domains || []).length} domains · created {fmtTime(t.created_at)}
                      </p>
                    </td>
                    <td className="px-3 py-3">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <StatusPill status={t.status} />
                        {selection === t.id ? <Badge variant="secondary">Selected</Badge> : null}
                        {['running', 'starting'].includes(t.status) ? <Badge variant="verified">Running</Badge> : null}
                      </div>
                    </td>
                    <td className="px-3 py-3 text-xs" data-testid={`concurrency-cell-${t.id}`}>
                      <span className="font-mono font-semibold">{t.concurrency}</span> workers
                      <p className="text-[11px] text-muted-foreground">{t.mode} mode</p>
                    </td>
                    <td className="px-3 py-3 text-xs">
                      <span title={`${cov.pct}% of anchored in-scope targets tested`}>{cov.tested}/{cov.total} tested ({cov.pct}%)</span>
                      <div className="mt-1 h-1.5 w-24 overflow-hidden rounded bg-muted"><div className="h-full bg-emerald-600" style={{ width: `${Math.min(100, cov.pct || 0)}%` }} /></div>
                    </td>
                    <td className="px-3 py-3 font-mono text-xs">
                      {fc ? <span title="Critical / High / Medium / Low"><span className="text-red-700 dark:text-red-400">{fc.critical || 0}</span> / <span className="text-orange-700 dark:text-orange-400">{fc.high || 0}</span> / <span className="text-amber-800 dark:text-amber-300">{fc.medium || 0}</span> / <span className="text-sky-700 dark:text-sky-400">{fc.low || 0}</span></span> : '-'}
                    </td>
                    <td className="px-3 py-3 font-mono text-xs">{fmtNum(t.tokens_used || 0)}{t.cost_usd !== null && t.cost_usd !== undefined ? ` · $${t.cost_usd.toFixed(2)}` : ''}</td>
                    <td className="px-3 py-3 text-xs text-muted-foreground">
                      <div>Updated {fmtTime(t.updated_at)}</div>
                      <div>Activity: {t.last_activity_at ? fmtTime(t.last_activity_at) : 'No recorded activity'}</div>
                    </td>
                    <td className="px-3 py-3" onClick={(e) => e.stopPropagation()}>
                      <div className="flex flex-wrap items-center gap-1">
                        <Button size="sm" variant={selection === t.id ? 'secondary' : 'ghost'} title="Select assessment context (does not start execution)" aria-label={`Select assessment ${t.name}`} onClick={() => { setSelection(t.id); pushToast({ title: `Selected context: ${t.name}`, tone: 'info' }) }}><Check className="h-4 w-4" aria-hidden="true" /></Button>
                        <Button size="sm" variant="outline" aria-label={`Open chat for ${t.name}`} onClick={() => navigate(`/tasks/${encodeURIComponent(t.id)}?chat=open`)}>
                          <MessageSquare className="mr-1 h-4 w-4" aria-hidden="true" />Chat
                        </Button>
                        <Button size="sm" variant="ghost" title="Open assessment" aria-label={`Open ${t.name}`} onClick={() => navigate(`/tasks/${encodeURIComponent(t.id)}`)}><Eye className="h-4 w-4" aria-hidden="true" /></Button>
                        {['draft', 'paused', 'stopped', 'interrupted', 'failed', 'completed'].includes(t.status) ? (
                          <Button size="sm" variant="ghost" title="Start or resume" aria-label={`Start or resume ${t.name}`} onClick={() => actionMut.mutate({ id: t.id, action: t.status === 'draft' ? 'start' : 'resume' })}><Play className="h-4 w-4" aria-hidden="true" /></Button>
                        ) : null}
                        {['running', 'starting'].includes(t.status) ? (
                          <Button size="sm" variant="ghost" title="Pause task" aria-label={`Pause ${t.name}`} onClick={() => actionMut.mutate({ id: t.id, action: 'pause' })}><Pause className="h-4 w-4" aria-hidden="true" /></Button>
                        ) : null}
                        {['running', 'pausing', 'paused', 'starting'].includes(t.status) ? (
                          <Button size="sm" variant="ghost" title="Stop assessment" aria-label={`Stop ${t.name}`} onClick={() => actionMut.mutate({ id: t.id, action: 'stop' })}><Square className="h-4 w-4" aria-hidden="true" /></Button>
                        ) : null}
                        {t.archived ? (
                          <Button size="sm" variant="ghost" title="Unarchive assessment" aria-label={`Unarchive ${t.name}`} onClick={() => actionMut.mutate({ id: t.id, action: 'unarchive' })}>Unarchive</Button>
                        ) : (
                          <Button size="sm" variant="ghost" title="Archive assessment" aria-label={`Archive ${t.name}`} onClick={() => actionMut.mutate({ id: t.id, action: 'archive' })}><Archive className="h-4 w-4" aria-hidden="true" /></Button>
                        )}
                        <Button size="sm" variant="ghost" title="Delete assessment" aria-label={`Delete ${t.name}`} onClick={() => { setDeleteTarget(t); setDeleteConfirmText('') }}><Trash2 className="h-4 w-4" aria-hidden="true" /></Button>
                      </div>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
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
      <PageHeader title="New assessment" subtitle="4-step authorized assessment creation wizard (saves without starting by default)" />
      <div className="rounded-lg border border-border bg-card p-5">
        <TaskWizard />
      </div>
    </div>
  )
}
