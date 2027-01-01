import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import {
  Activity, ArrowRight, Boxes, CircleCheckBig, FileText, Layers3, ListFilter,
  ShieldAlert, SquareTerminal, type LucideIcon,
} from 'lucide-react'
import type { ActivityItem, DashboardSummary, TaskItem } from '@/api/types'
import { apiGet, type Page } from '@/api/client'
import { fmtTime } from '@/lib/format'
import { cn } from '@/lib/utils'
import { Card } from '../ui/card'
import { ErrorBanner, LoadingBlock, SeverityBadge, StatusPill } from '../ui/common'

const filters = [
  { key: 'all', label: 'All events', match: (_kind: string) => true },
  { key: 'tool_use', label: 'Tool calls', match: (k: string) => k === 'tool_use' || (k.startsWith('tool.') && !k.includes('finished')) },
  { key: 'tool_result', label: 'Tool results', match: (k: string) => k.includes('finished') || k === 'tool_result' },
  { key: 'finding', label: 'Findings', match: (k: string) => k.startsWith('finding.') || k.startsWith('retest.') },
  { key: 'approval', label: 'Approvals', match: (k: string) => k.startsWith('approval.') },
  { key: 'planner', label: 'Planning', match: (k: string) => k.includes('planner') || k.startsWith('intent.') || k.startsWith('task.') },
]
const eventIcons: Record<string, [LucideIcon, string]> = {
  task: [Layers3, 'bg-primary/10 text-primary'],
  asset: [Boxes, 'bg-low/10 text-low'],
  finding: [ShieldAlert, 'bg-critical/10 text-critical'],
  approval: [CircleCheckBig, 'bg-medium/10 text-medium'],
  tool: [SquareTerminal, 'bg-violet/10 text-violet'],
  report: [FileText, 'bg-verified/10 text-verified'],
}

function ago(iso?: string | null) {
  if (!iso || isNaN(Date.parse(iso))) return '—'
  const minutes = Math.floor((Date.now() - Date.parse(iso)) / 60000)
  if (minutes < 1) return 'Just now'
  if (minutes < 60) return minutes + 'm ago'
  if (minutes < 1440) return Math.floor(minutes / 60) + 'h ago'
  return Math.floor(minutes / 1440) + 'd ago'
}

export function ActivityFeed({ items }: { items: ActivityItem[] }) {
  const [filter, setFilter] = useState('all')
  const selected = filters.find((f) => f.key === filter) || filters[0]
  const filtered = items.filter((ev) => selected.match(ev.kind || '')).slice(0, 40)
  return (
    <Card className="flex min-h-56 flex-col">
      <div className="flex items-center justify-between gap-2 px-5 pb-1 pt-4">
        <h2 className="panel-title">Recent activity</h2>
        <label className="relative inline-flex h-8 items-center gap-1.5 rounded-sm px-1.5 text-xs text-muted-foreground hover:bg-accent focus-within:ring-2 focus-within:ring-ring">
          {selected.label}<ListFilter size={15} />
          <select aria-label="Activity kind filters" className="absolute inset-0 w-full opacity-0" value={filter} onChange={(e) => setFilter(e.target.value)}>
            {filters.map((f) => <option key={f.key} value={f.key}>{f.label}</option>)}
          </select>
        </label>
      </div>
      <ul className="max-h-[332px] flex-1 divide-y divide-border/70 overflow-y-auto px-5" data-testid="activity-feed" aria-live="polite">
        {!filtered.length && <li className="py-14 text-center text-sm text-muted-foreground">{filter === 'all' ? 'No activity recorded yet' : 'No events match this filter'}</li>}
        {filtered.map((ev) => {
          const p = ev.payload || {}
          const summary = String(p.summary || p.title || p.name || p.reason || p.conclusion || p.tool_name || p.text_delta || '').slice(0, 180)
          const category = ev.kind?.split('.')[0]
          const [Icon, tone] = Object.hasOwn(eventIcons, category) ? eventIcons[category] : [Activity, 'bg-muted text-muted-foreground']
          return (
            <li key={ev.id} data-event-kind={ev.kind} className="flex items-start gap-3 py-3.5">
              <span className={cn('grid size-8 shrink-0 place-items-center rounded-full', tone)}><Icon size={16} /></span>
              <div className="min-w-0 flex-1 text-[13px]">
                <p className="break-words font-medium">{summary || ev.kind}</p>
                <p className="mt-0.5 truncate text-xs text-muted-foreground" title={ev.kind}>
                  {String(p.task_id || ev.actor || 'System')}{summary && ' · ' + ev.kind}
                </p>
              </div>
              <time className="shrink-0 pt-0.5 text-[11.5px] text-muted-foreground" title={fmtTime(ev.created_at)}>{ago(ev.created_at)}</time>
            </li>
          )
        })}
      </ul>
    </Card>
  )
}

