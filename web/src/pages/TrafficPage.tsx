import { useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { apiGet, apiSend, fetchArtifactText, triggerDownload, type Page } from '@/api/client'
import type { ChatSessionItem, TrafficDetail, TrafficSummary } from '@/api/types'
import { buildCurlCommand, fmtTime } from '@/lib/format'
import { useToast } from '@/components/Toaster'
import { Button } from '@/components/ui/button'
import { Field, Input, Select } from '@/components/ui/controls'
import { EmptyState, ErrorBanner, LoadingBlock, PageHeader, StatusPill } from '@/components/ui/common'
import { Modal } from '@/components/ui/modal'
import { useAssessment } from '@/components/AssessmentContext'

function BodyViewer({ url, truncated }: { url?: string | null; truncated?: boolean }) {
  const [text, setText] = useState<string | null>(null)
  const [hex, setHex] = useState(false)
  const [loading, setLoading] = useState(false)

  const load = async () => {
    if (!url || loading) return
    setLoading(true)
    try {
      setText(await fetchArtifactText(url))
    } catch (e) {
      setText(`Failed to load body: ${e instanceof Error ? e.message : String(e)}`)
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="space-y-2">
      {truncated ? <p className="rounded bg-amber-100 p-2 text-xs text-amber-950 dark:bg-amber-950 dark:text-amber-50">Truncated body captured (preview capped by max body size)</p> : null}
      {!url ? <p className="text-xs text-muted-foreground">No body recorded.</p> : (
        <>
          {text === null ? <Button size="sm" variant="outline" onClick={load} disabled={loading}>{loading ? 'Loading...' : 'Load body'}</Button> : (
            <>
              <div className="flex items-center gap-2">
                <Button size="sm" variant="ghost" onClick={() => setHex(!hex)}>{hex ? 'Text view' : 'Hex view'}</Button>
                <Button size="sm" variant="ghost" onClick={() => triggerDownload(url)}>Download raw body</Button>
              </div>
              {hex ? (
                <pre className="max-h-72 overflow-auto rounded bg-muted p-2 font-mono text-xs">
                  {Array.from(text.slice(0, 4000)).map((ch) => ch.charCodeAt(0).toString(16).padStart(2, '0')).join(' ')}
                </pre>
              ) : (
                <pre className="max-h-72 overflow-auto whitespace-pre-wrap rounded bg-muted p-2 font-mono text-xs">{text.slice(0, 20000)}</pre>
              )}
            </>
          )}
        </>
      )}
    </div>
  )
}

function TrafficDetailDrawer({ trafficId, onClose }: { trafficId: number; onClose: () => void }) {
  const [tab, setTab] = useState<'overview' | 'request' | 'response'>('overview')
  const [revealed, setRevealed] = useState(false)
  const [sendChatOpen, setSendChatOpen] = useState(false)
  const [findingOpen, setFindingOpen] = useState(false)
  const [chatSid, setChatSid] = useState('')
  const [fTitle, setFTitle] = useState('')
  const [fSeverity, setFSeverity] = useState('medium')
  const [replayResult, setReplayResult] = useState<{ status_code: number; duration_ms: number; body_preview: string } | null>(null)
  const [replayConfirm, setReplayConfirm] = useState<'confirmed' | 'scope_acknowledged' | null>(null)
  const [replayAck, setReplayAck] = useState(false)
  const { pushToast } = useToast()

  const detailQ = useQuery({
    queryKey: ['traffic', 'detail', trafficId, revealed],
    queryFn: () => apiGet<TrafficDetail>(`/api/traffic/${trafficId}${revealed ? '?reveal_headers=true' : ''}`),
  })
  const chatsQ = useQuery({
    queryKey: ['chat', 'sessions', 'traffic-send'],
    queryFn: () => apiGet<Page<ChatSessionItem>>('/api/chat/sessions?limit=100'),
    enabled: sendChatOpen,
  })

  const doReplay = async (extra: Record<string, unknown> = {}) => {
    try {
      const res = await apiSend<{ status_code: number; duration_ms: number; body_preview: string }>('POST', `/api/traffic/${trafficId}/replay`, extra)
      setReplayResult(res)
      setReplayConfirm(null)
      pushToast({ title: `Replay completed: HTTP ${res.status_code}`, tone: 'success' })
    } catch (err) {
      const code = (err as { code?: string })?.code
      if (code === 'replay_requires_confirmation') {
        setReplayConfirm('confirmed')
      } else if (code === 'scope_confirmation_required') {
        setReplayConfirm('scope_acknowledged')
      } else {
        pushToast({ title: 'Replay blocked or failed', description: err instanceof Error ? err.message : String(err), tone: 'error' })
      }
    }
  }

  const d = detailQ.data
  const url = d ? `${d.scheme}://${d.host}:${d.port}${d.path}` : ''

  return (
    <div className="space-y-4 rounded-lg border border-border bg-card p-4" data-testid="traffic-detail-drawer">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border pb-3">
        <h3 className="font-semibold">Flow #{trafficId}</h3>
        <div className="flex flex-wrap gap-2">
          <Button size="sm" variant="outline" onClick={() => doReplay()}>Replay</Button>
          <Button size="sm" variant="outline" onClick={() => setSendChatOpen(true)}>Send to chat</Button>
          <Button size="sm" variant="outline" onClick={() => setFindingOpen(true)}>Create finding from traffic</Button>
          <Button size="sm" variant="outline" onClick={() => { if (d) void navigator.clipboard?.writeText(buildCurlCommand({ ...d, req_headers: d.req_headers })).then(() => pushToast({ title: 'cURL command copied', tone: 'success' })) }}>Copy as cURL</Button>
          <Button size="sm" variant="ghost" onClick={onClose} aria-label="Close traffic detail">Close</Button>
        </div>
      </div>
      {detailQ.isLoading ? <LoadingBlock rows={2} /> : null}
      {detailQ.error ? <ErrorBanner error={detailQ.error} /> : null}

      {replayResult ? (
        <div className="rounded-md border border-emerald-700 bg-emerald-50 p-3 text-xs dark:bg-emerald-950/40" data-testid="replay-result">
          <p className="font-semibold">Replay HTTP {replayResult.status_code} in {replayResult.duration_ms} ms</p>
          <pre className="mt-1 max-h-40 overflow-auto whitespace-pre-wrap font-mono">{replayResult.body_preview}</pre>
        </div>
      ) : null}

      <div className="flex gap-2" role="tablist" aria-label="Traffic detail sections">
        {(['overview', 'request', 'response'] as const).map((t) => (
          <Button key={t} size="sm" variant={tab === t ? 'default' : 'outline'} role="tab" aria-selected={tab === t} onClick={() => setTab(t)}>{t.charAt(0).toUpperCase() + t.slice(1)}</Button>
        ))}
      </div>

      {d && tab === 'overview' ? (
        <div className="space-y-2 text-sm">
          <p className="font-mono text-xs break-all">{url}</p>
          <p>Status: <strong>{d.status_code ?? '-'}</strong> · Duration: {d.duration_ms ?? 0} ms · Captured: {fmtTime(d.created_at)}</p>
          <p className="text-xs text-muted-foreground">Engagement: {d.engagement_id || 'unattributed'} · Tool execution: {d.tool_execution_id || 'none'}</p>
        </div>
      ) : null}
      {d && tab === 'request' ? (
        <div className="space-y-3">
          <div className="flex items-center justify-between">
            <p className="text-xs font-medium">Headers</p>
            {!revealed ? <Button size="sm" variant="ghost" onClick={() => setRevealed(true)}>Reveal headers (audited)</Button> : <span className="text-xs text-muted-foreground">Revealed (audit entry written)</span>}
          </div>
          <pre className="max-h-48 overflow-auto rounded bg-muted p-2 font-mono text-xs">{Object.entries(d.req_headers || {}).map(([k, v]) => `${k}: ${v}`).join('\n') || '(none)'}</pre>
          <BodyViewer url={d.req_body_url} truncated={d.req_truncated} />
        </div>
      ) : null}
      {d && tab === 'response' ? (
        <div className="space-y-3">
          <p className="text-xs font-medium">Response headers</p>
          <pre className="max-h-48 overflow-auto rounded bg-muted p-2 font-mono text-xs">{Object.entries(d.res_headers || {}).map(([k, v]) => `${k}: ${v}`).join('\n') || '(none)'}</pre>
          <BodyViewer url={d.res_body_url} truncated={d.res_truncated} />
        </div>
      ) : null}

      <Modal open={sendChatOpen} onClose={() => setSendChatOpen(false)} title="Send flow context to chat">
        <div className="space-y-3 text-sm">
          <Field label="Chat session" htmlFor="traffic-chat-session">
            <Select id="traffic-chat-session" value={chatSid} onChange={(e) => setChatSid(e.target.value)}>
              <option value="">Select a chat session</option>
              {(chatsQ.data?.items || []).map((s) => <option key={s.id} value={s.id}>{s.title}</option>)}
            </Select>
          </Field>
          <div className="flex justify-end gap-2">
            <Button variant="outline" onClick={() => setSendChatOpen(false)}>Cancel</Button>
            <Button disabled={!chatSid} onClick={() => {
              apiSend('POST', `/api/traffic/${trafficId}/send-to-chat`, { chat_session_id: chatSid })
                .then(() => { setSendChatOpen(false); pushToast({ title: 'Sent to chat', tone: 'success' }) })
                .catch((err) => pushToast({ title: 'Send to chat failed', description: err instanceof Error ? err.message : String(err), tone: 'error' }))
            }}>Send</Button>
          </div>
        </div>
      </Modal>

      <Modal open={findingOpen} onClose={() => setFindingOpen(false)} title="Create candidate finding from traffic">
        <div className="space-y-3 text-sm">
          <Field label="Finding title" htmlFor="traffic-f-title" required>
            <Input id="traffic-f-title" value={fTitle} onChange={(e) => setFTitle(e.target.value)} placeholder={url.slice(0, 80)} />
          </Field>
          <Field label="Severity" htmlFor="traffic-f-sev">
            <Select id="traffic-f-sev" value={fSeverity} onChange={(e) => setFSeverity(e.target.value)}>
              {['critical', 'high', 'medium', 'low', 'info'].map((s) => <option key={s} value={s}>{s}</option>)}
            </Select>
          </Field>
          <div className="flex justify-end gap-2">
            <Button variant="outline" onClick={() => setFindingOpen(false)}>Cancel</Button>
            <Button disabled={!fTitle.trim()} onClick={() => {
              apiSend('POST', `/api/traffic/${trafficId}/finding`, { title: fTitle, severity: fSeverity })
                .then(() => { setFindingOpen(false); pushToast({ title: 'Candidate finding created', tone: 'success' }) })
                .catch((err) => pushToast({ title: 'Create finding failed', description: err instanceof Error ? err.message : String(err), tone: 'error' }))
            }}>Create candidate</Button>
          </div>
        </div>
      </Modal>

      <Modal open={Boolean(replayConfirm)} onClose={() => setReplayConfirm(null)} title="Confirm traffic replay">
        <div className="space-y-3 text-sm">
          <p>{replayConfirm === 'confirmed' ? 'Policy requires explicit confirmation for this replay request.' : 'Standalone traffic replay requires confirming authorization for the recorded target.'}</p>
          {replayConfirm === 'scope_acknowledged' ? (
            <div className="flex items-center gap-2">
              <input id="replay-scope-ack" type="checkbox" checked={replayAck} onChange={(e) => setReplayAck(e.target.checked)} className="h-4 w-4" />
              <label htmlFor="replay-scope-ack">I confirm authorization to replay to this target</label>
            </div>
          ) : null}
          <div className="flex justify-end gap-2">
            <Button variant="outline" onClick={() => setReplayConfirm(null)}>Cancel</Button>
            <Button disabled={replayConfirm === 'scope_acknowledged' && !replayAck} onClick={() => doReplay(replayConfirm === 'confirmed' ? { confirmed: true } : { scope_acknowledged: true })}>
              Confirm replay
            </Button>
          </div>
        </div>
      </Modal>
    </div>
  )
}

export function TrafficPanel({ fixedTaskId }: { fixedTaskId?: string }) {
  const [searchParams, setSearchParams] = useSearchParams()
  const [host, setHost] = useState('')
  const [method, setMethod] = useState('')
  const [statusCode, setStatusCode] = useState('')
  const [selectedId, setSelectedId] = useState<number | null>(() => Number(searchParams.get('interaction')) || null)
  const qc = useQueryClient()
  const { pushToast } = useToast()

  const proxySettingsQ = useQuery({ queryKey: ['settings', 'proxy'], queryFn: () => apiGet<{ proxy_enabled: boolean; proxy_outbound?: string }>('/api/settings/proxy') })

  const qs = new URLSearchParams({ limit: '200' })
  if (fixedTaskId) qs.set('task_id', fixedTaskId)
  if (host) qs.set('host', host)
  if (method) qs.set('method', method)
  if (statusCode) qs.set('status_code', statusCode)

  const trafficQ = useQuery({
    queryKey: ['traffic', qs.toString()],
    queryFn: () => apiGet<Page<TrafficSummary>>(`/api/traffic?${qs.toString()}`),
  })

  useEffect(() => {
    const iid = Number(searchParams.get('interaction'))
    if (iid) setSelectedId(iid)
  }, [searchParams])

  const openDetail = (id: number) => {
    setSelectedId(id)
    const next = new URLSearchParams(searchParams)
    next.set('interaction', String(id))
    setSearchParams(next, { replace: true })
  }

  const toggleProxy = () => {
    const nextVal = !(proxySettingsQ.data?.proxy_enabled ?? false)
    apiSend('PUT', '/api/settings/proxy', { proxy_enabled: nextVal })
      .then(() => { void qc.invalidateQueries({ queryKey: ['settings', 'proxy'] }); pushToast({ title: nextVal ? 'Recording proxy enabled' : 'Recording proxy disabled', tone: 'success' }) })
      .catch((err) => pushToast({ title: 'Proxy toggle failed', description: err instanceof Error ? err.message : String(err), tone: 'error' }))
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-card p-3 text-sm" data-testid="traffic-status-strip">
        <div className="flex flex-wrap items-center gap-3">
          <StatusPill status={proxySettingsQ.data?.proxy_enabled ? 'Recording ON' : 'Recording OFF'} />
          <Button size="sm" variant="outline" onClick={toggleProxy}>{proxySettingsQ.data?.proxy_enabled ? 'Disable recording' : 'Enable recording'}</Button>
          <span className="text-xs text-muted-foreground">Upstream: {proxySettingsQ.data?.proxy_outbound || 'none'}</span>
        </div>
        <a href="/api/traffic/ca-cert" className="rounded-md border border-border px-3 py-1.5 text-xs font-medium hover:bg-accent" download>Download CA cert</a>
      </div>

      <div className="flex flex-wrap gap-2 rounded-lg border border-border bg-card p-3">
        <label htmlFor="traffic-host" className="sr-only">Filter by host</label>
        <Input id="traffic-host" className="h-9 w-full sm:flex-1" placeholder="Host filter" value={host} onChange={(e) => setHost(e.target.value)} />
        <label htmlFor="traffic-method" className="sr-only">Filter by HTTP method</label>
        <Select id="traffic-method" className="h-9 flex-1 sm:max-w-40" value={method} onChange={(e) => setMethod(e.target.value)}>
          <option value="">All methods</option>
          {['GET', 'POST', 'PUT', 'DELETE', 'PATCH', 'HEAD', 'OPTIONS'].map((m) => <option key={m} value={m}>{m}</option>)}
        </Select>
        <label htmlFor="traffic-status" className="sr-only">Filter by status code</label>
        <Input id="traffic-status" className="h-9 flex-1 sm:max-w-40" placeholder="Status e.g. 200" value={statusCode} onChange={(e) => setStatusCode(e.target.value)} />
      </div>

      {trafficQ.isLoading ? <LoadingBlock /> : null}
      {trafficQ.error ? <ErrorBanner error={trafficQ.error} onRetry={() => void trafficQ.refetch()} /> : null}
      {trafficQ.data && trafficQ.data.items.length === 0 ? <EmptyState title="No HTTP traffic recorded" description="Enable the recording proxy and run HTTP tools inside an authorized task." /> : null}

      <div className="max-h-[65dvh] overflow-auto rounded-lg border bg-card">
        {(trafficQ.data?.items || []).length > 0 ? (
          <table className="record-table">
            <thead>
              <tr><th>Method</th><th>Host / path</th><th>Status</th><th>Duration</th><th>Time</th></tr>
            </thead>
            <tbody>
              {trafficQ.data!.items.map((t) => (
                <tr key={t.id} onClick={() => openDetail(t.id)} className={`cursor-pointer border-b border-border last:border-0 hover:bg-accent/40 ${selectedId === t.id ? 'bg-accent' : ''}`} data-testid={`traffic-row-${t.id}`}>
                  <td data-label="Method" className="font-mono text-xs font-semibold">{t.method}</td>
                  <td data-label="Host / path" data-wide className="font-mono text-xs"><button type="button" onClick={(e) => { e.stopPropagation(); openDetail(t.id) }}>{t.host}:{t.port}{t.path}</button></td>
                  <td data-label="Status">{t.status_code}</td>
                  <td data-label="Duration" className="text-xs">{t.duration_ms !== undefined && t.duration_ms !== null ? `${Math.round(t.duration_ms)} ms` : '-'}</td>
                  <td data-label="Time" data-wide className="text-xs text-muted-foreground">{fmtTime(t.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : null}
      </div>

      {selectedId ? <TrafficDetailDrawer trafficId={selectedId} onClose={() => { setSelectedId(null); const n = new URLSearchParams(searchParams); n.delete('interaction'); setSearchParams(n, { replace: true }) }} /> : null}
    </div>
  )
}

export function TrafficPage() {
  const { selection, mode, contextKey } = useAssessment()
  const scopeId = mode === 'all' ? undefined : selection
  return (
    <div className="space-y-4" data-testid="traffic-page">
      <PageHeader
        title="Traffic"
        subtitle={mode === 'all' ? 'Review recorded requests and responses across all assessments and standalone traffic.' : mode === 'standalone' ? 'Standalone (unassigned) recorded traffic only' : 'Recorded traffic scoped to the selected assessment'}
      />
      <TrafficPanel key={contextKey} fixedTaskId={scopeId} />
    </div>
  )
}
