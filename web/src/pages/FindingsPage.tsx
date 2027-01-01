import { useEffect, useMemo, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { ChevronDown, ChevronRight, Download, FileText, FlaskConical, Link2, Search, X } from 'lucide-react'
import { apiGet, apiSend, triggerDownload, type Page } from '@/api/client'
import type { AssetItem, FindingDetail, FindingItem, RetestItem, TaskItem } from '@/api/types'
import { fmtTime } from '@/lib/format'
import { assessmentChatPath, cn } from '@/lib/utils'
import { useToast } from '@/components/Toaster'
import { ReportBuilder } from '@/components/ReportBuilder'
import { useAssessment } from '@/components/AssessmentContext'
import { RetestModal } from '@/components/RetestModal'
import { SafeMarkdown } from '@/components/SafeMarkdown'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Field, Input, Select, Textarea } from '@/components/ui/controls'
import { EmptyState, ErrorBanner, LoadingBlock, PageHeader, RetestBadge, SeverityBadge, StatusPill } from '@/components/ui/common'
import { Modal } from '@/components/ui/modal'

interface FindingListResponse extends Page<FindingItem> {
  summary?: { total: number; by_status: Record<string, number>; by_severity: Record<string, number> }
  groups?: { key: string; label: string; count: number; items: FindingItem[] }[]
}

const markerStyles: Record<string, string> = {
  total: 'bg-primary',
  pending: 'bg-muted-foreground',
  critical: 'bg-critical',
  high: 'bg-high',
  medium: 'bg-medium',
  low: 'bg-low',
}

