import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { Activity, RefreshCw } from 'lucide-react'
import { apiGet, type Page } from '@/api/client'
import { fmtRelative, fmtTime } from '@/lib/format'
import { Button } from './ui/button'
import { Input } from './ui/controls'
import { JsonBlock, StatusPill } from './ui/common'

type Worker = {
  worker_id: string
  status: string
  last_heartbeat_at?: string
  current_intent_id?: string
  completed_count?: number
  error?: string
}
type Step = {
  id: number
  worker_id?: string
  created_at?: string
  summary?: string
  kind: string
  tool_name?: string
  outcome?: string
  exit_status?: string
  exit_code?: number | null
  timed_out?: boolean
  blocked_by_scope?: boolean
  retrieval_status?: string | null
  source_tool_execution_id?: string | null
  source_exit_status?: string | null
  source_exit_code?: number | null
  source_timed_out?: boolean | null
  source_blocked_by_scope?: boolean | null
  step_index: number
  duration_ms?: number
  intent_id?: string
}
type Props = {
  taskId: string
  history?: boolean
  intents: { id: string; instruction?: string }[]
  sandbox?: string
  onReview?: (id:string)=>void
  showIntent: (id: string) => void
}
const utc = (s?: string) => (s && !/(Z|[+-]\d\d:\d\d)$/.test(s) ? s + 'Z' : s)
const card = 'min-w-0 rounded-lg border border-border bg-card'
const label = 'text-xs font-semibold text-muted-foreground'
const size = 40

