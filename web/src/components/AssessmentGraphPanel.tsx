import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { apiGet } from '@/api/client'
import type { GraphPayload } from '@/api/types'
import { GraphCanvas } from '@/components/GraphCanvas'
import { useMendicantEvents } from '@/hooks/useMendicantEvents'
import { Button } from '@/components/ui/button'
import { ErrorBanner, LoadingBlock } from '@/components/ui/common'
import { cn } from '@/lib/utils'

const MUTABLE_TASK_STATUSES = new Set(['draft', 'starting', 'running', 'paused', 'interrupted'])
const REQUEUE_STATUSES = new Set(['running', 'paused', 'interrupted'])

interface AssessmentGraphPanelProps {
  taskId: string
  taskStatus?: string
  readOnly?: boolean
  className?: string
  heightClass?: string
}

export function AssessmentGraphPanel({
  taskId,
  taskStatus,
  readOnly: readOnlyProp = false,
  className,
  heightClass = 'h-[600px]',
}: AssessmentGraphPanelProps) {
  const { connected } = useMendicantEvents()
  const [graphMode, setGraphMode] = useState<'exploration' | 'assets'>('exploration')
  const graphQ = useQuery({
    queryKey: ['assessment-graph', taskId, graphMode],
    queryFn: ({ signal }) => apiGet<GraphPayload>(
      `/api/tasks/${encodeURIComponent(taskId)}/graph/${graphMode}`,
      signal,
    ),
    enabled: Boolean(taskId),
  })

  useEffect(() => {
    setGraphMode('exploration')
  }, [taskId])

  const historical = readOnlyProp || Boolean(taskStatus && !MUTABLE_TASK_STATUSES.has(taskStatus))
  const allowRequeue = !historical && REQUEUE_STATUSES.has(taskStatus || '')
  const graphData = graphQ.data

  return (
    <section
      aria-label="Attack graph"
      data-testid="assessment-graph-panel"
      className={cn('min-w-0 space-y-3', className)}
    >
      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" variant={graphMode === 'exploration' ? 'default' : 'outline'} aria-pressed={graphMode === 'exploration'} onClick={() => setGraphMode('exploration')}>Attack lineage</Button>
        <Button size="sm" variant={graphMode === 'assets' ? 'default' : 'outline'} aria-pressed={graphMode === 'assets'} onClick={() => setGraphMode('assets')}>Asset graph</Button>
        <span className="text-xs text-muted-foreground">Click a node to open its inspector and evidence drawer; use Focus lineage to filter ancestors and descendants.</span>
      </div>

      {historical ? (
        <div role="status" data-testid="graph-historical-state" className="rounded-md border border-border bg-muted/40 p-3 text-xs">
          Historical read-only view. Recorded evidence, lineage, filters, and downloads remain available; graph mutations are unavailable.
        </div>
      ) : null}
      {!historical && taskStatus === 'draft' ? (
        <div role="status" data-testid="graph-draft-state" className="rounded-md border border-border bg-muted/40 p-3 text-xs">
          Draft assessment. Opening this graph does not start execution; only recorded goals, intents, facts, findings, and assets are shown.
        </div>
      ) : null}
      {!historical && taskStatus === 'paused' ? (
        <div role="status" data-testid="graph-paused-state" className="rounded-md border border-amber-600 bg-amber-50 p-3 text-xs text-amber-950 dark:bg-amber-950/30 dark:text-amber-100">
          Assessment paused. The latest recorded graph remains available; execution-driven changes wait for an explicit Resume.
        </div>
      ) : null}
      {!historical && taskStatus === 'interrupted' ? (
        <div role="status" data-testid="graph-interrupted-state" className="rounded-md border border-amber-600 bg-amber-50 p-3 text-xs text-amber-950 dark:bg-amber-950/30 dark:text-amber-100">
          Interrupted assessment. Stored evidence is available, and recovery actions never replay the original execution automatically.
        </div>
      ) : null}
      {!historical && !connected ? (
        <div role="status" data-testid="graph-disconnected-state" className="rounded-md border border-amber-600 bg-amber-50 p-3 text-xs text-amber-950 dark:bg-amber-950/30 dark:text-amber-100">
          Live updates disconnected. The last retrieved graph remains visible, but new records may be stale until the event stream reconnects.
        </div>
      ) : null}
      {graphQ.isError && graphData ? (
        <ErrorBanner error={graphQ.error} onRetry={() => void graphQ.refetch()} />
      ) : null}

      {graphQ.isLoading && !graphData ? (
        <LoadingBlock />
      ) : graphQ.isError && !graphData ? (
        <ErrorBanner error={graphQ.error} onRetry={() => void graphQ.refetch()} />
      ) : (
        <GraphCanvas
          key={`${taskId}:${graphMode}`}
          taskId={taskId}
          nodes={graphData?.nodes || []}
          edges={graphData?.edges || []}
          truncated={graphData?.truncated}
          heightClass={heightClass}
          readOnly={historical}
          allowRequeue={allowRequeue}
        />
      )}
    </section>
  )
}

