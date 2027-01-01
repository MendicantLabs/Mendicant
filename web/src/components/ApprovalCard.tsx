import { useMemo, useRef, useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { apiSend } from '@/api/client'
import type { ApprovalItem } from '@/api/types'
import { approvalCommandPreview, computeArgDiff, fieldsFromSchema, isLowRiskApproval } from '@/lib/approvals'
import { fmtRelative, fmtTime } from '@/lib/format'
import { cn } from '@/lib/utils'
import { useToast } from './Toaster'
import { Badge } from './ui/badge'
import { Button } from './ui/button'
import { Input, Select, Textarea } from './ui/controls'
import { JsonBlock, StatusPill } from './ui/common'
import { Modal } from './ui/modal'

export function ApprovalCard({
  approval,
  onDecided,
  taskName,
}: {
  approval: ApprovalItem
  onDecided?: (approval: ApprovalItem, decision: string) => void
  taskName?: string
}) {
  const [args, setArgs] = useState<Record<string, unknown>>(() => ({ ...(approval.args || {}) }))
  const [tab, setTab] = useState<'form' | 'raw'>('form')
  const [rawText, setRawText] = useState(() => JSON.stringify(approval.args || {}, null, 2))
  const [rawError, setRawError] = useState<string | null>(null)
  const [trustScope, setTrustScope] = useState<'once' | 'session_tool' | 'session_command_prefix'>('once')
  const [reasonOpen, setReasonOpen] = useState(false)
  const [reason, setReason] = useState('')
  const [confirmOpen, setConfirmOpen] = useState(false)
  const [decidedLocal, setDecidedLocal] = useState<string | null>(null)
  const reasonRef = useRef<HTMLTextAreaElement | null>(null)
  const editorRef = useRef<HTMLTextAreaElement | null>(null)
  const { pushToast } = useToast()
  const qc = useQueryClient()

  const dirty = useMemo(() => computeArgDiff(approval.args || {}, args).length > 0, [approval.args, args])
  const diff = useMemo(() => computeArgDiff(approval.args || {}, args), [approval.args, args])
  const fields = useMemo(() => fieldsFromSchema(approval), [approval])
  const lowRisk = isLowRiskApproval(approval)
  const effectiveStatus = decidedLocal || approval.status

  const approveMut = useMutation({
    mutationFn: () =>
      apiSend<ApprovalItem>('POST', `/api/approvals/${encodeURIComponent(approval.id)}/approve`, {
        edited_args: dirty ? args : null,
        trust_scope: trustScope,
      }),
    onSuccess: () => {
      setDecidedLocal('approved')
      setConfirmOpen(false)
      pushToast({ title: 'Approval recorded', description: `${approval.tool_name} marked approved`, tone: 'success' })
      void qc.invalidateQueries({ queryKey: ['approvals'] })
      onDecided?.(approval, 'approved')
    },
    onError: (err) => {
      pushToast({ title: 'Approve failed', description: err instanceof Error ? err.message : String(err), tone: 'error' })
    },
  })

  const rejectMut = useMutation({
    mutationFn: (r: string) =>
      apiSend<ApprovalItem>('POST', `/api/approvals/${encodeURIComponent(approval.id)}/reject`, { reason: r || null }),
    onSuccess: () => {
      setDecidedLocal('rejected')
      pushToast({ title: 'Approval rejected', description: approval.tool_name, tone: 'info' })
      void qc.invalidateQueries({ queryKey: ['approvals'] })
      onDecided?.(approval, 'rejected')
    },
    onError: (err) => {
      pushToast({ title: 'Reject failed', description: err instanceof Error ? err.message : String(err), tone: 'error' })
    },
  })

  const requestApprove = () => {
    if (approveMut.isPending || rawError || effectiveStatus !== 'pending') return
    if (!lowRisk) {
      setConfirmOpen(true)
      return
    }
    approveMut.mutate()
  }

  const updateField = (name: string, value: unknown) => {
    const next = { ...args, [name]: value }
    setArgs(next)
    setRawText(JSON.stringify(next, null, 2))
  }

  const onKeyDown = (e: React.KeyboardEvent<HTMLElement>) => {
    if (e.metaKey || e.ctrlKey || e.altKey) return
    const target = e.target as HTMLElement | null
    if (target) {
      const tag = target.tagName.toLowerCase()
      if (tag === 'input' || tag === 'textarea' || tag === 'select' || target.isContentEditable) return
    }
    const k = e.key.toLowerCase()
    if (k === 'a') {
      e.preventDefault()
      requestApprove()
    } else if (k === 'r') {
      e.preventDefault()
      setReasonOpen(true)
      window.setTimeout(() => reasonRef.current?.focus(), 0)
    } else if (k === 'm') {
      e.preventDefault()
      setTab('form')
      window.setTimeout(() => editorRef.current?.focus(), 0)
    } else if (e.key === 'Escape') {
      ;(e.currentTarget as HTMLElement).blur()
    }
  }

  return (
    <>
      <article
        tabIndex={0}
        aria-label={`Approval request ${approval.tool_name} (${approval.category || approval.safety_class || 'tool'})`}
        data-testid={`approval-card-${approval.id}`}
        data-risk={lowRisk ? 'low' : 'high'}
        onKeyDown={onKeyDown}
        className="rounded-lg border-2 border-amber-500/80 bg-card p-4 text-card-foreground shadow-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <code className="rounded bg-muted px-2 py-0.5 font-mono text-sm font-semibold">{approval.tool_name}</code>
            <Badge variant={approval.category === 'exploit' ? 'critical' : 'secondary'}>
              {approval.category || approval.safety_class || 'tool'}
            </Badge>
            <StatusPill status={effectiveStatus} />
            {taskName || approval.task_id ? (
              <span className="text-xs text-muted-foreground">Task: {taskName || approval.task_id}</span>
            ) : null}
            {approval.policy_revision !== null && approval.policy_revision !== undefined ? (
              <span className="font-mono text-xs text-muted-foreground">rev {approval.policy_revision}</span>
            ) : null}
          </div>
          <span className="text-xs text-muted-foreground" title={fmtTime(approval.created_at)}>
            Waiting {fmtRelative(approval.created_at)}
          </span>
        </div>

        <p className={cn('mt-2 text-sm', (approval.category || '').toLowerCase() === 'exploit' ? 'font-medium text-red-700 dark:text-red-300' : 'text-foreground')}>
          {approval.summary_of_risk || `Runs ${approval.tool_name} with supplied arguments.`}
        </p>

        <div className="mt-2 flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          <span className="rounded border border-border px-1.5 py-0.5">Scope policy revision {approval.policy_revision ?? 1}</span>
          <span className="rounded border border-border px-1.5 py-0.5">Shortcuts: A approve, M modify, R reject (not while typing)</span>
          <span className="rounded border border-border px-1.5 py-0.5">{lowRisk ? 'Low-risk: A approves directly' : 'High-risk: A opens confirm dialog'}</span>
        </div>

        {approval.status === 'pending' && !decidedLocal ? (
          <>
            <div className="mt-3 flex items-center gap-2 border-b border-border pb-2" role="tablist" aria-label="Approval arguments view">
              <Button size="sm" variant={tab === 'form' ? 'default' : 'outline'} role="tab" aria-selected={tab === 'form'} onClick={() => setTab('form')}>
                Form editor
              </Button>
              <Button size="sm" variant={tab === 'raw' ? 'default' : 'outline'} role="tab" aria-selected={tab === 'raw'} onClick={() => setTab('raw')}>
                Raw JSON
              </Button>
            </div>

            {tab === 'form' ? (
              <div className="mt-3 grid gap-3 sm:grid-cols-2">
                {fields.map((f) => {
                  const fid = `arg-${approval.id}-${f.name}`
                  const val = args[f.name]
                  if (f.enumValues && f.enumValues.length > 0) {
                    return (
                      <div key={f.name} className="space-y-1">
                        <label htmlFor={fid} className="block text-xs font-medium">{f.name}{f.required ? ' *' : ''}</label>
                        <Select id={fid} value={String(val ?? '')} onChange={(e) => updateField(f.name, e.target.value)}>
                          <option value="">Select value</option>
                          {f.enumValues.map((ev) => <option key={ev} value={ev}>{ev}</option>)}
                        </Select>
                      </div>
                    )
                  }
                  if (f.type === 'boolean') {
                    return (
                      <div key={f.name} className="flex items-center gap-2 pt-5">
                        <input
                          id={fid}
                          type="checkbox"
                          checked={Boolean(val)}
                          onChange={(e) => updateField(f.name, e.target.checked)}
                          className="h-4 w-4"
                        />
                        <label htmlFor={fid} className="text-xs font-medium">{f.name}</label>
                      </div>
                    )
                  }
                  return (
                    <div key={f.name} className="space-y-1">
                      <label htmlFor={fid} className="block text-xs font-medium">{f.name}{f.required ? ' *' : ''}</label>
                      {f.type === 'object' || f.type === 'array' ? (
                        <Textarea
                          id={fid}
                          rows={2}
                          className="font-mono text-xs"
                          defaultValue={JSON.stringify(val ?? (f.type === 'array' ? [] : {}))}
                          onBlur={(e) => {
                            try {
                              updateField(f.name, JSON.parse(e.target.value))
                            } catch {
                              pushToast({ title: `Invalid JSON in ${f.name}`, tone: 'error' })
                            }
                          }}
                        />
                      ) : (
                        <Input
                          id={fid}
                          type={f.type === 'number' || f.type === 'integer' ? 'number' : 'text'}
                          value={val === undefined || val === null ? '' : String(val)}
                          onChange={(e) =>
                            updateField(f.name, f.type === 'number' || f.type === 'integer' ? Number(e.target.value) : e.target.value)
                          }
                        />
                      )}
                    </div>
                  )
                })}
                {fields.length === 0 ? <JsonBlock value={approval.args} /> : null}
              </div>
            ) : (
              <div className="mt-3 space-y-1">
                <label htmlFor={`raw-${approval.id}`} className="block text-xs font-medium">Raw arguments JSON</label>
                <Textarea
                  ref={editorRef}
                  id={`raw-${approval.id}`}
                  rows={6}
                  className="font-mono text-xs"
                  value={rawText}
                  onChange={(e) => {
                    const t = e.target.value
                    setRawText(t)
                    try {
                      const parsed = JSON.parse(t) as unknown
                      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
                        setRawError('Arguments must be a JSON object')
                        return
                      }
                      setArgs(parsed as Record<string, unknown>)
                      setRawError(null)
                    } catch (err) {
                      setRawError(err instanceof Error ? err.message : 'Invalid JSON')
                    }
                  }}
                />
                {rawError ? <p role="alert" className="text-xs text-red-700 dark:text-red-300">{rawError}</p> : null}
              </div>
            )}

            {diff.length > 0 ? (
              <div className="mt-3 rounded-md border border-amber-600/50 bg-amber-50 p-2 text-xs dark:bg-amber-950/40" data-testid={`approval-diff-${approval.id}`}>
                <p className="font-semibold">Edited arguments (args_sha256 will be rebound by server):</p>
                <ul className="mt-1 list-inside list-disc">
                  {diff.map((d) => <li key={d.field} className="font-mono">{d.field}: {d.before} -&gt; {d.after}</li>)}
                </ul>
              </div>
            ) : null}

            {reasonOpen ? (
              <div className="mt-3 space-y-2">
                <label htmlFor={`reason-${approval.id}`} className="block text-xs font-medium">Rejection reason (optional)</label>
                <Textarea
                  ref={reasonRef}
                  id={`reason-${approval.id}`}
                  rows={2}
                  value={reason}
                  onChange={(e) => setReason(e.target.value)}
                  placeholder="Explain why this tool call should not run"
                />
              </div>
            ) : null}

            <div className="mt-4 flex flex-wrap items-center gap-2">
              <Button size="sm" onClick={requestApprove} disabled={approveMut.isPending || Boolean(rawError)}>
                {dirty ? 'Approve with edits' : 'Approve'}
              </Button>
              {reasonOpen ? (
                <Button size="sm" variant="destructive" onClick={() => rejectMut.mutate(reason)} disabled={rejectMut.isPending}>
                  Confirm reject
                </Button>
              ) : (
                <Button size="sm" variant="outline" onClick={() => { setReasonOpen(true); window.setTimeout(() => reasonRef.current?.focus(), 0) }}>
                  Reject
                </Button>
              )}
              <label htmlFor={`trust-${approval.id}`} className="sr-only">Approval trust scope</label>
              <Select
                id={`trust-${approval.id}`}
                className="h-9 w-auto text-xs"
                value={trustScope}
                onChange={(e) => setTrustScope(e.target.value as typeof trustScope)}
              >
                <option value="once">Approve once</option>
                <option value="session_tool">Always allow this tool in this task</option>
                <option value="session_command_prefix">Allow this command prefix in this task</option>
              </Select>
            </div>
          </>
        ) : (
          <div className="mt-3">
            <JsonBlock value={approval.args} />
            {approval.metadata?.invalidation_reason ? (
              <p className="mt-1 text-xs text-muted-foreground">Invalidation: {approval.metadata.invalidation_reason}</p>
            ) : null}
          </div>
        )}
      </article>

      <Modal open={confirmOpen} onClose={() => setConfirmOpen(false)} title="Confirm high-impact tool approval">
        <p className="text-sm text-foreground">
          This approval runs a high-impact <code className="font-mono">{approval.tool_name}</code> action. Review the exact command or request before confirming.
        </p>
        <pre data-testid="exploit-command-preview" className="mt-3 max-h-64 overflow-auto whitespace-pre-wrap rounded-md border border-border bg-muted p-3 font-mono text-xs">
          {approvalCommandPreview(approval)}
        </pre>
        <div className="mt-4 flex justify-end gap-2">
          <Button variant="outline" onClick={() => setConfirmOpen(false)}>Cancel</Button>
          <Button
            variant="destructive"
            data-testid="confirm-exploit-approve"
            onClick={() => approveMut.mutate()}
            disabled={approveMut.isPending}
          >
            Confirm exploit approval
          </Button>
        </div>
      </Modal>
    </>
  )
}