export function RecentAssessments() {
  // Share the global selector's query and refresh cycle.
  const tasks = useQuery({
    queryKey: ['tasks', 'topbar'],
    queryFn: () => apiGet<Page<TaskItem>>('/api/tasks?limit=200'),
  })
  const latest = (tasks.data?.items || []).filter((t) => !t.archived)
    .sort((a, b) => (b.updated_at || '').localeCompare(a.updated_at || '')).slice(0, 5)
  return (
    <Card className="overflow-hidden">
      <div className="flex items-center justify-between gap-2 px-5 py-5">
        <h2 className="panel-title">Recent assessments</h2>
        <Link to="/tasks" className="panel-link">View all <ArrowRight size={15} /></Link>
      </div>
      {tasks.isLoading && <LoadingBlock />}
      {tasks.error && <ErrorBanner error={tasks.error} onRetry={() => void tasks.refetch()} />}
      {!tasks.isLoading && !tasks.error && !latest.length && (
        <p className="px-5 py-12 text-center text-sm text-muted-foreground">Saved assessments will appear here.</p>
      )}
      {latest.length > 0 && (
        <table className="w-full table-fixed text-left text-[13px]">
          <thead className="border-y bg-muted/50 text-xs text-muted-foreground">
            <tr className="[&>th]:py-2.5 [&>th]:font-medium">
              <th className="pl-5">Assessment</th>
              <th className="w-[118px]">Status</th>
              <th className="hidden w-[18%] sm:table-cell">Progress</th>
              <th className="hidden w-[19%] pr-5 text-right sm:table-cell">Updated</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-border/70">
            {latest.map((t) => {
              const pct = Math.min(100, Math.max(0, t.coverage?.pct || 0))
              return (
                <tr key={t.id} className="relative transition-colors hover:bg-accent/45 focus-within:bg-accent/45">
                  <td className="py-3 pl-5 pr-2">
                    <Link className="block truncate font-medium after:absolute after:inset-0 hover:text-primary" to={'/tasks/' + encodeURIComponent(t.id)}>{t.name}</Link>
                    {t.company && <p className="mt-0.5 truncate text-xs text-muted-foreground">{t.company}</p>}
                  </td>
                  <td><StatusPill status={t.status} /></td>
                  <td className="hidden sm:table-cell">
                    <div className="flex items-center gap-2.5 text-xs tabular-nums">
                      <div className="h-1 w-full max-w-16 rounded-full bg-accent">
                        <div className="h-full rounded-full bg-primary" style={{ width: pct + '%' }} />
                      </div>
                      {Math.round(pct)}%
                    </div>
                  </td>
                  <td className="hidden pr-5 text-right text-xs text-muted-foreground sm:table-cell" title={fmtTime(t.updated_at)}>{ago(t.updated_at)}</td>
                </tr>
              )
            })}
          </tbody>
        </table>
      )}
    </Card>
  )
}

export function TopFindings({ items }: { items: DashboardSummary['top_findings'] }) {
  return (
    <Card>
      <div className="flex items-center justify-between gap-3 px-5 py-5">
        <h2 className="panel-title">Top findings</h2>
        <Link to="/findings" className="panel-link">View all <ArrowRight size={15} /></Link>
      </div>
      {items.length === 0 && <p className="px-5 py-10 text-center text-sm text-muted-foreground">No verified findings in this view.</p>}
      {items.slice(0, 8).map((f) => (
        <Link key={String(f.id)} to={'/findings?expand=' + encodeURIComponent(String(f.id))} className="flex items-center gap-3 border-t px-5 py-3.5 text-[13px] hover:bg-accent/50">
          <ShieldAlert size={16} className="shrink-0 text-muted-foreground" />
          <span className="flex-1 truncate">{String(f.title || 'Finding')}</span>
          <SeverityBadge severity={String(f.severity || 'info')} />
        </Link>
      ))}
    </Card>
  )
}
