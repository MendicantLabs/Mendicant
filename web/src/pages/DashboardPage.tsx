import { useEffect, useMemo, useState, type ReactNode } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { ArrowRight, ChevronDown, Plus, Radio, RefreshCw } from 'lucide-react'
import { apiGet } from '@/api/client'
import type { ActivityItem, DashboardSummary, LlmProfile } from '@/api/types'
import { fmtCost, fmtNum } from '@/lib/format'
import { cn } from '@/lib/utils'
import { useMendicantEvents } from '@/hooks/useMendicantEvents'
import { Button } from '@/components/ui/button'
import { useAssessment } from '@/components/AssessmentContext'
import { Card } from '@/components/ui/card'
import { Select } from '@/components/ui/controls'
import { ErrorBanner, LoadingBlock, StatusPill } from '@/components/ui/common'
import { OversightWorkspace } from '@/components/oversight/OversightWorkspace'
import { Terrain } from '@/components/Terrain'
import { MetricArt, type Illustration } from '@/components/dashboard/MetricArt'
import { SeverityChart, TokenChart } from '@/components/dashboard/Charts'
import { ActivityFeed, RecentAssessments, TopFindings } from '@/components/dashboard/Records'

type Brief = NonNullable<DashboardSummary['active_assessment']>

function AssessmentStatus({ task, selected }: { task: Brief; selected?: boolean }) {
  const seconds = Math.floor(task.elapsed_s || 0)
  const elapsed = seconds >= 3600 ? Math.floor(seconds / 3600) + 'h ' + Math.floor(seconds / 60 % 60) + 'm'
    : seconds >= 60 ? Math.floor(seconds / 60) + 'm ' + seconds % 60 + 's' : seconds + 's'
  return (
    <Card className="space-y-3 px-5 py-4" data-testid={selected ? 'selected-assessment-strip' : 'active-assessment-panel'}>
      <div className="flex flex-wrap items-center gap-3">
        <span className="eyebrow">{selected ? 'Selected assessment' : 'Active assessment'}</span>
        <Link to={'/tasks/' + encodeURIComponent(task.id)} className="break-all font-semibold hover:text-primary">{task.name}</Link>
        <StatusPill status={task.status} />
        <span className="ml-auto text-sm tabular-nums">{task.status === 'draft' ? 'Not started' : elapsed + ' elapsed'}</span>
      </div>
      <div className="flex flex-wrap gap-x-5 gap-y-2 text-xs text-muted-foreground">
        <span>{task.configured_workers} workers configured</span>
        {!selected && <>
          <span>{task.allocated_workers} allocated</span>
          <span>{task.executing_workers} executing</span>
          <span>{task.available_worker_slots} slots available</span>
          <span>{fmtNum(task.tokens_used)} tokens · {fmtCost(task.cost_usd)}</span>
        </>}
        <span className="ml-auto">{task.progress?.tested ?? 0}/{task.progress?.total ?? 0} targets tested · {Math.round(task.progress_pct || 0)}%</span>
      </div>
      <div className="h-1 overflow-hidden rounded bg-muted">
        <div className="h-full bg-primary" style={{ width: Math.min(100, task.progress_pct || 0) + '%' }} />
      </div>
    </Card>
  )
}

function Metric({ label, value, to, art, color, children }: {
  label: string; value: number; to: string; art: Illustration; color: string; children: ReactNode
}) {
  return (
    <Link to={to} className="group relative isolate overflow-hidden rounded-lg border bg-card p-3.5 transition-colors hover:border-muted-foreground/60 sm:p-5">
      <span className={cn('absolute inset-0 -z-10 max-sm:-right-2 max-sm:opacity-80', color)}><MetricArt type={art} /></span>
      <p className="text-[12px] font-medium text-foreground/75 sm:text-[13px]">{label}</p>
      <p className="my-2 text-[29px] font-semibold leading-tight tracking-[-0.045em] sm:text-[34px]" title={value.toLocaleString()}>
        {value >= 100000 ? fmtNum(value) : value.toLocaleString()}
      </p>
      <div className="text-[11px] text-muted-foreground sm:text-xs">{children}</div>
    </Link>
  )
}

