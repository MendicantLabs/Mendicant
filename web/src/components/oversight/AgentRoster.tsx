import { useMemo, useState } from 'react'
import { Activity, ChevronRight } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { StatusPill } from '@/components/ui/common'
import { Input, Select } from '@/components/ui/controls'
import { cn } from '@/lib/utils'
import { LabeledFields } from './LabeledFields'
import type { OversightActivityEntry, OversightAgent } from './types'
import { displayTimestamp, participantKey, relativeTimestamp, roleLabel } from './utils'

interface AgentRosterProps {
  agents: OversightAgent[]
  selectedKey: string | null
  drawerId: string
  onOpen: (agent: OversightAgent, trigger: HTMLButtonElement) => void
  onInspectActivity: (agent: OversightAgent, activity: OversightActivityEntry) => void
  registerTrigger: (key: string, element: HTMLButtonElement | null) => void
}

export function AgentRoster({ agents, selectedKey, drawerId, onOpen, onInspectActivity, registerTrigger }: AgentRosterProps) {
  const [search, setSearch] = useState('')
  const [role, setRole] = useState('')
  const visibleAgents = useMemo(() => {
    const needle = search.trim().toLowerCase()
    return agents.filter((agent) => {
      if (role && agent.role !== role) return false
      if (!needle) return true
      return [agent.display_name, agent.subject_id, agent.role, agent.assigned_objective, agent.resolved_model_name, agent.runtime_state, agent.runtime?.source]
        .filter(Boolean)
        .some((value) => String(value).toLowerCase().includes(needle))
    })
  }, [agents, role, search])

  return (
    <section aria-label="Conversation participants" className="order-3 min-w-0 shrink-0 border-t border-border bg-card xl:order-1 xl:w-52 xl:border-r xl:border-t-0">
      <div className="border-b border-border p-3">
        <div className="flex items-center justify-between gap-2">
          <div>
            <p className="font-mono text-[10px] font-semibold uppercase tracking-[0.18em] text-cyan-700 dark:text-cyan-300">Participants</p>
            <h3 className="mt-1 text-sm font-semibold">Conversations</h3>
          </div>
          <Badge variant="outline" className="font-mono text-[10px] uppercase">{agents.length}</Badge>
        </div>
        <div className="mt-3 space-y-2">
          <div>
            <label htmlFor="oversight-agent-search" className="sr-only">Search agents</label>
            <Input
              id="oversight-agent-search"
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              placeholder="Find an agent…"
              className="h-11 text-xs sm:h-9"
            />
          </div>
          <div>
            <label htmlFor="oversight-agent-role" className="sr-only">Filter agents by role</label>
            <Select id="oversight-agent-role" value={role} onChange={(event) => setRole(event.target.value)} className="h-11 text-xs sm:h-9">
              <option value="">All roles</option>
              <option value="worker">Workers</option>
              <option value="retester">Retesters</option>
              <option value="reporter">Report writers</option>
              <option value="coordinator">Coordinators</option>
            </Select>
          </div>
        </div>
      </div>

      <div className="divide-y divide-border xl:max-h-[clamp(34rem,calc(100dvh-18rem),64rem)] xl:overflow-y-auto" aria-live="polite">
        {agents.length === 0 ? (
          <p className="p-5 text-sm text-muted-foreground">No agents are assigned to this assessment yet.</p>
        ) : visibleAgents.length === 0 ? (
          <div className="p-4 text-sm">
            <p className="text-muted-foreground">No agents match these filters.</p>
            <Button variant="ghost" className="mt-1 min-h-11 px-0" onClick={() => { setSearch(''); setRole('') }}>Clear agent filters</Button>
          </div>
        ) : visibleAgents.map((agent) => {
          const key = participantKey(agent)
          const selected = selectedKey === key
          const latest = agent.recent_activity[0]
          return (
            <article
              key={key}
              aria-label={`${agent.display_name}, ${roleLabel(agent.role)}`}
              className={cn(
                'border-l-2 bg-card motion-safe:transition-colors motion-safe:duration-150',
                selected ? 'border-l-cyan-500 bg-cyan-50/60 dark:bg-cyan-950/20' : 'border-l-transparent',
              )}
            >
              <button
                ref={(element) => registerTrigger(key, element)}
                type="button"
                className="group flex min-h-11 w-full cursor-pointer items-start gap-2 p-3 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                aria-label={`Open conversation with ${agent.display_name}`}
                aria-expanded={selected}
                aria-controls={drawerId}
                onClick={(event) => onOpen(agent, event.currentTarget)}
              >
                <span className="min-w-0 flex-1">
                  <span className="flex flex-wrap items-center gap-1.5">
                    <strong className="break-words text-xs">{agent.display_name}</strong>
                    <ChevronRight className={cn('h-3.5 w-3.5 text-muted-foreground motion-safe:transition-transform motion-safe:duration-150', selected && 'translate-x-0.5 text-cyan-600')} aria-hidden="true" />
                  </span>
                  <span className="mt-1 block text-[10px] text-muted-foreground">{roleLabel(agent.role)} · {agent.runtime_state}</span>
                  <span className="mt-1 block break-all font-mono text-[9px] text-muted-foreground">{agent.subject_id}</span>
                </span>
                <StatusPill status={agent.runtime_state} />
              </button>

              <div className="px-3 pb-3 text-[10px] text-muted-foreground">
                <p>{agent.resolved_model_name || 'Model not recorded'}</p>
                <p className="mt-1">
                  {agent.heartbeat_at ? (
                    <time dateTime={agent.heartbeat_at} title={displayTimestamp(agent.heartbeat_at)}>
                      <span className="mr-1 inline-block h-1.5 w-1.5 rounded-full bg-cyan-500" aria-hidden="true" />
                      Heartbeat {relativeTimestamp(agent.heartbeat_at)}
                    </time>
                  ) : agent.runtime?.source === 'configuration' ? 'Configured · not started' : 'No heartbeat recorded'}
                </p>
                {latest ? (
                  <button
                    type="button"
                    className="mt-2 flex min-h-11 w-full cursor-pointer items-start gap-1.5 border-t border-border/70 pt-2 text-left hover:text-cyan-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring dark:hover:text-cyan-200"
                    onClick={() => onInspectActivity(agent, latest)}
                    aria-label={`Inspect latest activity for ${agent.display_name}`}
                  >
                    <Activity className="mt-0.5 h-3.5 w-3.5 shrink-0 text-cyan-600 dark:text-cyan-300" aria-hidden="true" />
                    <span className="min-w-0">
                      <span className="block break-words leading-relaxed">{latest.summary}</span>
                      <span className="mt-0.5 block font-mono text-[9px] uppercase tracking-wider">{latest.kind}</span>
                    </span>
                  </button>
                ) : <p className="mt-2 border-t border-border/70 pt-2">No recent activity recorded</p>}
                <details className="mt-2 text-xs">
                  <summary className="min-h-11 cursor-pointer rounded-sm py-2 font-mono text-[9px] uppercase tracking-wider focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:min-h-9">Participant details</summary>
                  <div className="mt-1 border-l border-border pl-2">
                    <p className="mb-2 break-words text-[10px] leading-relaxed">{agent.assigned_objective || 'No participant objective recorded.'}</p>
                    <LabeledFields value={agent.current_state} />
                  </div>
                </details>
              </div>
            </article>
          )
        })}
      </div>
    </section>
  )
}
