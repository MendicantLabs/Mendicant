import { useDeferredValue, useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ChevronRight, PanelRightClose, RefreshCw } from 'lucide-react'
import { apiGet } from '@/api/client'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { StatusPill } from '@/components/ui/common'
import { Input, Select } from '@/components/ui/controls'
import type { OversightActivity, OversightActivityPage, OversightAgent } from './types'
import { oversightBasePath, participantKey, roleLabel } from './utils'

export type ActivityScope = 'all' | 'selected'

interface ActivityTimelineProps {
  taskId: string
  agents: OversightAgent[]
  selectedAgent: OversightAgent | null
  scope: ActivityScope
  onScopeChange: (scope: ActivityScope) => void
  onInspect: (item: OversightActivity) => void
  onCollapse: () => void
}

export function ActivityTimeline({
  taskId,
  agents,
  selectedAgent,
  scope,
  onScopeChange,
  onInspect,
  onCollapse,
}: ActivityTimelineProps) {
  const [search, setSearch] = useState('')
  const deferredSearch = useDeferredValue(search.trim())
  const unfiltered = !deferredSearch && scope === 'all'
  const activityQ = useQuery({
    queryKey: ['oversight', 'activity', taskId, deferredSearch],
    queryFn: ({ signal }) => apiGet<OversightActivityPage>(
      `${oversightBasePath(taskId)}/activity?search=${encodeURIComponent(deferredSearch)}&limit=200`,
      signal,
    ),
    refetchInterval: deferredSearch ? false : 5000,
  })

  const items = useMemo(() => {
    const all = activityQ.data?.items || []
    if (scope === 'all') return all
    if (!selectedAgent) return []
    const selectedKey = participantKey(selectedAgent)
    return all.filter((item) => `${item.agent_role || ''}:${item.agent_subject_id || ''}` === selectedKey)
  }, [activityQ.data?.items, scope, selectedAgent])

  return (
    <section aria-label="Activity timeline" className="flex h-full min-h-0 flex-col bg-card">
      <div className="border-b border-border p-3">
        <div className="flex items-center justify-between gap-2">
          <div>
            <p className="font-mono text-[10px] font-semibold uppercase tracking-[0.18em] text-cyan-700 dark:text-cyan-300">Assessment activity</p>
            <h3 className="mt-1 text-sm font-semibold">Live inspection rail</h3>
          </div>
          <div className="flex items-center gap-1">
            <Button
              variant="ghost"
              size="sm"
              className="min-h-11 min-w-11 px-2 sm:min-h-9"
              onClick={() => void activityQ.refetch()}
              disabled={activityQ.isFetching}
              aria-label="Refresh activity"
            >
              <RefreshCw className={`h-4 w-4 ${activityQ.isFetching ? 'motion-safe:animate-spin' : ''}`} aria-hidden="true" />
            </Button>
            <Button variant="ghost" size="sm" className="min-h-11 min-w-11 px-2 sm:min-h-9" onClick={onCollapse} aria-label="Collapse activity panel">
              <PanelRightClose className="h-4 w-4" aria-hidden="true" />
            </Button>
          </div>
        </div>
        <div className="mt-3 space-y-2">
          <div>
            <label htmlFor="oversight-activity-agent" className="sr-only">Activity scope</label>
            <Select
              id="oversight-activity-agent"
              aria-label="Activity scope"
              value={scope}
              onChange={(event) => onScopeChange(event.target.value as ActivityScope)}
              className="h-11 text-xs sm:h-9"
            >
              <option value="all">All assessment activity</option>
              <option value="selected" disabled={!selectedAgent}>Selected agent{selectedAgent ? ` · ${selectedAgent.display_name}` : ''}</option>
            </Select>
          </div>
          <div>
            <label htmlFor="oversight-activity-search" className="sr-only">Search activity</label>
            <Input
              id="oversight-activity-search"
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              placeholder="Search recorded activity…"
              className="h-11 text-xs sm:h-9"
            />
          </div>
        </div>
        <div className="mt-2 flex items-center justify-between gap-2 text-[10px] text-muted-foreground" aria-live="polite">
          <span>{items.length} shown · {activityQ.data?.total ?? items.length} recorded</span>
          <span>{activityQ.isFetching ? 'Syncing' : 'Live · 5s'}</span>
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto p-2">
        {activityQ.isLoading ? (
          <div role="status" className="space-y-3" aria-label="Loading activity">
            {[0, 1, 2].map((row) => <div key={row} className="h-20 animate-pulse border-l-2 border-border bg-muted/60 motion-reduce:animate-none" />)}
          </div>
        ) : activityQ.isError ? (
          <div role="alert" className="border-l-2 border-red-600 pl-3 text-sm">
            <p className="font-medium">Activity unavailable</p>
            <p className="mt-1 text-xs text-muted-foreground">{activityQ.error instanceof Error ? activityQ.error.message : 'The recorded timeline could not be loaded.'}</p>
            <Button variant="outline" size="sm" className="mt-3 min-h-11 sm:min-h-9" onClick={() => void activityQ.refetch()}>Retry activity</Button>
          </div>
        ) : items.length === 0 ? (
          <div className="py-8 text-center text-sm">
            <p className="font-medium">{unfiltered ? 'No activity recorded yet' : 'No activity matches this view'}</p>
            <p className="mt-1 text-xs text-muted-foreground">
              {unfiltered ? 'Historical records will appear here as agents report progress.' : scope === 'selected' && !deferredSearch ? 'No activity is recorded for the selected agent.' : 'Try a different search or activity scope.'}
            </p>
            {!unfiltered ? <Button variant="outline" size="sm" className="mt-3 min-h-11 sm:min-h-9" onClick={() => { setSearch(''); onScopeChange('all') }}>Show all activity</Button> : null}
          </div>
        ) : (
          <ol className="divide-y divide-border" aria-label="Recorded oversight activity">
            {items.map((item) => {
              const participant = agents.find((agent) => participantKey(agent) === `${item.agent_role || ''}:${item.agent_subject_id || ''}`)
              return (
                <li key={String(item.id)}>
                  <button
                    type="button"
                    className="group min-h-11 w-full cursor-pointer py-3 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    onClick={() => onInspect(item)}
                    aria-label={`Inspect activity: ${item.summary}`}
                    data-testid={`activity-item-${item.id}`}
                  >
                    <span className="grid grid-cols-[4.5rem_minmax(0,1fr)_1rem] gap-2">
                      <time className="font-mono text-[10px] leading-5 text-muted-foreground" dateTime={item.timestamp || undefined}>
                        {item.timestamp ? new Date(item.timestamp).toLocaleTimeString() : 'Not recorded'}
                      </time>
                      <span className="min-w-0">
                        <span className="flex flex-wrap items-center gap-1.5">
                          <Badge variant="outline" className="font-mono text-[9px] uppercase tracking-wider">{item.kind}</Badge>
                          {typeof item.details.retrieval_status === 'string' ? (
                            <span data-testid="retrieval-outcome-badge">Retrieval <StatusPill status={item.details.retrieval_status} /></span>
                          ) : typeof item.details.exit_status === 'string' ? <StatusPill status={item.details.exit_status} /> : null}
                          {typeof item.details.source_exit_status === 'string' ? (
                            <span data-testid="source-outcome-badge">Source <StatusPill status={item.details.source_exit_status} /></span>
                          ) : null}
                        </span>
                        <span className="mt-1.5 block break-words text-xs font-medium leading-relaxed group-hover:text-cyan-800 dark:group-hover:text-cyan-200">{item.summary}</span>
                        <span className="mt-1 block break-words text-[10px] text-muted-foreground">
                          {participant?.display_name || roleLabel(item.agent_role)}{item.agent_subject_id ? ` · ${item.agent_subject_id}` : ''}
                        </span>
                      </span>
                      <ChevronRight className="mt-1 h-4 w-4 text-muted-foreground motion-safe:transition-transform motion-safe:duration-150 group-hover:translate-x-0.5" aria-hidden="true" />
                    </span>
                  </button>
                </li>
              )
            })}
          </ol>
        )}
      </div>
    </section>
  )
}
