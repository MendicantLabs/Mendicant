import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from 'react'
import { useNavigate } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { apiGet } from '@/api/client'
import type { RetestItem } from '@/api/types'
import { verdictLabel } from '@/lib/format'
import { assessmentChatPath } from '@/lib/utils'
import { useToast } from './Toaster'
import { Button } from './ui/button'

interface RetestTrackValue {
  trackRetest: (retestId: string, findingId: string) => void
}

const RetestCtx = createContext<RetestTrackValue>({ trackRetest: () => {} })

export function useRetestTracker() {
  return useContext(RetestCtx)
}

function RetestPill({ id, onDone }: { id: string; onDone: (id: string) => void }) {
  const { pushToast } = useToast()
  const navigate = useNavigate()
  const qc = useQueryClient()
  const notifiedRef = useRef(false)
  const q = useQuery({
    queryKey: ['retests', 'poll', id],
    queryFn: () => apiGet<RetestItem>(`/api/retests/${id}`),
    refetchInterval: 2000,
  })
  const data = q.data
  const finished = data && data.status !== 'running'

  useEffect(() => {
    if (!data || data.status === 'running' || notifiedRef.current) return
    notifiedRef.current = true
    void qc.invalidateQueries({ queryKey: ['findings'] })
    void qc.invalidateQueries({ queryKey: ['finding'] })
    void qc.invalidateQueries({ queryKey: ['retests'] })
    const tone = data.conclusion === 'fixed' ? 'success' : data.conclusion === 'still_reproducible' ? 'error' : 'info'
    pushToast({
      title:
        data.status === 'completed'
          ? `Retest concluded: ${verdictLabel(data.conclusion)}`
          : `Retest ${data.status}`,
      tone,
      actionLabel: 'View evidence',
      onAction: () => navigate(`/findings?expand=${encodeURIComponent(data.finding_id)}`),
    })
    onDone(id)
  }, [data, id, qc, navigate, pushToast, onDone])

  if (!data || finished) return null
  return (
    <div className="pointer-events-auto flex items-center gap-3 rounded-full border border-blue-700 bg-card px-4 py-2.5 shadow-lg" data-testid={`retest-pill-${id}`}>
      <span className="h-3 w-3 animate-ping rounded-full bg-blue-600" aria-hidden="true" />
      <span className="text-sm font-medium">Retesting...</span>
      {data.session_id ? (
        <Button size="sm" variant="outline" onClick={() => navigate(assessmentChatPath(data.engagement_id, data.session_id || ''))}>
          Trace
        </Button>
      ) : null}
    </div>
  )
}

export function RetestProvider({ children }: { children: ReactNode }) {
  const [active, setActive] = useState<{ id: string; findingId: string }[]>([])

  const trackRetest = useCallback((retestId: string, findingId: string) => {
    setActive((prev) => (prev.some((x) => x.id === retestId) ? prev : [...prev, { id: retestId, findingId }]))
  }, [])

  const remove = useCallback((id: string) => {
    setActive((prev) => prev.filter((x) => x.id !== id))
  }, [])

  return (
    <RetestCtx.Provider value={{ trackRetest }}>
      {children}
      {active.length > 0 ? (
        <div className="pointer-events-none fixed bottom-4 right-4 z-50 flex flex-col gap-2" aria-live="polite">
          {active.map((a) => (
            <RetestPill key={a.id} id={a.id} onDone={remove} />
          ))}
        </div>
      ) : null}
    </RetestCtx.Provider>
  )
}