function FindingExpandRow({ findingId, taskName }: { findingId: string; taskName?: string }) {
  const { pushToast } = useToast()
  const qc = useQueryClient()
  const detailQ = useQuery({
    queryKey: ['finding', findingId],
    queryFn: () => apiGet<FindingDetail & {
      evidence: FindingDetail['evidence']
      retests?: RetestItem[]
      verification_records?: { id: string; reviewer?: string; method?: string; created_at?: string; evidence_ids?: string[] }[]
      traffic?: { id: number; method: string; host: string; path: string; status_code?: number }[]
      assets?: { id: string; value: string }[]
    }>(`/api/findings/${encodeURIComponent(findingId)}`),
  })
  const [linkEv, setLinkEv] = useState('')
  const [statusBusy, setStatusBusy] = useState(false)
  const [manualFixedNote, setManualFixedNote] = useState('')

  if (detailQ.isLoading) return <LoadingBlock rows={1} />
  if (detailQ.error) return <ErrorBanner error={detailQ.error} onRetry={() => void detailQ.refetch()} />
  const d = detailQ.data!
  const evidenceIds = (d.evidence || []).map((e) => e.id)

  return (
    <div className="space-y-5 border-y bg-muted/30 p-4 text-sm [overflow-wrap:anywhere] sm:p-6" data-testid={`finding-detail-${findingId}`}>
      <div className="flex flex-wrap gap-2">
        <StatusPill status={d.status} />
        <RetestBadge status={d.retest_status} />
        {d.vuln_type ? <Badge variant="outline">{d.vuln_type}</Badge> : null}
        {taskName ? <Badge variant="secondary">{taskName}</Badge> : null}
      </div>

      <div>
        <h3 className="mb-1 text-xs font-semibold tracking-wide text-muted-foreground">Description</h3>
        <SafeMarkdown text={d.description || 'No description recorded.'} />
      </div>
      <div>
        <h3 className="mb-1 text-xs font-semibold tracking-wide text-muted-foreground">Reproduction steps</h3>
        <SafeMarkdown text={d.reproduction_steps || 'No reproduction steps recorded.'} />
      </div>
      <div>
        <h3 className="mb-1 text-xs font-semibold tracking-wide text-muted-foreground">Remediation</h3>
        <SafeMarkdown text={d.remediation || 'No remediation recorded.'} />
      </div>

      <div>
        <h3 className="mb-2 text-xs font-semibold tracking-wide text-muted-foreground">Evidence ({(d.evidence || []).length})</h3>
        {(d.evidence || []).length === 0 ? <p className="text-xs text-muted-foreground">No evidence linked yet.</p> : (
          <ul className="space-y-2">
            {(d.evidence || []).map((ev) => (
              <li key={ev.id} className="rounded-md border border-border bg-card p-2.5 text-xs">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <code className="break-all">ID {ev.id}</code>
                  <code className="font-mono">sha256 {(ev.sha256 || '').slice(0, 16) || 'n/a'}...</code>
                  <span className="text-muted-foreground">{ev.tool_name}</span>
                </div>
                {ev.content_preview ? <pre className="mt-1 max-h-24 overflow-auto whitespace-pre-wrap font-mono">{ev.content_preview}</pre> : null}
                {ev.artifact_id ? <a href={`/api/artifacts/${ev.artifact_id}/raw`} className="mt-1 inline-block underline">View full artifact</a> : null}
              </li>
            ))}
          </ul>
        )}
        <form
          className="mt-3 flex flex-wrap items-center gap-2"
          onSubmit={(e) => {
            e.preventDefault()
            apiSend('POST', `/api/findings/${encodeURIComponent(findingId)}/evidence-links`, { evidence_ids: linkEv.split(/[\s,]+/).filter(Boolean) })
              .then(() => { setLinkEv(''); void qc.invalidateQueries({ queryKey: ['finding', findingId] }); pushToast({ title: 'Evidence linked', tone: 'success' }) })
              .catch((err) => pushToast({ title: 'Link evidence failed', description: String(err), tone: 'error' }))
          }}
        >
          <label htmlFor={`link-ev-${findingId}`} className="text-xs font-medium">Link evidence IDs</label>
          <Input id={`link-ev-${findingId}`} className="h-9 w-full text-xs sm:w-56" value={linkEv} onChange={(e) => setLinkEv(e.target.value)} placeholder="evidence UUID(s)" />
          <Button size="sm" variant="outline" type="submit" disabled={!linkEv.trim()}><Link2 className="mr-1 h-3 w-3" aria-hidden="true" />Link evidence</Button>
        </form>
      </div>

      {(d.traffic || []).length > 0 ? (
        <div>
          <h3 className="mb-1 text-xs font-semibold tracking-wide text-muted-foreground">Linked HTTP traffic</h3>
          <ul className="space-y-1 text-xs font-mono">
            {(d.traffic || []).map((t) => <li key={t.id}><Link className="underline" to={`/traffic?interaction=${t.id}`}>{t.method} {t.host}{t.path} -&gt; {t.status_code}</Link></li>)}
          </ul>
        </div>
      ) : null}

      {(d.verification_records || []).length > 0 ? (
        <div>
          <h3 className="mb-1 text-xs font-semibold tracking-wide text-muted-foreground">Verification history</h3>
          <ul className="space-y-1 text-xs">
            {(d.verification_records || []).map((v) => <li key={v.id}>{v.method} by {v.reviewer || 'operator'} at {fmtTime(v.created_at)}</li>)}
          </ul>
        </div>
      ) : null}

      <div>
        <h3 className="mb-2 text-xs font-semibold tracking-wide text-muted-foreground">Retest timeline ({(d.retests || []).length})</h3>
        {(d.retests || []).length === 0 ? <p className="text-xs text-muted-foreground">No retests run yet.</p> : (
          <ol className="space-y-2 border-l-2 border-border pl-3" data-testid={`retest-timeline-${findingId}`}>
            {(d.retests || []).map((r) => (
              <li key={r.id} className="text-xs" data-testid={`retest-entry-${r.id}`}>
                <div className="flex flex-wrap items-center gap-2">
                  <StatusPill status={r.status} />
                  {r.conclusion ? <RetestBadge status={r.conclusion} /> : null}
                  <span className="text-muted-foreground">{fmtTime(r.created_at)}</span>
                  {r.session_id ? <Link to={assessmentChatPath(d.engagement_id, r.session_id)} className="underline">View retest session</Link> : null}
                </div>
                {r.notes ? <p className="mt-1 text-muted-foreground">{r.notes}</p> : null}
                {(r.evidence_ids || []).length > 0 ? <p className="font-mono text-[11px] text-muted-foreground">Cited steps: {(r.evidence_ids || []).join(', ')}</p> : null}
              </li>
            ))}
          </ol>
        )}
        {evidenceIds.length === 0 ? <p className="sr-only">No linked evidence IDs</p> : null}
      </div>

      <div className="flex flex-wrap items-end gap-2 border-t border-border pt-3">
        <div className="w-full space-y-1 sm:w-64">
          <label htmlFor={`manual-note-${findingId}`} className="text-xs font-medium">Manual disposition note (audit)</label>
          <Input id={`manual-note-${findingId}`} className="h-9 text-xs" value={manualFixedNote} onChange={(e) => setManualFixedNote(e.target.value)} placeholder="Reason for manual override" />
        </div>
        <Button
          size="sm"
          variant="outline"
          disabled={statusBusy || !manualFixedNote.trim()}
          onClick={() => {
            setStatusBusy(true)
            apiSend('POST', `/api/findings/${encodeURIComponent(findingId)}/retest-disposition`, { retest_status: 'fixed', reason: manualFixedNote })
              .then(() => { setManualFixedNote(''); void qc.invalidateQueries({ queryKey: ['finding', findingId] }); void qc.invalidateQueries({ queryKey: ['findings'] }); pushToast({ title: 'Disposition updated', tone: 'success' }) })
              .catch((err) => pushToast({ title: 'Disposition override failed', description: err instanceof Error ? err.message : String(err), tone: 'error' }))
              .finally(() => setStatusBusy(false))
          }}
        >
          Mark as fixed
        </Button>
      </div>
    </div>
  )
}

