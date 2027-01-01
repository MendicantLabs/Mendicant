import { useEffect, useMemo, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { apiGet } from '@/api/client'
import type { ActivityItem, DashboardSummary, LlmProfile } from '@/api/types'
import { fmtCost, fmtNum } from '@/lib/format'
import { useMendicantEvents } from '@/hooks/useMendicantEvents'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { useAssessment } from '@/components/AssessmentContext'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Select } from '@/components/ui/controls'
import { ErrorBanner, LoadingBlock, PageHeader, SeverityBadge, StatusPill } from '@/components/ui/common'
import { OversightWorkspace } from '@/components/oversight/OversightWorkspace'

const FEED_FILTERS = [
  { key: 'all', label: 'All', match: () => true },
  { key: 'tool_use', label: 'tool_use', match: (k: string) => k.startsWith('tool.') || k === 'tool_use' },
  { key: 'tool_result', label: 'tool_result', match: (k: string) => k.includes('finished') || k === 'tool_result' },
  { key: 'finding', label: 'finding', match: (k: string) => k.startsWith('finding.') || k.startsWith('retest.') },
  { key: 'approval', label: 'approval', match: (k: string) => k.startsWith('approval.') },
  { key: 'planner', label: 'planner', match: (k: string) => k.includes('planner') || k.startsWith('intent.') || k.startsWith('task.') },
]