function KeyMetrics({ data }: { data: DashboardSummary }) {
  const { active_tasks: tasks, confirmed_findings: findings, asset_nodes: assets, tool_executions: tools } = data
  return (
    <div className="grid grid-cols-2 gap-3 sm:gap-4 min-[1110px]:grid-cols-4">
      <Metric label="Assessments" value={tasks.total_non_archived ?? tasks.running + tasks.paused} to="/tasks" art="layers" color="text-primary">
        {tasks.running} running <span className="mx-1">·</span> {tasks.paused} paused
      </Metric>
      <Metric label="Verified findings" value={findings.total} to="/findings" art="shield" color="text-critical">
        <span className="text-critical">{findings.critical} critical</span> <span className="mx-1">·</span> {findings.high} high
      </Metric>
      <Metric label="Assets" value={assets.total} to="/assets" art="cubes" color="text-low">
        {assets.in_scope.toLocaleString()} in scope
      </Metric>
      <Metric label="Tool executions" value={tools.last_24h} to="/tool-executions" art="terminal" color="text-violet">
        <span title={tools.total.toLocaleString() + ' total recorded'}>Last 24 hours</span>
        {!!tools.blocked_by_scope && <span className="text-critical"> · {tools.blocked_by_scope} blocked</span>}
      </Metric>
    </div>
  )
}

