import { useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { apiGet, apiSend, type Page } from '@/api/client'
import type { ApprovalItem, TaskItem } from '@/api/types'
import { fmtTime } from '@/lib/format'
import { useToast } from '@/components/Toaster'
import { ApprovalCard } from '@/components/ApprovalCard'
import { Button } from '@/components/ui/button'
import { Select } from '@/components/ui/controls'
import { EmptyState, ErrorBanner, LoadingBlock, PageHeader, StatusPill } from '@/components/ui/common'

interface TrustedRule {
  id: string
  rule_type?: string
  rule_value?: string
  engagement_id?: string | null
}

export function ApprovalsPage() {
  const [searchParams] = useSearchParams()
  const linkedApprovalId = searchParams.get('approval')
  const qc = useQueryClient()
  const { pushToast } = useToast()
  const [tab, setTab] = useState<'pending' | 'history'>('pending')
  const [taskFilter, setTaskFilter] = useState(searchParams.get('task_id') || '')
  const [lastDecision, setLastDecision] = useState<{ id: string; tool: string; status: string } | null>(null)

  const pendingQ = useQuery({
    queryKey: ['approvals', 'pending', taskFilter],
    queryFn: () => apiGet<Page<ApprovalItem> & { pending_count?: number }>(`/api/approvals?status=pending&limit=100${taskFilter ? `&task_id=${encodeURIComponent(taskFilter)}` : ''}`),
  })
  const historyQ = useQuery({
    queryKey: ['approvals', 'history', taskFilter],
    queryFn: () => apiGet<Page<ApprovalItem>>(`/api/approvals?status=approved,rejected&limit=50${taskFilter ? `&task_id=${encodeURIComponent(taskFilter)}` : ''}`),
  })
  const tasksQ = useQuery({ queryKey: ['tasks', 'approvals-filter'], queryFn: () => apiGet<Page<TaskItem>>('/api/tasks?limit=200') })
  const rulesQ = useQuery({ queryKey: ['approvals', 'trusted-rules'], queryFn: () => apiGet<Page<TrustedRule>>('/api/approvals/trusted-rules?limit=100') })
  const linkedQ = useQuery({
    queryKey: ['approvals', 'linked', linkedApprovalId],
    enabled: Boolean(linkedApprovalId),
    queryFn: () => apiGet<ApprovalItem>(`/api/approvals/${encodeURIComponent(linkedApprovalId || '')}`),
  })

  const taskNames = Object.fromEntries((tasksQ.data?.items || []).map((t) => [t.id, t.name]))
  const pendingItems = (pendingQ.data?.items || []).filter((item) => item.id !== linkedApprovalId)
  const historyItems = (historyQ.data?.items || []).filter((item) => item.id !== linkedApprovalId)
  const count = pendingQ.data?.pending_count ?? pendingQ.data?.total ?? pendingItems.length

  return (
    <div className="space-y-4" data-testid="approvals-page">
      <PageHeader
        title="Approval records"
        subtitle="Human-in-the-loop tool approvals with argument integrity and scoped trust rules"
        actions={
          <label className="flex items-center gap-2 text-xs">
            <span>Filter by task</span>
            <Select aria-label="Filter approvals by task" className="h-9 w-48" value={taskFilter} onChange={(e) => setTaskFilter(e.target.value)}>
              <option value="">All tasks</option>
              {(tasksQ.data?.items || []).map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}
            </Select>
          </label>
        }
      />

      {lastDecision ? (
        <div role="status" data-testid="last-decision-banner" className="flex items-center gap-2 rounded-md border border-border bg-card p-3 text-sm">
          <span>Last decision:</span>
          <StatusPill status={lastDecision.status} />
          <span className="font-mono text-xs">{lastDecision.tool}</span>
        </div>
      ) : null}

      {linkedApprovalId ? (
        <section aria-labelledby="linked-approval-heading" className="space-y-2">
          <h2 id="linked-approval-heading" className="text-sm font-semibold">Linked approval record</h2>
          {linkedQ.isLoading ? <LoadingBlock /> : null}
          {linkedQ.error ? <ErrorBanner error={linkedQ.error} onRetry={() => void linkedQ.refetch()} /> : null}
          {linkedQ.data ? (
            <ApprovalCard
              approval={linkedQ.data}
              taskName={linkedQ.data.task_id ? taskNames[linkedQ.data.task_id] : undefined}
              onDecided={(item, decision) => setLastDecision({ id: item.id, tool: item.tool_name, status: decision })}
            />
          ) : null}
        </section>
      ) : null}

      <div className="flex flex-wrap gap-2" role="tablist" aria-label="Approval views">
        <Button variant={tab === 'pending' ? 'default' : 'outline'} role="tab" aria-selected={tab === 'pending'} onClick={() => setTab('pending')} data-testid="pending-approvals-tab">
          Pending approvals <span className="ml-2 rounded-full bg-primary-foreground px-2 text-xs font-bold text-primary">{count}</span>
        </Button>
        <Button variant={tab === 'history' ? 'default' : 'outline'} role="tab" aria-selected={tab === 'history'} onClick={() => setTab('history')} data-testid="approval-history-tab">
          Decision history ({historyItems.length})
        </Button>
      </div>

      {tab === 'pending' ? (
        <div className="space-y-3" data-testid="pending-approvals-list">
          {pendingQ.isLoading ? <LoadingBlock /> : null}
          {pendingQ.error ? <ErrorBanner error={pendingQ.error} onRetry={() => void pendingQ.refetch()} /> : null}
          {pendingQ.data && pendingItems.length === 0 ? (
            <EmptyState title="No pending approvals" description="Tool calls requiring human review will appear here immediately over SSE." />
          ) : null}
          {pendingItems.map((a) => (
            <ApprovalCard
              key={a.id}
              approval={a}
              taskName={a.task_id ? taskNames[a.task_id] : undefined}
              onDecided={(item, decision) => setLastDecision({ id: item.id, tool: item.tool_name, status: decision })}
            />
          ))}

          {historyItems.length > 0 ? (
            <div className="pt-3">
              <h2 className="mb-2 text-sm font-semibold">Recent decisions</h2>
              <div className="space-y-1.5" data-testid="recent-decisions">
                {historyItems.slice(0, 6).map((h) => (
                  <div key={h.id} className="flex flex-wrap items-center justify-between gap-2 rounded border border-border bg-card px-3 py-2 text-xs">
                    <span className="font-mono">{h.tool_name}</span>
                    <div className="flex items-center gap-2"><StatusPill status={h.status} /><span className="text-muted-foreground">{fmtTime(h.decided_at || h.created_at)}</span></div>
                  </div>
                ))}
              </div>
            </div>
          ) : null}
        </div>
      ) : (
        <div className="overflow-x-auto rounded-lg border border-border bg-card">
          <table className="w-full text-left text-sm">
            <thead className="border-b border-border bg-muted/50 text-xs text-muted-foreground">
              <tr><th className="px-3 py-2">Decided at</th><th className="px-3 py-2">Tool</th><th className="px-3 py-2">Decision</th><th className="px-3 py-2">Decided by / via</th><th className="px-3 py-2">Task</th></tr>
            </thead>
            <tbody>
              {historyItems.map((h) => (
                <tr key={h.id} className="border-b border-border text-xs last:border-0">
                  <td className="px-3 py-2 text-muted-foreground">{fmtTime(h.decided_at || h.created_at)}</td>
                  <td className="px-3 py-2 font-mono">{h.tool_name}</td>
                  <td className="px-3 py-2"><StatusPill status={h.status} /></td>
                  <td className="px-3 py-2">{h.decided_by || 'operator'} ({h.decided_via || 'ui'})</td>
                  <td className="px-3 py-2">{h.task_id ? <Link to={`/tasks/${h.task_id}`} className="underline">{taskNames[h.task_id] || 'Task'}</Link> : '-'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <section className="rounded-lg border border-border bg-card p-4" aria-labelledby="trusted-rules-heading">
        <h2 id="trusted-rules-heading" className="text-base font-semibold">Trusted rules (scoped per task)</h2>
        <p className="mt-1 text-xs text-muted-foreground">Created via ApprovalCard trust scope options. Scope hard checks still apply to trusted rules.</p>
        <ul className="mt-3 space-y-1.5 text-xs">
          {(rulesQ.data?.items || []).map((r) => (
            <li key={r.id} className="flex items-center justify-between gap-2 rounded border border-border p-2">
              <span className="font-mono">{r.rule_type}: {r.rule_value} {r.engagement_id ? `(task ${r.engagement_id.slice(0, 8)})` : ''}</span>
              <Button
                size="sm"
                variant="outline"
                onClick={() => apiSend('DELETE', `/api/approvals/trusted-rules/${r.id}`).then(() => { void qc.invalidateQueries({ queryKey: ['approvals', 'trusted-rules'] }); pushToast({ title: 'Trusted rule deleted', tone: 'success' }) })}
              >
                Delete
              </Button>
            </li>
          ))}
          {rulesQ.data && rulesQ.data.items.length === 0 ? <li className="text-muted-foreground">No trusted rules defined.</li> : null}
        </ul>
      </section>
    </div>
  )
}