function fmtElapsed(seconds?: number | null): string {
  const s = Math.max(0, Math.floor(Number(seconds || 0)))
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m}m ${s % 60}s`
  const h = Math.floor(m / 60)
  return `${h}h ${m % 60}m`
}

function TokenChart({ series }: { series: DashboardSummary['token_series'] }) {
  if (!series || series.length === 0) {
    return <p className="text-sm text-muted-foreground">Token usage series appears once LLM calls complete.</p>
  }
  const maxVal = Math.max(1, ...series.map((s) => (s.input_tokens || 0) + (s.output_tokens || 0)))
  return (
    <div className="overflow-x-auto">
      <svg viewBox={`0 0 ${Math.max(480, series.length * 42)} 200`} className="h-48 w-full min-w-[320px]" role="img" aria-label="Stacked daily token usage bar chart">
        <title>Stacked daily token usage: blue input tokens, purple output tokens</title>
        {series.map((s, i) => {
          const inH = Math.round(((s.input_tokens || 0) / maxVal) * 140)
          const outH = Math.round(((s.output_tokens || 0) / maxVal) * 140)
          const x = i * 42 + 8
          return (
            <g key={`${s.date}-${i}`}>
              <rect x={x} y={165 - inH} width={26} height={inH} fill="#2563eb" />
              <rect x={x} y={165 - inH - outH} width={26} height={outH} fill="#9333ea" />
              <text x={x + 13} y={185} textAnchor="middle" fontSize="9" fill="currentColor">{s.date.slice(5)}</text>
            </g>
          )
        })}
      </svg>
      <div className="flex flex-wrap gap-4 text-xs text-muted-foreground">
        <span className="inline-flex items-center gap-1"><span className="h-2.5 w-2.5 rounded-sm bg-blue-600" aria-hidden="true" /> Input tokens</span>
        <span className="inline-flex items-center gap-1"><span className="h-2.5 w-2.5 rounded-sm bg-purple-600" aria-hidden="true" /> Output tokens</span>
      </div>
    </div>
  )
}

export function DashboardPage() {
  const navigate = useNavigate()
  const events = useMendicantEvents()
  const { selection, mode, contextKey } = useAssessment()
  const [range, setRange] = useState('7d')
  const [profileFilter, setProfileFilter] = useState('')
  const [refreshMode, setRefreshMode] = useState<'live' | '30s'>('live')
  const [feedFilter, setFeedFilter] = useState('all')
  const [liveFeed, setLiveFeed] = useState<ActivityItem[]>([])

  const summaryQ = useQuery({
    queryKey: ['dashboard', range, profileFilter, refreshMode, contextKey],
    queryFn: () =>
      apiGet<DashboardSummary>(
        `/api/dashboard/summary?range=${encodeURIComponent(range)}${profileFilter ? `&profile_id=${encodeURIComponent(profileFilter)}` : ''}${mode !== 'all' ? `&task_id=${encodeURIComponent(selection)}` : ''}`,
      ),
    refetchInterval: refreshMode === '30s' ? 30000 : false,
  })
  const profilesQ = useQuery({
    queryKey: ['llm-profiles', 'dashboard'],
    queryFn: () => apiGet<{ items: LlmProfile[] }>('/api/llm-profiles'),
  })

  useEffect(() => {
    setLiveFeed([])
  }, [contextKey])

  useEffect(() => {
    return events.subscribe((ev) => {
      setLiveFeed((prev) => {
        if (mode === 'assessment' && ev.engagement_id && ev.engagement_id !== selection) return prev
        if (mode === 'standalone' && ev.engagement_id) return prev
        return [ev, ...prev.filter((x) => x.id !== ev.id)].slice(0, 80)
      })
    })
  }, [events, mode, selection])

  const feedItems = useMemo(() => {
    const base = liveFeed.length > 0 ? liveFeed : (summaryQ.data?.recent_activity || [])
    const matcher = (FEED_FILTERS.find((f) => f.key === feedFilter) || FEED_FILTERS[0]).match
    return base.filter((item) => matcher(item.kind || '')).slice(0, 40)
  }, [liveFeed, summaryQ.data, feedFilter])

  if (summaryQ.isLoading) return <LoadingBlock rows={4} />
  if (summaryQ.error) return <ErrorBanner error={summaryQ.error} onRetry={() => void summaryQ.refetch()} />
  const d = summaryQ.data!
  const workspaceTaskId = mode === 'assessment'
    ? selection
    : d.active_assessment?.id || d.selected_assessment?.id || ''
  const workspaceTaskName = mode === 'assessment'
    ? d.selected_assessment?.name
    : d.active_assessment?.name || d.selected_assessment?.name

  return (
    <div className="space-y-5" data-testid="dashboard-page">
      <PageHeader
        title="Overview"
        subtitle={mode === 'all'
          ? 'Aggregate statistics across all assessments and standalone data (live from SQLite)'
          : mode === 'standalone'
            ? 'Statistics scoped to explicit Standalone (unassigned) data'
            : `Statistics scoped to selected assessment: ${d.selected_assessment?.name || 'Saved assessment'}`}
        actions={
          <label className="flex items-center gap-2 text-sm">
            <span className="text-xs text-muted-foreground">Refresh</span>
            <Select aria-label="Refresh interval" className="h-9 w-32" value={refreshMode} onChange={(e) => setRefreshMode(e.target.value as 'live' | '30s')}>
              <option value="live">Live SSE</option>
              <option value="30s">30s</option>
            </Select>
          </label>
        }
      />

      {workspaceTaskId ? (
        <OversightWorkspace taskId={workspaceTaskId} taskName={workspaceTaskName} />
      ) : null}

      <Card data-testid="active-assessment-panel">
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle>Active assessment</CardTitle>
              <CardDescription>Single-active execution slot and actual live worker allocation</CardDescription>
            </div>
            {d.active_assessment ? <StatusPill status={d.active_assessment.status} /> : <Badge variant="outline">None running</Badge>}
          </div>
        </CardHeader>
        <CardContent>
          {d.active_assessment ? (
            <div className="space-y-3 text-sm">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <Link to={`/tasks/${encodeURIComponent(d.active_assessment.id)}`} className="text-base font-semibold underline">{d.active_assessment.name}</Link>
                <span className="text-xs text-muted-foreground">Elapsed execution: {fmtElapsed(d.active_assessment.elapsed_s)}</span>
              </div>
              <div className="grid grid-cols-2 gap-3 text-xs sm:grid-cols-5">
                <div className="rounded-md border border-border p-2.5"><p className="text-muted-foreground">Configured workers</p><p className="mt-1 text-xl font-bold">{d.active_assessment.configured_workers}</p></div>
                <div className="rounded-md border border-border p-2.5"><p className="text-muted-foreground">Allocated workers</p><p className="mt-1 text-xl font-bold">{d.active_assessment.allocated_workers}</p></div>
                <div className="rounded-md border border-border p-2.5"><p className="text-muted-foreground">Actively executing</p><p className="mt-1 text-xl font-bold">{d.active_assessment.executing_workers}</p></div>
                <div className="rounded-md border border-border p-2.5"><p className="text-muted-foreground">Available slots</p><p className="mt-1 text-xl font-bold">{d.active_assessment.available_worker_slots}</p></div>
                <div className="rounded-md border border-border p-2.5"><p className="text-muted-foreground">Progress</p><p className="mt-1 text-xl font-bold">{Math.round(d.active_assessment.progress_pct || 0)}%</p></div>
              </div>
              <p className="text-xs text-muted-foreground">
                {d.active_assessment.progress?.tested ?? 0}/{d.active_assessment.progress?.total ?? 0} in-scope targets tested · Tokens {fmtNum(d.active_assessment.tokens_used)} · {fmtCost(d.active_assessment.cost_usd)}
              </p>
            </div>
          ) : (
            <div className="rounded-md border border-dashed border-border p-4 text-sm">
              <p className="font-medium">No assessment is currently running</p>
              <p className="mt-1 text-xs text-muted-foreground">You can create a new assessment or open a saved assessment below and start it explicitly. Navigating or switching assessments never starts execution.</p>
              <div className="mt-3 flex flex-wrap gap-2">
                <Button size="sm" onClick={() => navigate('/tasks')}>Browse saved assessments</Button>
                <Button size="sm" variant="outline" onClick={() => navigate('/tasks/new')}>New assessment</Button>
              </div>
            </div>
          )}
        </CardContent>
      </Card>

      {d.selected_assessment ? (
        <Card data-testid="selected-assessment-strip">
          <CardContent className="flex flex-wrap items-center justify-between gap-3 py-3 text-xs">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-semibold">Selected assessment context:</span>
              <Link to={`/tasks/${encodeURIComponent(d.selected_assessment.id)}`} className="font-medium underline">{d.selected_assessment.name}</Link>
              <StatusPill status={d.selected_assessment.status} />
            </div>
            <div className="flex flex-wrap items-center gap-3 text-muted-foreground">
              <span>Configured workers: {d.selected_assessment.configured_workers}</span>
              <span>{d.selected_assessment.status === 'draft' ? 'Not started (0s elapsed)' : `Elapsed ${fmtElapsed(d.selected_assessment.elapsed_s)}`}</span>
              <span>Progress {Math.round(d.selected_assessment.progress_pct || 0)}%</span>
            </div>
          </CardContent>
        </Card>
      ) : null}

      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <Card>
          <CardHeader className="pb-2"><CardDescription>Confirmed findings</CardDescription><CardTitle className="text-3xl">{d.confirmed_findings.total}</CardTitle></CardHeader>
          <CardContent className="flex flex-wrap gap-1 text-xs">
            <Badge variant="critical">Critical {d.confirmed_findings.critical}</Badge>
            <Badge variant="high">High {d.confirmed_findings.high}</Badge>
            <Badge variant="medium">Medium {d.confirmed_findings.medium}</Badge>
            <Badge variant="low">Low {d.confirmed_findings.low}</Badge>
          </CardContent>
        </Card>
        <Card>
          <CardHeader className="pb-2"><CardDescription>Asset nodes</CardDescription><CardTitle className="text-3xl">{d.asset_nodes.total}</CardTitle></CardHeader>
          <CardContent className="text-xs text-muted-foreground">{mode === 'all' ? `Shared asset graph (${d.asset_nodes.in_scope} in scope)` : mode === 'standalone' ? `Unassigned assets (${d.asset_nodes.in_scope} in scope)` : `Assessment membership assets (${d.asset_nodes.in_scope} in scope)`}</CardContent>
        </Card>
        <Card>
          <CardHeader className="pb-2"><CardDescription>Tool executions (24h)</CardDescription><CardTitle className="text-3xl">{d.tool_executions.last_24h}</CardTitle></CardHeader>
          <CardContent className="text-xs text-muted-foreground">
            {d.tool_executions.total} total recorded
            {(d.tool_executions.blocked_by_scope || 0) > 0 ? <span className="ml-2 font-semibold text-red-700 dark:text-red-300">{d.tool_executions.blocked_by_scope} scope-blocked</span> : null}
          </CardContent>
        </Card>
        <Card>
          <CardHeader className="pb-2"><CardDescription>Token usage</CardDescription><CardTitle className="text-3xl">{fmtNum(d.token_usage.input_tokens + d.token_usage.output_tokens)}</CardTitle></CardHeader>
          <CardContent className="text-xs text-muted-foreground">
            In {fmtNum(d.token_usage.input_tokens)} / Out {fmtNum(d.token_usage.output_tokens)} · {fmtCost(d.token_usage.cost_usd)}
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div><CardTitle>Token usage</CardTitle><CardDescription>Daily input and output token breakdown</CardDescription></div>
            <div className="flex flex-wrap items-center gap-2">
              <div className="flex gap-1" role="group" aria-label="Token chart range">
                {['7d', '30d', '90d'].map((r) => (
                  <button key={r} type="button" aria-pressed={range === r} onClick={() => setRange(r)} className={`rounded-md border px-2.5 py-1 text-xs ${range === r ? 'border-primary bg-primary text-primary-foreground' : 'border-border bg-card'}`}>
                    {r === '90d' ? '3 months' : r}
                  </button>
                ))}
              </div>
              <label htmlFor="dash-profile-filter" className="sr-only">Filter token usage by profile</label>
              <Select id="dash-profile-filter" className="h-9 w-48 text-xs" value={profileFilter} onChange={(e) => setProfileFilter(e.target.value)}>
                <option value="">All LLM profiles</option>
                {(profilesQ.data?.items || []).map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
              </Select>
            </div>
          </div>
        </CardHeader>
        <CardContent className="space-y-4">
          <TokenChart series={d.token_series || []} />
          <div className="flex flex-wrap gap-2">
            {(profilesQ.data?.items || []).map((p) => (
              <span key={p.id} className="inline-flex items-center gap-1.5 rounded-full border border-border px-2.5 py-1 text-xs">
                <span className={`h-2 w-2 rounded-full ${p.health && p.health !== 'healthy' ? 'bg-amber-500' : 'bg-emerald-500'}`} aria-hidden="true" />
                {p.name}: {p.health || 'Healthy'} · max {p.max_concurrent || 1} concurrent
              </span>
            ))}
          </div>
        </CardContent>
      </Card>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Activity feed</CardTitle>
            <div className="flex flex-wrap gap-1.5 pt-2" role="group" aria-label="Activity kind filters">
              {FEED_FILTERS.map((f) => (
                <button
                  key={f.key}
                  type="button"
                  aria-pressed={feedFilter === f.key}
                  onClick={() => setFeedFilter(f.key)}
                  className={`rounded-full border px-2.5 py-1 text-xs ${feedFilter === f.key ? 'border-primary bg-primary text-primary-foreground' : 'border-border bg-card'}`}
                >
                  {f.label}
                </button>
              ))}
            </div>
          </CardHeader>
          <CardContent>
            <ul className="space-y-2" data-testid="activity-feed" aria-live="polite">
              {feedItems.length === 0 ? <li className="text-sm text-muted-foreground">No activity events match this filter yet. Events stream in live via SSE.</li> : null}
              {feedItems.map((ev, idx) => {
                const p = ev.payload || {}
                const summary = String(p.summary || p.title || p.name || p.reason || p.conclusion || p.tool_name || p.text_delta || '').slice(0, 180)
                return (
                  <li key={`${ev.id}-${idx}`} data-event-kind={ev.kind} className="rounded-md border border-border p-2.5 text-xs">
                    <div className="flex items-center justify-between gap-2">
                      <code className="font-semibold">{ev.kind}</code>
                      <span className="font-mono text-muted-foreground">{ev.payload?.task_id ? String(ev.payload.task_id) : ev.actor || 'system'}</span>
                    </div>
                    {summary ? <p className="mt-1 break-words text-muted-foreground">{summary}</p> : null}
                  </li>
                )
              })}
            </ul>
          </CardContent>
        </Card>

        <Card>
          <CardHeader><CardTitle>Top findings</CardTitle><CardDescription>Verified findings needing attention</CardDescription></CardHeader>
          <CardContent className="space-y-2">
            {(d.top_findings || []).length === 0 ? (
              <div className="space-y-3">
                <p className="text-sm text-muted-foreground">No verified findings in this context yet. Findings appear once verified evidence is recorded.</p>
                <Link to="/tasks" className="inline-block text-sm font-medium underline">Browse saved assessments</Link>
              </div>
            ) : (
              d.top_findings.slice(0, 8).map((f, i) => (
                <button key={String(f.id || i)} type="button" onClick={() => navigate(`/findings?expand=${String(f.id || '')}`)} className="flex w-full items-center justify-between gap-2 rounded-md border border-border p-2.5 text-left text-sm hover:bg-accent">
                  <span className="truncate">{String(f.title || 'Finding')}</span>
                  <SeverityBadge severity={String(f.severity || 'low')} />
                </button>
              ))
            )}
          </CardContent>
        </Card>
      </div>
    </div>
  )
}