export function FindingsPanel({ fixedTaskId }: { fixedTaskId?: string }) {
  const [searchParams, setSearchParams] = useSearchParams()
  const { pushToast } = useToast()
  const qc = useQueryClient()
  const initialGroup = fixedTaskId ? 'none' : (searchParams.get('group') || 'none')
  const [groupBy, setGroupBy] = useState(initialGroup)
  const [statusFilter, setStatusFilter] = useState(searchParams.get('status') === 'candidate,pending' ? 'candidate,pending' : '')
  const [severityFilter, setSeverityFilter] = useState<string[]>([])
  const [taskFilter, setTaskFilter] = useState(fixedTaskId || searchParams.get('task_id') || '')
  const [vulnFilter, setVulnFilter] = useState('')

  const [q, setQ] = useState('')
  const [sortBy, setSortBy] = useState('severity')
  const [expanded, setExpanded] = useState<string | null>(searchParams.get('expand'))
  const [retestFinding, setRetestFinding] = useState<FindingItem | null>(null)
  const [verifyFinding, setVerifyFinding] = useState<FindingItem | null>(null)
  const [verifyEvIds, setVerifyEvIds] = useState('')
  const [verifyNote, setVerifyNote] = useState('')
  const [retractIds, setRetractIds] = useState<string[]>([])
  const [retractReason, setReasRetractReason] = useState('')
  const [selectedIds, setSelectedIds] = useState<string[]>([])
  const [assignTaskId, setAssignTaskId] = useState('')
  const [exportModalOpen, setExportModalOpen] = useState(false)
  const [reportModalOpen, setReportModalOpen] = useState(false)

  useEffect(() => {
    const ex = searchParams.get('expand')
    if (ex) setExpanded(ex)
  }, [searchParams])

  const params = new URLSearchParams()
  params.set('limit', '200')
  params.set('group_by', groupBy)
  if (statusFilter) params.set('status', statusFilter)
  if (severityFilter.length) params.set('severity', severityFilter.join(','))
  if (taskFilter) params.set('task_id', taskFilter)
  if (vulnFilter) params.set('vuln_type', vulnFilter)
  if (q) params.set('q', q)

  const findingsQ = useQuery({
    queryKey: ['findings', groupBy, statusFilter, severityFilter.join(','), taskFilter, vulnFilter, q],
    queryFn: () => apiGet<FindingListResponse>(`/api/findings?${params.toString()}`),
  })
  const tasksQ = useQuery({ queryKey: ['tasks', 'findings'], queryFn: () => apiGet<Page<TaskItem>>('/api/tasks?limit=200') })
  const assetsQ = useQuery({ queryKey: ['assets', 'findings-map'], queryFn: () => apiGet<Page<AssetItem>>('/api/assets?limit=200') })

  const vulnTypes = Array.from(new Set((findingsQ.data?.items || []).map((f) => f.vuln_type).filter((x): x is string => Boolean(x))))
  const taskNameMap = useMemo(() => Object.fromEntries((tasksQ.data?.items || []).map((t) => [t.id, t.name])), [tasksQ.data])
  const assetValueMap = useMemo(() => Object.fromEntries((assetsQ.data?.items || []).map((a) => [a.id, a.value])), [assetsQ.data])

  let rows = findingsQ.data?.items || []
  rows = [...rows].sort((a, b) => {
    const order: Record<string, number> = { critical: 0, high: 1, medium: 2, low: 3, info: 4 }
    if (sortBy === 'newest') return String(b.created_at || '').localeCompare(String(a.created_at || ''))
    if (sortBy === 'oldest') return String(a.created_at || '').localeCompare(String(b.created_at || ''))
    if (sortBy === 'retested') return String(b.retest_status || '').localeCompare(String(a.retest_status || ''))
    return (order[a.severity] ?? 9) - (order[b.severity] ?? 9)
  })

  const summary = findingsQ.data?.summary
  const byStatus = summary?.by_status || {}
  const bySev = summary?.by_severity || {}

  const setGroup = (g: string) => {
    setGroupBy(g)
    if (!fixedTaskId) {
      const next = new URLSearchParams(searchParams)
      if (g === 'none') next.delete('group'); else next.set('group', g)
      setSearchParams(next, { replace: true })
    }
  }

  const renderRow = (f: FindingItem) => {
    const isExpanded = expanded === f.id
    const vals = (f.asset_ids || []).map((id) => assetValueMap[id]).filter(Boolean)
    return (
      <tbody key={f.id} className="block border-t xl:table-row-group">
        <tr
          className={cn(
            'grid grid-cols-[auto_1fr_auto] items-center gap-3 p-4 transition-colors hover:bg-accent/30 xl:table-row xl:[&>td]:px-2 xl:[&>td]:py-4',
            (isExpanded || selectedIds.includes(f.id)) && 'bg-primary/5',
          )}
          data-testid={`finding-row-${f.id}`}
        >
          <td className="xl:w-12 xl:!pl-5">
            <input
              type="checkbox"
              aria-label={`Select finding ${f.title}`}
              checked={selectedIds.includes(f.id)}
              onChange={(e) => setSelectedIds(e.target.checked ? [...selectedIds, f.id] : selectedIds.filter((x) => x !== f.id))}
              className="block h-4 w-4"
            />
          </td>
          <td className="xl:w-24"><SeverityBadge severity={f.severity} /></td>
          <td className="xl:w-10">
            <Button size="icon" className="h-8 w-8 text-muted-foreground" variant="ghost" aria-label={isExpanded ? `Collapse ${f.title}` : `Expand ${f.title}`} aria-expanded={isExpanded} onClick={() => setExpanded(isExpanded ? null : f.id)}>
              {isExpanded ? <ChevronDown className="h-4 w-4" aria-hidden="true" /> : <ChevronRight className="h-4 w-4" aria-hidden="true" />}
            </Button>
          </td>
          <td className="col-span-full min-w-0 space-y-1 [overflow-wrap:anywhere] xl:max-w-md">
            <button type="button" className="block text-left font-semibold hover:underline" aria-expanded={isExpanded} onClick={() => setExpanded(isExpanded ? null : f.id)}>
              <span className={f.status === 'retracted' ? 'line-through text-muted-foreground' : ''}>{f.title}</span>
            </button>
            {f.description ? <p className="line-clamp-1 text-xs text-muted-foreground">{f.description}</p> : null}
            <div className="text-xs text-muted-foreground">
              {f.engagement_id ? <Link to={`/tasks/${f.engagement_id}`} className="underline decoration-muted-foreground/40 underline-offset-2 hover:text-foreground">{taskNameMap[f.engagement_id] || 'Assessment'}</Link> : 'Standalone'}
            </div>
          </td>
          <td className="col-span-full min-w-0 xl:w-48">
            <div className="flex flex-wrap gap-1">
              {vals.slice(0, 3).map((v) => <span key={v} title={v} className="max-w-[180px] truncate rounded bg-muted px-1.5 py-0.5 font-mono text-[11px]">{v}</span>)}
              {vals.length === 0 ? <span className="text-xs text-muted-foreground">No assets</span> : null}
            </div>
          </td>
          <td className="col-span-full text-xs text-muted-foreground xl:w-28">
            <span className="xl:hidden">Created </span>
            <time title={fmtTime(f.created_at)} dateTime={f.created_at || undefined}>
              {f.created_at ? new Date(f.created_at).toLocaleDateString(undefined, {month: 'short', day: 'numeric', year: 'numeric'}) : '—'}
            </time>
          </td>
          <td className="col-span-2 min-w-0 space-y-1.5 xl:w-36">
            <label htmlFor={`fstatus-${f.id}`} className="sr-only">Status for {f.title}</label>
            <Select
              id={`fstatus-${f.id}`}
              className="h-9 w-full max-w-36 bg-card text-xs capitalize"
              value={f.status}
              onChange={(e) => {
                const v = e.target.value
                if (v === '__verify') { setVerifyFinding(f); setVerifyEvIds(''); return }
                if (v === '__retract') { setRetractIds([f.id]); setReasRetractReason(''); return }
                if (v !== f.status) { setRetractIds([f.id]); setReasRetractReason('') }
              }}
            >
              <option value={f.status} disabled>{f.status}</option>
              {f.status !== 'verified' ? <option value="__verify">Verify...</option> : null}
              {f.status !== 'retracted' ? <option value="__retract">Retract...</option> : null}
            </Select>
            {f.retest_status ? <div><span className="sr-only">Last retest </span><RetestBadge status={f.retest_status} /></div> : null}
          </td>
          <td className="text-right xl:w-28 xl:!pr-5">
            <Button size="sm" variant="outline" onClick={() => setRetestFinding(f)} aria-label={`Retest ${f.title}`} data-testid={`retest-button-${f.id}`}>
              <FlaskConical className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />Retest
            </Button>
          </td>
        </tr>
        {isExpanded ? (
          <tr className="block xl:table-row">
            <td colSpan={8} className="block xl:table-cell">
              <FindingExpandRow findingId={f.id} taskName={f.engagement_id ? taskNameMap[f.engagement_id] : undefined} />
            </td>
          </tr>
        ) : null}
      </tbody>
    )
  }

  const tableHead = (
    <thead className="block bg-muted/50 text-xs text-muted-foreground xl:table-header-group">
      <tr className="block py-3 pl-4 xl:table-row xl:[&>th]:px-2 xl:[&>th]:py-3 xl:[&>th]:font-medium">
        <th className="block xl:table-cell xl:!pl-5">
          <label className="flex items-center gap-3 font-medium">
            <input type="checkbox" aria-label="Select all findings on page" checked={rows.length > 0 && rows.every((r) => selectedIds.includes(r.id))} onChange={(e) => setSelectedIds(e.target.checked ? rows.map((r) => r.id) : [])} className="h-4 w-4" />
            <span className="xl:hidden">Select all on page</span>
          </label>
        </th>
        <th className="hidden xl:table-cell">Severity</th>
        <th className="hidden xl:table-cell"><span className="sr-only">Expand</span></th>
        <th className="hidden xl:table-cell">Finding</th>
        <th className="hidden xl:table-cell">Assets</th>
        <th className="hidden xl:table-cell">Created</th>
        <th className="hidden xl:table-cell">Status</th>
        <th className="hidden text-center xl:table-cell">Actions</th>
      </tr>
    </thead>
  )

  const statCards = [
    { key: 'total', label: 'Total findings', value: summary?.total ?? rows.length, onClick: () => { setStatusFilter(''); setSeverityFilter([]) }, active: !statusFilter && severityFilter.length === 0 },
    { key: 'pending', label: 'Pending', value: (byStatus.candidate || 0) + (byStatus.pending || 0), onClick: () => { setSeverityFilter([]); setStatusFilter('candidate,pending') }, active: statusFilter === 'candidate,pending' },
    { key: 'critical', label: 'Critical', value: bySev.critical || 0, onClick: () => { setStatusFilter(''); setSeverityFilter(['critical']) }, active: severityFilter.length === 1 && severityFilter[0] === 'critical' },
    { key: 'high', label: 'High', value: bySev.high || 0, onClick: () => { setStatusFilter(''); setSeverityFilter(['high']) }, active: severityFilter.length === 1 && severityFilter[0] === 'high' },
    { key: 'medium', label: 'Medium', value: bySev.medium || 0, onClick: () => { setStatusFilter(''); setSeverityFilter(['medium']) }, active: severityFilter.length === 1 && severityFilter[0] === 'medium' },
    { key: 'low', label: 'Low', value: bySev.low || 0, onClick: () => { setStatusFilter(''); setSeverityFilter(['low']) }, active: severityFilter.length === 1 && severityFilter[0] === 'low' },
  ]

  const filtered = Boolean(q || statusFilter || severityFilter.length || vulnFilter || (!fixedTaskId && taskFilter))
  const clearFilters = () => {
    setQ('')
    setStatusFilter('')
    setSeverityFilter([])
    setVulnFilter('')
    setTaskFilter(fixedTaskId || '')
  }

  const filterQuery = new URLSearchParams()
  if (statusFilter) filterQuery.set('status', statusFilter)
  if (severityFilter.length) filterQuery.set('severity', severityFilter.join(','))
  if (taskFilter) filterQuery.set('task_id', taskFilter)

  return (
    <div className="space-y-4" data-testid="findings-panel">
      <div className="space-y-2.5">
        <div className="grid grid-cols-2 gap-px overflow-hidden rounded-lg border bg-border sm:grid-cols-3 xl:grid-cols-6" role="group" aria-label="Finding counts and quick filters">
          {statCards.map((c) => (
            <button
              key={c.key}
              type="button"
              onClick={c.onClick}
              aria-pressed={c.active}
              className={cn(
                'relative bg-card px-4 py-3 text-left transition-colors hover:bg-accent focus-visible:z-10 focus-visible:outline-offset-[-3px] sm:px-5 sm:py-4',
                c.active && 'shadow-[inset_0_-2px_0_hsl(var(--primary))]',
              )}
            >
              <span className="flex items-center gap-2 text-xs font-medium text-muted-foreground">
                <span aria-hidden="true" className={cn('h-2 w-2 rounded-full', markerStyles[c.key])} />{c.label}
              </span>
              <span className="mt-1.5 block text-2xl font-semibold tabular-nums tracking-tight">{findingsQ.data ? c.value : '—'}</span>
            </button>
          ))}
        </div>
        <p className="text-xs text-muted-foreground" role="status">
          {summary ? <>{byStatus.verified || 0} verified · {byStatus.candidate || 0} candidate{byStatus.candidate !== 1 ? 's' : ''}</> : null}
        </p>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap gap-1 rounded-lg border bg-card p-1" role="group" aria-label="Findings grouping">
          {[
            { key: 'none', label: 'All findings' },
            { key: 'task', label: 'By assessment' },
            { key: 'asset', label: 'By asset' },
          ].map((g) => (
            <Button key={g.key} size="sm" variant="ghost" className={cn('h-8 px-2 text-xs sm:px-3 sm:text-[13px]', groupBy === g.key ? 'bg-accent' : 'text-muted-foreground')} aria-pressed={groupBy === g.key} onClick={() => setGroup(g.key)}>
              {g.label}
            </Button>
          ))}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <div role="group" aria-label="Export findings" className="flex items-center divide-x rounded-md border bg-card">
            <span className="hidden items-center gap-2 px-3 text-xs text-muted-foreground sm:flex"><Download className="h-3.5 w-3.5" aria-hidden="true" />Export</span>
            <Button size="sm" className="rounded-none px-2.5 text-xs" variant="ghost" aria-label="Export CSV" onClick={() => triggerDownload(`/api/findings/export.csv?${filterQuery.toString()}`)}>CSV</Button>
            <Button size="sm" className="rounded-none px-2.5 text-xs" variant="ghost" aria-label="Export JSON" onClick={() => triggerDownload(`/api/findings/export.json?${filterQuery.toString()}`)}>JSON</Button>
            <Button size="sm" className="rounded-l-none px-2.5 text-xs" variant="ghost" aria-label="Export full ZIP report" onClick={() => setExportModalOpen(true)}>ZIP</Button>
          </div>
          <Button size="sm" className="gap-1.5 text-[13px]" onClick={() => setReportModalOpen(true)} data-testid="open-report-builder"><FileText className="h-4 w-4" aria-hidden="true" />Report builder</Button>
        </div>
      </div>

      <div className="space-y-3 rounded-lg border bg-card p-4">
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-4 xl:grid-cols-6">
          <div className="relative col-span-2 lg:col-span-4 xl:col-span-2">
            <label htmlFor="findings-q" className="sr-only">Search findings</label>
            <Search className="pointer-events-none absolute left-3 top-3 h-4 w-4 text-muted-foreground" aria-hidden="true" />
            <Input type="search" id="findings-q" className="pl-9 text-[13px]" placeholder="Search title or description…" value={q} onChange={(e) => setQ(e.target.value)} />
          </div>
          <Select aria-label="Findings status filter" className="min-w-0 text-[13px]" value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
            <option value="">All statuses</option>
            <option value="verified">Verified</option>
            <option value="candidate">Candidate</option>
            <option value="pending">Pending</option>
            <option value="candidate,pending">Candidate + Pending</option>
            <option value="retracted">Retracted</option>
          </Select>
          <Select aria-label="Findings task filter" className="min-w-0 text-[13px]" value={taskFilter} onChange={(e) => setTaskFilter(e.target.value)} disabled={Boolean(fixedTaskId)}>
            <option value="">All assessments</option>
            <option value="standalone">Standalone</option>
            {taskFilter && taskFilter !== 'standalone' && !taskNameMap[taskFilter] ? <option value={taskFilter}>Selected assessment</option> : null}
            {(tasksQ.data?.items || []).map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}
          </Select>
          <Select aria-label="Vulnerability type filter" className="min-w-0 text-[13px]" value={vulnFilter} onChange={(e) => setVulnFilter(e.target.value)}>
            <option value="">All types</option>
            {vulnFilter && !vulnTypes.includes(vulnFilter) ? <option value={vulnFilter}>{vulnFilter}</option> : null}
            {vulnTypes.map((vt) => <option key={vt} value={vt}>{vt}</option>)}
          </Select>
          <Select aria-label="Findings sort order" className="min-w-0 text-[13px]" value={sortBy} onChange={(e) => setSortBy(e.target.value)}>
            <option value="severity">By severity</option>
            <option value="newest">Newest</option>
            <option value="oldest">Oldest</option>
            <option value="retested">Recently retested</option>
          </Select>
        </div>
        <div className="flex flex-wrap items-center gap-2" role="group" aria-label="Filter by severity">
          <span className="mr-1 text-xs text-muted-foreground">Severity</span>
          {['critical', 'high', 'medium', 'low'].map((s) => (
            <button
              key={s}
              type="button"
              aria-pressed={severityFilter.includes(s)}
              onClick={() => setSeverityFilter(severityFilter.includes(s) ? severityFilter.filter((x) => x !== s) : [...severityFilter, s])}
              className={cn('flex items-center gap-1.5 rounded-md border px-2.5 py-1.5 text-xs capitalize transition-colors hover:bg-accent', severityFilter.includes(s) && 'border-primary/60 bg-primary/10')}
            >
              <span className={cn('h-1.5 w-1.5 rounded-full', markerStyles[s])} aria-hidden="true" />{s}
            </button>
          ))}
          {filtered ? <Button size="sm" variant="ghost" className="ml-auto h-8 gap-1.5 text-xs" onClick={clearFilters}><X className="h-3.5 w-3.5" aria-hidden="true" />Clear filters</Button> : null}
        </div>
      </div>

      {selectedIds.length > 0 ? (
        <div className="flex flex-wrap items-center gap-2 rounded-lg border border-primary/40 bg-primary/5 p-3 text-sm" data-testid="bulk-actions-bar">
          <span>{selectedIds.length} selected</span>
          {!fixedTaskId ? (
            <>
              <label htmlFor="bulk-task" className="sr-only">Assign selected to task</label>
              <Select id="bulk-task" className="h-9 w-44 text-xs" value={assignTaskId} onChange={(e) => setAssignTaskId(e.target.value)}>
                <option value="">Choose target task...</option>
                {(tasksQ.data?.items || []).map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}
              </Select>
              <Button
                size="sm"
                disabled={!assignTaskId}
                onClick={async () => {
                  try {
                    for (const id of selectedIds) {
                      await apiSend('PATCH', `/api/findings/${id}`, { engagement_id: assignTaskId, confirm_scope: true })
                    }
                    setSelectedIds([])
                    void qc.invalidateQueries({ queryKey: ['findings'] })
                    pushToast({ title: 'Findings assigned to task', tone: 'success' })
                  } catch (err) { pushToast({ title: 'Bulk assign failed', description: String(err), tone: 'error' }) }
                }}
              >
                Assign to task
              </Button>
            </>
          ) : null}
          <Button
            size="sm"
            variant="outline"
            onClick={async () => {
              try {
                const res = await apiSend<{ download_url: string }>('POST', '/api/reports/generate', { scope: { type: 'selected', finding_ids: selectedIds }, format: 'zip' })
                triggerDownload(res.download_url)
              } catch (err) { pushToast({ title: 'Bulk export failed', description: String(err), tone: 'error' }) }
            }}
          >
            Export selected ZIP
          </Button>
          <Button size="sm" variant="destructive" onClick={() => { setRetractIds(selectedIds); setReasRetractReason('') }}>Retract</Button>
        </div>
      ) : null}

      {findingsQ.isLoading ? <LoadingBlock /> : null}
      {findingsQ.error ? <ErrorBanner error={findingsQ.error} onRetry={() => void findingsQ.refetch()} /> : null}

      {findingsQ.data && rows.length === 0 ? (
        filtered ? (
          <EmptyState title="No matching findings" description="Try a broader search or clear the filters." actionLabel="Clear filters" onAction={clearFilters} />
        ) : (
          <EmptyState title="No findings yet" description="You’ll see findings here when evidence is ready to review." />
        )
      ) : null}

      {rows.length > 0 && groupBy !== 'none' && findingsQ.data?.groups ? (
        <div className="space-y-4">
          {findingsQ.data.groups.map((g) => (
            <details key={g.key} open className="overflow-hidden rounded-lg border border-border bg-card">
              <summary className="cursor-pointer border-b border-border p-3 font-semibold">{g.label} <Badge variant="secondary">{g.count}</Badge></summary>
              <div className="overflow-x-auto"><table className="block w-full text-left text-sm xl:table">{tableHead}{g.items.map(renderRow)}</table></div>
            </details>
          ))}
        </div>
      ) : rows.length > 0 ? (
        <div className="overflow-x-auto rounded-lg border border-border bg-card">
          <table className="block w-full text-left text-sm xl:table">{tableHead}{rows.map(renderRow)}</table>
        </div>
      ) : null}

      <RetestModal finding={retestFinding} open={Boolean(retestFinding)} onClose={() => setRetestFinding(null)} />

      <Modal open={Boolean(verifyFinding)} onClose={() => setVerifyFinding(null)} title="Verify finding with linked evidence">
        <div className="space-y-3 text-sm">
          <p className="font-medium">{verifyFinding?.title}</p>
          <Field label="Evidence IDs (comma separated)" htmlFor="verify-evidence-ids" required hint="Finding must link valid evidence records in the same task before verification.">
            <Input id="verify-evidence-ids" value={verifyEvIds} onChange={(e) => setVerifyEvIds(e.target.value)} />
          </Field>
          <Field label="Reviewer note" htmlFor="verify-note">
            <Textarea id="verify-note" rows={2} value={verifyNote} onChange={(e) => setVerifyNote(e.target.value)} />
          </Field>
          <div className="flex justify-end gap-2">
            <Button variant="outline" onClick={() => setVerifyFinding(null)}>Cancel</Button>
            <Button
              onClick={async () => {
                if (!verifyFinding) return
                try {
                  await apiSend('POST', `/api/findings/${verifyFinding.id}/verify`, {
                    evidence_ids: verifyEvIds.split(/[\s,]+/).filter(Boolean),
                    method: 'human',
                    reviewer_note: verifyNote || undefined,
                  })
                  setVerifyFinding(null)
                  void qc.invalidateQueries({ queryKey: ['findings'] })
                  void qc.invalidateQueries({ queryKey: ['finding', verifyFinding.id] })
                  pushToast({ title: 'Finding verified', tone: 'success' })
                } catch (err) { pushToast({ title: 'Verification failed', description: err instanceof Error ? err.message : String(err), tone: 'error' }) }
              }}
              disabled={!verifyEvIds.trim()}
            >
              Verify finding
            </Button>
          </div>
        </div>
      </Modal>

      <Modal open={retractIds.length > 0} onClose={() => setRetractIds([])} title="Retract finding">
        <div className="space-y-3 text-sm">
          <Field label="Retraction reason" htmlFor="retract-reason" required>
            <Textarea id="retract-reason" value={retractReason} onChange={(e) => setReasRetractReason(e.target.value)} />
          </Field>
          <div className="flex justify-end gap-2">
            <Button variant="outline" onClick={() => setRetractIds([])}>Cancel</Button>
            <Button
              variant="destructive"
              disabled={!retractReason.trim()}
              onClick={async () => {
                try {
                  for (const id of retractIds) await apiSend('POST', `/api/findings/${id}/retract`, { reason: retractReason })
                  setRetractIds([])
                  setSelectedIds([])
                  void qc.invalidateQueries({ queryKey: ['findings'] })
                  pushToast({ title: 'Finding retracted', tone: 'success' })
                } catch (err) { pushToast({ title: 'Retraction failed', description: String(err), tone: 'error' }) }
              }}
            >
              Retract
            </Button>
          </div>
        </div>
      </Modal>

      <Modal open={exportModalOpen} onClose={() => setExportModalOpen(false)} title="Export full ZIP report">
        <div className="space-y-3 text-sm">
          <p>ZIP report includes Markdown, HTML, PDF, JSON, CSV, retest history, evidence files and SHA-256 manifests. Secret redaction is on by default.</p>
          <div className="flex justify-end gap-2">
            <Button
              onClick={async () => {
                try {
                  const res = await apiSend<{ download_url: string }>('POST', '/api/reports/generate', {
                    scope: taskFilter && taskFilter !== 'standalone' ? { type: 'task', task_id: taskFilter } : { type: 'all' },
                    format: 'zip',
                    redact_secrets: true,
                  })
                  triggerDownload(res.download_url)
                  setExportModalOpen(false)
                } catch (err) { pushToast({ title: 'Export failed', description: String(err), tone: 'error' }) }
              }}
            >
              Generate redacted ZIP
            </Button>
          </div>
        </div>
      </Modal>

      <Modal open={reportModalOpen} onClose={() => setReportModalOpen(false)} title="Report builder" wide>
        <ReportBuilder defaultTaskId={fixedTaskId || (taskFilter !== 'standalone' ? taskFilter : undefined)} />
      </Modal>
    </div>
  )
}

export function FindingsPage() {
  const { selection, mode, contextKey } = useAssessment()
  const scopeId = mode === 'all' ? undefined : selection
  return (
    <div className="space-y-4" data-testid="findings-page">
      <PageHeader
        title="Findings"
        subtitle={mode === 'all' ? 'Review assessment findings and standalone records.' : mode === 'standalone' ? 'Review findings without an assigned assessment.' : 'Review findings for the selected assessment.'}
      />
      <FindingsPanel key={contextKey} fixedTaskId={scopeId} />
    </div>
  )
}