export function DashboardPage() {
  const navigate = useNavigate()
  const events = useMendicantEvents()
  const { selection, mode, contextKey } = useAssessment()
  const [range, setRange] = useState('30d')
  const [profileFilter, setProfileFilter] = useState('')
  const [refreshMode, setRefreshMode] = useState('live')
  const [liveFeed, setLiveFeed] = useState<ActivityItem[]>([])

  const summaryQ = useQuery({
    queryKey: ['dashboard', contextKey, range, profileFilter],
    queryFn: () => apiGet<DashboardSummary>(
      `/api/dashboard/summary?range=${range}${profileFilter ? '&profile_id=' + encodeURIComponent(profileFilter) : ''}${mode !== 'all' ? '&task_id=' + encodeURIComponent(selection) : ''}`,
    ),
    refetchInterval: refreshMode === '30s' ? 30000 : false,
    placeholderData: (old, query) => query?.queryKey[1] === contextKey ? old : undefined,
  })
  const profilesQ = useQuery({
    queryKey: ['llm-profiles', 'dashboard'],
    queryFn: () => apiGet<{ items: LlmProfile[] }>('/api/llm-profiles'),
  })

  useEffect(() => {
    setLiveFeed([])
    return events.subscribe((ev) => {
      if (mode === 'assessment' && ev.engagement_id !== selection) return
      if (mode === 'standalone' && ev.engagement_id) return
      setLiveFeed((prev) => [ev, ...prev.filter((x) => x.id !== ev.id)].slice(0, 80))
    })
  }, [events.subscribe, mode, selection])

  const feedItems = useMemo(() => {
    const recent = summaryQ.data?.recent_activity || []
    return [...new Map([...recent, ...liveFeed].map((ev) => [ev.id, ev])).values()].sort((a, b) => b.id - a.id)
  }, [liveFeed, summaryQ.data])

  if (summaryQ.isLoading) return <LoadingBlock rows={4} />
  if (summaryQ.error || !summaryQ.data) return <ErrorBanner error={summaryQ.error} onRetry={() => void summaryQ.refetch()} />
  const d = summaryQ.data
  const current = mode === 'assessment' ? d.selected_assessment : d.active_assessment
  const usage = d.token_usage
  const profiles = profilesQ.data?.items || []
  const all = mode === 'all'
  const firstRun = all && d.active_tasks.total_non_archived === 0 && !d.active_assessment
  return (
    <div className="space-y-4" data-testid="dashboard-page">
      <div className="flex flex-wrap items-center justify-between gap-3 pb-1.5">
        <h1 className="text-[26px] font-semibold leading-tight tracking-[-0.04em] sm:text-[30px]">Dashboard</h1>
        <div className="flex items-center gap-2.5">
          <label className="relative flex h-[38px] items-center gap-2 rounded-md border border-input bg-card px-2.5 text-[13px] font-medium hover:bg-accent focus-within:ring-2 focus-within:ring-ring sm:px-3">
            {refreshMode === 'live' ? <Radio size={16} className={events.connected ? 'text-primary' : 'text-medium'} /> : <RefreshCw size={15} />}
            <span className="hidden sm:inline">{refreshMode === 'live' ? 'Live updates' : 'Every 30s'}</span>
            <ChevronDown className="hidden text-muted-foreground sm:block" size={14} />
            <select aria-label="Refresh interval" className="absolute inset-0 w-full opacity-0" value={refreshMode} onChange={(e) => setRefreshMode(e.target.value)}>
              <option value="live">Live updates</option>
              <option value="30s">Every 30s</option>
            </select>
          </label>
          <Button className="h-[38px] gap-1.5 px-2.5 sm:px-3.5" onClick={() => navigate('/tasks/new')}>
            <Plus size={17} /> New assessment
          </Button>
        </div>
      </div>
      {d.active_assessment && <AssessmentStatus task={d.active_assessment} />}
      {d.selected_assessment && d.selected_assessment.id !== d.active_assessment?.id && <AssessmentStatus task={d.selected_assessment} selected />}
      {firstRun && (
        <Card className="relative isolate overflow-hidden p-6" data-testid="active-assessment-panel">
          <Terrain className="absolute inset-y-0 right-0 -z-10 hidden h-full w-[60%] brightness-50 [mask-image:linear-gradient(to_right,transparent,black_40%)] md:block dark:brightness-100" />
          <h2 className="text-xl font-semibold tracking-tight">Set up your first assessment</h2>
          <p className="my-2 max-w-sm text-sm text-muted-foreground">Save a draft to define what’s in scope. You decide when to start it.</p>
          <Link className="mt-2 inline-flex items-center gap-2 text-sm font-medium text-primary" to="/tasks/new">Create draft <ArrowRight size={15} /></Link>
        </Card>
      )}
      <KeyMetrics data={d} />
      {current && <OversightWorkspace taskId={current.id} taskName={current.name} />}
      <div className="grid gap-4 min-[1110px]:grid-cols-[minmax(0,1.55fr)_minmax(340px,1fr)]">
        <Card className="flex flex-col p-5 sm:p-[22px]">
          <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
            <h2 className="panel-title">Token usage</h2>
            <div className="flex flex-wrap items-center gap-2">
              <Select id="dash-profile-filter" aria-label="Filter token usage by profile" className="h-8 w-[116px] border-border pl-2.5 text-xs"
                value={profileFilter} onChange={(e) => setProfileFilter(e.target.value)}>
                <option value="">All profiles</option>
                {profiles.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
              </Select>
              <div className="flex rounded-md bg-muted p-[3px]" role="group" aria-label="Token chart range">
                {['7d', '30d', '90d'].map((r) => (
                  <button key={r} type="button" aria-pressed={range === r} onClick={() => setRange(r)}
                    className={cn('rounded-[5px] px-2.5 py-[5px] text-xs font-medium transition-colors',
                      range === r ? 'bg-card text-foreground shadow-sm dark:bg-input' : 'text-muted-foreground hover:text-foreground')}>{r}</button>
                ))}
              </div>
            </div>
          </div>
          <div aria-busy={summaryQ.isPlaceholderData} className={cn('flex-1', summaryQ.isPlaceholderData && 'opacity-40')}>
            <TokenChart key={range + profileFilter} series={d.token_series || []} />
          </div>
          <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t pt-4 text-[13px] text-muted-foreground">
            <p title={usage.input_tokens.toLocaleString() + ' input / ' + usage.output_tokens.toLocaleString() + ' output'}>
              All-time tokens <strong className="ml-1 font-semibold tabular-nums text-foreground">{fmtNum(usage.input_tokens + usage.output_tokens)}</strong>
            </p>
            <p title={fmtCost(usage.cost_usd)}>Total cost <strong className="ml-1 font-semibold tabular-nums text-foreground">{usage.cost_usd == null ? '—' : '$' + usage.cost_usd.toFixed(2)}</strong></p>
          </div>
        </Card>
        <SeverityChart counts={d.confirmed_findings} />
        {all && !firstRun ? <RecentAssessments /> : <TopFindings items={d.top_findings || []} />}
        <ActivityFeed items={feedItems} />
        {all && !firstRun && <TopFindings items={d.top_findings || []} />}
        {profiles.length > 0 && (
          <Card className="self-start p-5">
            <div className="mb-3 flex items-center justify-between">
              <h2 className="panel-title">Model profiles</h2>
              <Link className="panel-link" to="/settings/llm">Manage <ArrowRight size={15} /></Link>
            </div>
            {profiles.map((p) => (
              <div className="flex flex-wrap items-center gap-2 border-t py-3 text-[13px]" key={p.id}>
                <span className="min-w-0 flex-1 truncate font-medium">{p.name}</span>
                <span className="text-xs text-muted-foreground">Max {p.max_concurrent || 1} concurrent</span>
                <StatusPill status={p.health || 'unknown'} />
              </div>
            ))}
          </Card>
        )}
      </div>
    </div>
  )
}
