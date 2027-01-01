import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { apiGet, apiSend, type Page } from '@/api/client'
import { assessmentChatPath } from '@/lib/utils'
import type { FindingItem, LlmProfile, RetestItem } from '@/api/types'
import { useRetestTracker } from './RetestProvider'
import { useToast } from './Toaster'
import { Button } from './ui/button'
import { Field, Select, Textarea, Input } from './ui/controls'
import { Modal } from './ui/modal'
import { RetestBadge, StatusPill } from './ui/common'

export function RetestModal({
  finding,
  open,
  onClose,
  defaultProfileId,
}: {
  finding: FindingItem | null
  open: boolean
  onClose: () => void
  defaultProfileId?: string | null
}) {
  const [contextNote, setContextNote] = useState('')
  const [constraints, setConstraints] = useState('')
  const [profileId, setProfileId] = useState(defaultProfileId || '')
  const [target, setTarget] = useState('')
  const [scopeAck, setScopeAck] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const { trackRetest } = useRetestTracker()
  const { pushToast } = useToast()

  const fid = finding?.id || ''
  const existingQ = useQuery({
    queryKey: ['retests', 'finding', fid],
    queryFn: () => apiGet<{ items: RetestItem[] }>(`/api/findings/${encodeURIComponent(fid)}/retests`),
    enabled: Boolean(open && fid),
  })
  const profilesQ = useQuery({
    queryKey: ['llm-profiles', 'retest-options'],
    queryFn: () => apiGet<Page<LlmProfile>>('/api/llm-profiles'),
    enabled: open,
  })
  const running = (existingQ.data?.items || []).find((r) => r.status === 'running')

  const start = async () => {
    if (!finding || busy || running) return
    setBusy(true)
    setError(null)
    try {
      const body: Record<string, unknown> = {
        context_note: contextNote || undefined,
        constraints: constraints || undefined,
        llm_profile_id: profileId || undefined,
      }
      if (!finding.engagement_id) {
        body.scope_acknowledged = scopeAck
        body.target = target || undefined
      }
      const r = await apiSend<RetestItem>('POST', `/api/findings/${encodeURIComponent(finding.id)}/retest`, body)
      trackRetest(r.id, finding.id)
      pushToast({ title: 'Retest started', description: finding.title, tone: 'success' })
      setContextNote('')
      setConstraints('')
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal open={open} onClose={onClose} title="Retest finding" wide>
      {finding ? (
        <div className="space-y-4">
          <div className="rounded-md border border-border bg-muted/40 p-3">
            <div className="flex flex-wrap items-center gap-2">
              <StatusPill status={finding.status} />
              <RetestBadge status={finding.retest_status} />
            </div>
            <p className="mt-2 font-medium">{finding.title}</p>
            <p className="mt-1 text-xs text-muted-foreground">
              {finding.engagement_id ? 'Runs inside the parent task scope and policy rules.' : 'Standalone finding: confirm target scope below.'}
            </p>
          </div>

          {running ? (
            <div role="status" className="rounded-md border border-blue-600 bg-blue-50 p-3 text-sm dark:bg-blue-950/40" data-testid="retest-already-running">
              A retest is already running for this finding.{' '}
              {running.session_id ? (
                <a className="underline" href={assessmentChatPath(finding.engagement_id, running.session_id)}>Open live retest session</a>
              ) : null}
            </div>
          ) : null}

          <Field label="Context / fix version notes" htmlFor="retest-context" hint="Example: Applied patch 2.3.1; retest from external only.">
            <Textarea id="retest-context" rows={3} value={contextNote} onChange={(e) => setContextNote(e.target.value)} />
          </Field>
          <Field label="Constraints" htmlFor="retest-constraints" hint="Example: Do not run brute force; GET requests only.">
            <Textarea id="retest-constraints" rows={2} value={constraints} onChange={(e) => setConstraints(e.target.value)} />
          </Field>
          <Field label="Model profile" htmlFor="retest-profile">
            <Select id="retest-profile" value={profileId} onChange={(e) => setProfileId(e.target.value)}>
              <option value="">Default retester role binding</option>
              {(profilesQ.data?.items || []).filter((p) => p.enabled !== false).map((p) => (
                <option key={p.id} value={p.id}>{p.name} ({p.provider}/{p.model})</option>
              ))}
            </Select>
          </Field>

          {!finding.engagement_id ? (
            <>
              <Field label="Authorized target host or CIDR" htmlFor="retest-target" required>
                <Input id="retest-target" value={target} onChange={(e) => setTarget(e.target.value)} placeholder="127.0.0.1 or example.com" />
              </Field>
              <div className="flex items-start gap-2">
                <input id="retest-scope-ack" type="checkbox" checked={scopeAck} onChange={(e) => setScopeAck(e.target.checked)} className="mt-1 h-4 w-4" />
                <label htmlFor="retest-scope-ack" className="text-sm">I confirm this target is authorized for retesting</label>
              </div>
            </>
          ) : null}

          {error ? <p role="alert" className="text-sm text-red-700 dark:text-red-300">{error}</p> : null}
          <div className="flex justify-end gap-2">
            <Button variant="outline" onClick={onClose}>Cancel</Button>
            <Button onClick={start} disabled={busy || Boolean(running) || (!finding.engagement_id && !scopeAck)} data-testid="start-retest-submit">
              {busy ? 'Starting...' : 'Start retest'}
            </Button>
          </div>
        </div>
      ) : null}
    </Modal>
  )
}
