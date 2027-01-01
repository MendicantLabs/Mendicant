import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { SSE_EVENT_KINDS } from '@/lib/sseKinds'
import type { ActivityItem } from '@/api/types'

type EventListenerFn = (ev: ActivityItem) => void

const GRAPH_EVENT_PREFIXES = ['goal.', 'intent.', 'fact.', 'finding.', 'asset.', 'graph.']
const GRAPH_REFETCH_DEBOUNCE_MS = 300

function graphEventTaskId(event: ActivityItem): string | null {
  if (event.engagement_id) return event.engagement_id
  const payload = event.payload || {}
  const taskId = payload.task_id || payload.engagement_id
  return typeof taskId === 'string' ? taskId : null
}

interface EventsContextValue {
  connected: boolean
  resyncCount: number
  lastEventId: number
  subscribe: (fn: EventListenerFn) => () => void
}

const EventsCtx = createContext<EventsContextValue>({
  connected: false,
  resyncCount: 0,
  lastEventId: 0,
  subscribe: () => () => {},
})

export function useMendicantEvents(): EventsContextValue {
  return useContext(EventsCtx)
}

function invalidateForKind(qc: ReturnType<typeof useQueryClient>, kind: string) {
  if (kind.startsWith('approval.')) {
    void qc.invalidateQueries({ queryKey: ['approvals'] })
    void qc.invalidateQueries({ queryKey: ['approvals', 'pending-badge'] })
    return
  }
  if (kind.startsWith('retest.')) {
    void qc.invalidateQueries({ queryKey: ['findings'] })
    void qc.invalidateQueries({ queryKey: ['finding'] })
    void qc.invalidateQueries({ queryKey: ['retests'] })
    return
  }
  if (kind.startsWith('finding.')) {
    void qc.invalidateQueries({ queryKey: ['findings'] })
    return
  }
  if (kind.startsWith('chat.')) {
    void qc.invalidateQueries({ queryKey: ['chat', 'messages'] })
    void qc.invalidateQueries({ queryKey: ['chat', 'sessions'] })
    return
  }
  if (kind.startsWith('oversight.')) {
    void qc.invalidateQueries({ queryKey: ['oversight'] })
    void qc.invalidateQueries({ queryKey: ['dashboard'] })
    return
  }
  if (kind.startsWith('task.') || kind.startsWith('intent.') || kind.startsWith('tool.') || kind.startsWith('fact.') || kind.startsWith('asset.')) {
    void qc.invalidateQueries({ queryKey: ['tasks'] })
    void qc.invalidateQueries({ queryKey: ['task'] })
    void qc.invalidateQueries({ queryKey: ['dashboard'] })
    void qc.invalidateQueries({ queryKey: ['oversight'] })
  }
}

export function MendicantEventsProvider({ children }: { children: ReactNode }) {
  const qc = useQueryClient()
  const subsRef = useRef<Set<EventListenerFn>>(new Set())
  const lastIdRef = useRef(0)
  const [connected, setConnected] = useState(false)
  const [resyncCount, setResyncCount] = useState(0)
  const [lastEventId, setLastEventId] = useState(0)

  useEffect(() => {
    const es = new EventSource('/api/events')
    const graphRefreshTimers = new Map<string, number>()
    const handle = (raw: Event) => {
      const me = raw as MessageEvent<string>
      if (!me.data) return
      try {
        const ev = JSON.parse(me.data) as ActivityItem
        if (typeof ev.id === 'number' && ev.id > lastIdRef.current) {
          lastIdRef.current = ev.id
          setLastEventId(ev.id)
        }
        const kind = ev.kind || raw.type
        const graphTaskId = graphEventTaskId(ev)
        if (graphTaskId && GRAPH_EVENT_PREFIXES.some((prefix) => kind.startsWith(prefix))) {
          const pending = graphRefreshTimers.get(graphTaskId)
          if (pending !== undefined) window.clearTimeout(pending)
          const timer = window.setTimeout(() => {
            graphRefreshTimers.delete(graphTaskId)
            void qc.invalidateQueries({ queryKey: ['assessment-graph', graphTaskId] })
            void qc.invalidateQueries({ queryKey: ['assessment-intent', graphTaskId] })
          }, GRAPH_REFETCH_DEBOUNCE_MS)
          graphRefreshTimers.set(graphTaskId, timer)
        }
        subsRef.current.forEach((fn) => {
          try {
            fn({ ...ev, kind })
          } catch {
            // Subscriber errors never break the shared SSE stream.
          }
        })
        invalidateForKind(qc, kind)
      } catch {
        // Ignore malformed frames.
      }
    }

    for (const kind of SSE_EVENT_KINDS) es.addEventListener(kind, handle)
    es.addEventListener('message', handle)
    es.addEventListener('resync', () => {
      setResyncCount((n) => n + 1)
      void qc.invalidateQueries()
    })
    es.onopen = () => setConnected(true)
    es.onerror = () => setConnected(false)

    return () => {
      graphRefreshTimers.forEach((timer) => window.clearTimeout(timer))
      graphRefreshTimers.clear()
      es.close()
      setConnected(false)
    }
  }, [qc])

  const subscribe = useCallback((fn: EventListenerFn) => {
    subsRef.current.add(fn)
    return () => {
      subsRef.current.delete(fn)
    }
  }, [])

  return (
    <EventsCtx.Provider value={{ connected, resyncCount, lastEventId, subscribe }}>
      {children}
    </EventsCtx.Provider>
  )
}