export function ActivityMonitor({ taskId, history, intents, sandbox, showIntent, onReview }: Props) {
  const [id, select] = useState('')
  const [page, setPage] = useState(0)
  const [search, setSearch] = useState('')
  const [question, ask] = useState('Assignment')
  const query = search.trim()
  const root = '/api/tasks/' + encodeURIComponent(taskId)
  const workers = useQuery({
    queryKey: ['task', taskId, 'workers'],
    queryFn: () => apiGet<Page<Worker>>(root + '/workers'),
    refetchInterval: 5000,
  })
  const feed = useQuery({
    queryKey: ['task', taskId, 'activity', id, page, query],
    queryFn: () =>
      apiGet<Page<Step>>(
        root +
          '/traces' +
          (query
            ? '/search?limit=200&q=' + encodeURIComponent(query)
            : '?limit=' +
              size +
              '&offset=' +
              page * size +
              (id ? '&worker_id=' + encodeURIComponent(id) : '')),
      ),
    refetchInterval: page || query ? false : 5000,
  })
  const ready = useQuery({
    queryKey: ['readiness'],
    queryFn: () => apiGet<{ ready: boolean }>('/api/ready'),
    refetchInterval: 30000,
  })
  const proxy = useQuery({
    queryKey: ['proxy', 'status'],
    queryFn: () => apiGet<{ configured: boolean; ok: boolean }>('/api/proxy/status'),
    staleTime: 15000,
  })
  const roster = workers.data?.items || []
  const current = roster.find((w) => w.worker_id === id)
  const steps = feed.data?.items || []
  const assignment = intents.find((i) => i.id === current?.current_intent_id)
  const refresh = () => {
    void workers.refetch()
    void feed.refetch()
    void ready.refetch()
    void proxy.refetch()
  }
  const choose = (next: string) => {
    select(next)
    setPage(0)
    setSearch('')
    ask('Assignment')
  }
  return (
    <section className="space-y-3 text-sm" aria-label="Worker supervision">
      <div className="flex flex-wrap items-center gap-3">
        <Activity className="h-4 w-4 text-teal-600 dark:text-teal-300" />
        <h2 className="font-semibold">{history ? 'Activity history' : 'Worker activity'}</h2>
        <span className="text-xs text-muted-foreground" role="status">
          {feed.isError || workers.isError
            ? 'Refresh failed · cached data may be stale'
            : !feed.data || !workers.data
              ? 'Loading records…'
              : page || query
                ? 'Browsing history'
                : 'Updated ' + new Date(feed.dataUpdatedAt).toLocaleTimeString() + ' · every 5s'}
        </span>
        <Button className="ml-auto" size="sm" variant="outline" onClick={refresh}>
          <RefreshCw className="mr-2 h-3 w-3" />
          Refresh
        </Button>
      </div>
      <div className="grid items-start gap-3 lg:grid-cols-[12rem_minmax(0,1fr)]">
        <div className={card + ' max-h-[30rem] overflow-auto p-2'}>
          <button
            className={
              'flex w-full justify-between rounded-md p-2 font-medium ' +
              (!id ? 'bg-accent' : 'hover:bg-muted')
            }
            aria-pressed={!id}
            onClick={() => choose('')}
          >
            All activity <span>{workers.data ? roster.length : '—'}</span>
          </button>
          {workers.isError ? (
            <p role="alert" className="p-2 text-xs">
              Worker status unavailable
            </p>
          ) : workers.data && !roster.length ? (
            <p className="p-2 text-xs">No workers registered</p>
          ) : null}
          {roster.map((w) => (
            <button
              key={w.worker_id}
              aria-pressed={id === w.worker_id}
              onClick={() => choose(w.worker_id)}
              className={
                'mt-1 block w-full rounded-md border-l-2 p-2 text-left ' +
                (id === w.worker_id ? 'border-teal-500 bg-accent' : 'border-transparent hover:bg-muted')
              }
            >
              <span className="flex flex-wrap items-center justify-between gap-1">
                <strong>{w.worker_id}</strong>
                <StatusPill status={w.status} />
              </span>
              <span className="mt-1 block text-xs text-muted-foreground">
                Heartbeat {w.last_heartbeat_at ? fmtRelative(utc(w.last_heartbeat_at)) : 'unknown'}
              </span>
              {w.error && (
                <span className="block text-xs text-red-600 dark:text-red-300">Error recorded</span>
              )}
            </button>
          ))}
        </div>
        <div className={card + ' overflow-hidden'}>
          {id && (
            <div className="space-y-2 border-b border-border bg-muted/30 p-3">
              <div className="flex flex-wrap items-center gap-2">
                <strong>{id}</strong>
                {onReview && <Button size="sm" onClick={()=>onReview(id)}>Ask about {id}</Button>}
                <span className={label}>
                  {current ? (current.completed_count ?? '—') + ' completed' : 'Runtime unavailable'}
                </span>
                {['Assignment', 'Last heartbeat', 'Reported error'].map((q) => (
                  <Button
                    size="sm"
                    key={q}
                    variant={question === q ? 'outline' : 'ghost'}
                    aria-pressed={question === q}
                    onClick={() => ask(q)}
                  >
                    {q}
                  </Button>
                ))}
              </div>
              <p className="break-words text-xs" aria-live="polite">
                {!current ? (
                  'No current worker record.'
                ) : question === 'Last heartbeat' ? (
                  fmtTime(utc(current.last_heartbeat_at))
                ) : question === 'Reported error' ? (
                  current.error || 'No error reported in the worker record.'
                ) : current.current_intent_id ? (
                  <button
                    onClick={() => showIntent(current.current_intent_id!)}
                    className="text-left underline"
                  >
                    {assignment?.instruction || 'View assignment ' + current.current_intent_id}
                  </button>
                ) : (
                  'No current assignment recorded.'
                )}
              </p>
            </div>
          )}
          {history && (
            <div className="p-3">
              <Input
                aria-label="Search all worker traces"
                placeholder="Search all workers by summary…"
                value={search}
                onChange={(e) => {
                  select('')
                  setPage(0)
                  setSearch(e.target.value)
                }}
              />
            </div>
          )}
          <div className="flex justify-between bg-muted/40 px-3 py-2 text-xs text-muted-foreground">
            <span>{query ? 'Search results · up to 200' : 'Newest first'}</span>
            <span>{feed.data ? feed.data.total + ' records' : '—'}</span>
          </div>
          <div className="max-h-[26rem] divide-y divide-border overflow-auto">
            {feed.isError && (
              <p role="alert" className="p-4">
                Activity unavailable. Check the service and refresh.
              </p>
            )}
            {feed.isLoading && <p className="p-4">Reading activity…</p>}
            {feed.isSuccess && !steps.length && (
              <p className="p-5 text-muted-foreground">
                {query
                  ? 'No matching summaries.'
                  : id
                    ? 'No events recorded for this worker.'
                    : 'No activity recorded for this assessment.'}
              </p>
            )}
            {steps.map((s) => (
              <details key={s.id}>
                <summary className="cursor-pointer list-none px-3 py-2 hover:bg-muted">
                  <span className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
                    <time title={fmtTime(utc(s.created_at))} className="font-mono text-muted-foreground">
                      {s.created_at ? new Date(utc(s.created_at)!).toLocaleTimeString() : '—'}
                    </time>
                    <strong className="text-teal-700 dark:text-teal-300">
                      {s.worker_id || 'Unassigned'}
                    </strong>
                    <b>{s.tool_name || 'Event'}</b>
                    <span>{s.kind?.replaceAll('_', ' ')}</span>
                    {s.retrieval_status ? <span>Retrieval <StatusPill status={s.retrieval_status} /></span> : s.outcome && <StatusPill status={s.outcome} />}
                    {s.source_exit_status && <span>Source <StatusPill status={s.source_exit_status} /></span>}
                    <span className="ml-auto text-muted-foreground">
                      {s.duration_ms != null ? Math.round(s.duration_ms) + ' ms · ' : ''}#{s.id} ›
                    </span>
                  </span>
                  <span className="mt-1 block truncate text-xs text-muted-foreground">
                    {s.summary || 'View event details'}
                  </span>
                </summary>
                <div className="space-y-2 bg-muted/30 p-3 text-xs">
                  <p>
                    {fmtTime(utc(s.created_at))} · Step {s.step_index}
                  </p>
                  <p className="whitespace-pre-wrap break-words">{s.summary}</p>
                  {(s.blocked_by_scope || s.source_blocked_by_scope) && (
                    <p>
                      Policy denied this request. Review the assessment’s authorized scope. This event does
                      not establish a network outage.
                    </p>
                  )}
                  {s.retrieval_status && <p>Artifact retrieval: {s.retrieval_status}. Source execution: {s.source_exit_status || 'not recorded'}.</p>}
                  {s.intent_id && (
                    <button className="underline" onClick={() => showIntent(s.intent_id!)}>
                      View assignment
                    </button>
                  )}
                  <details>
                    <summary className="cursor-pointer">Raw record</summary>
                    <JsonBlock value={s} />
                  </details>
                </div>
              </details>
            ))}
          </div>
          {!query && (page > 0 || (feed.data?.total || 0) > size) && (
            <div className="flex items-center justify-between border-t border-border p-2 text-xs">
              <Button size="sm" variant="ghost" disabled={!page} onClick={() => setPage(page - 1)}>
                Newer
              </Button>
              Page {page + 1}
              <Button
                size="sm"
                variant="ghost"
                disabled={(page + 1) * size >= (feed.data?.total || 0)}
                onClick={() => setPage(page + 1)}
              >
                Older
              </Button>
            </div>
          )}
        </div>
      </div>
      {!history && (
        <div className={card + ' flex flex-wrap gap-x-5 gap-y-2 p-3 text-xs'}>
          <b>Service health</b>
          <span>
            API & database · {ready.isError ? 'Check failed' : ready.data?.ready ? 'Ready' : 'Checking…'}
          </span>
          <span>Sandbox · {sandbox || 'Unknown'}</span>
          <span>
            Proxy ·{' '}
            {proxy.isError
              ? 'Unavailable'
              : !proxy.data
                ? 'Checking…'
                : proxy.data.ok
                  ? 'Reachable'
                  : proxy.data.configured
                    ? 'Unreachable'
                    : 'Unconfigured'}
          </span>
          <Link className="ml-auto underline" to="/settings/llm">
            Check model connection
          </Link>
        </div>
      )}
    </section>
  )
}
