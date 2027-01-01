import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { apiGet, apiSend } from '@/api/client'
import { useToast } from '@/components/Toaster'
import { Button } from '@/components/ui/button'
import { ErrorBanner, JsonBlock, LoadingBlock, StatusPill } from '@/components/ui/common'
import { Modal } from '@/components/ui/modal'

const MUTABLE_TASK_STATUSES = new Set(['draft', 'starting', 'running', 'paused', 'interrupted'])
const REQUEUE_INTENT_STATUSES = new Set(['failed', 'interrupted'])

export function AssignmentDetailsModal({
  taskId,
  taskStatus,
  archived = false,
  intentId,
  onClose,
}: {
  taskId: string
  taskStatus: string
  archived?: boolean
  intentId: string | null
  onClose: () => void
}) {
  const qc = useQueryClient()
  const { pushToast } = useToast()
  const detailQ = useQuery({
    queryKey: ['intent', taskId, intentId],
    queryFn: () => apiGet<Record<string, unknown>>(`/api/intents/${encodeURIComponent(intentId || '')}`),
    enabled: Boolean(intentId),
  })
  const requeueMut = useMutation({
    mutationFn: (id: string) => apiSend('POST', `/api/intents/${encodeURIComponent(id)}/requeue-as-new`, {}),
    onSuccess: async () => {
      onClose()
      await Promise.all([
        qc.invalidateQueries({ queryKey: ['task', taskId, 'intents'] }),
        qc.invalidateQueries({ queryKey: ['assessment-graph', taskId] }),
      ])
      pushToast({ title: 'Re-queued as new intent', tone: 'success' })
    },
    onError: (error) => pushToast({ title: 'Re-queue failed', description: String(error), tone: 'error' }),
  })
  const detail = detailQ.data
  const sameAssessment = !detail || detail.engagement_id === taskId || detail.task_id === taskId
  const mutable = MUTABLE_TASK_STATUSES.has(taskStatus) && !archived
  const eligible = mutable && sameAssessment && REQUEUE_INTENT_STATUSES.has(String(detail?.status || ''))

  return (
    <Modal open={Boolean(intentId)} onClose={onClose} title="Assignment details">
      {detailQ.isLoading ? <LoadingBlock rows={2} /> : detailQ.error ? <ErrorBanner error={detailQ.error}/> : detail && !sameAssessment ? (
        <ErrorBanner error={new Error('This assignment belongs to a different assessment.')} />
      ) : detail ? <div className="space-y-3 text-sm">
        <div className="flex items-center gap-3"><strong>{String(detail.worker_id || 'Unassigned')}</strong><StatusPill status={String(detail.status || 'unknown')}/></div>
        <p className="whitespace-pre-wrap break-words">{String(detail.instruction || 'No instruction recorded')}</p>
        {detail.completed_summary ? <p>{String(detail.completed_summary)}</p> : null}
        {detail.error ? <p className="text-red-700 dark:text-red-300">{String(detail.error)}</p> : null}
        {Array.isArray(detail.evidence_ids) && detail.evidence_ids.length > 0 &&
          <div><strong>Evidence IDs</strong>{detail.evidence_ids.map(id => <code key={String(id)} className="block select-all break-all text-xs">{String(id)}</code>)}</div>}
        <details><summary className="cursor-pointer">Raw assignment and steps</summary><JsonBlock value={detail} maxHeight="280px"/></details>
      </div> : null}
      {intentId && eligible ? <div className="mt-3 flex justify-end gap-2">
        <Button variant="outline" disabled={requeueMut.isPending} onClick={() => requeueMut.mutate(intentId)}>
          {requeueMut.isPending ? 'Re-queueing…' : 'Re-queue as new'}
        </Button>
      </div> : null}
      {intentId && detail && !eligible ? <p className="mt-3 text-xs text-muted-foreground" data-testid="assignment-requeue-unavailable">
        {!sameAssessment ? 'Re-queue is unavailable for an assignment outside this assessment.' : !mutable ? 'Re-queue is unavailable in this lifecycle or read-only view.' : 'Only failed or interrupted intents can be re-queued.'}
      </p> : null}
    </Modal>
  )
}
