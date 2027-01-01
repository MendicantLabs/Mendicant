import { useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { apiGet, fetchArtifactText, type Page } from '@/api/client'
import type { LlmCallItem, ToolExecutionItem } from '@/api/types'
import { fmtNum, fmtTime } from '@/lib/format'
import { Button } from '@/components/ui/button'
import { Input, Select } from '@/components/ui/controls'
import { EmptyState, ErrorBanner, JsonBlock, LoadingBlock, PageHeader, StatusPill } from '@/components/ui/common'

export function ToolExecutionsPage() {
  const [searchParams, setSearchParams] = useSearchParams()
  const [toolName, setToolName] = useState('')
  const [exitStatus, setExitStatus] = useState('')
  const [sourceExitStatus, setSourceExitStatus] = useState('')
  const [recordKind, setRecordKind] = useState('')
  const [blockedOnly, setBlockedOnly] = useState(false)
  const [selectedId, setSelectedId] = useState<string | null>(searchParams.get('id'))

  useEffect(() => {
    const id = searchParams.get('id')
    if (id) setSelectedId(id)
  }, [searchParams])

  const qs = new URLSearchParams({ limit: '200' })
  if (toolName) qs.set('tool_name', toolName)
  if (exitStatus) qs.set('exit_status', exitStatus)
  if (sourceExitStatus) qs.set('source_exit_status', sourceExitStatus)
  if (recordKind) qs.set('record_kind', recordKind)
  if (blockedOnly) qs.set('blocked_by_scope', 'true')

  const listQ = useQuery({
    queryKey: ['tool-executions', toolName, exitStatus, sourceExitStatus, recordKind, blockedOnly],
    queryFn: () => apiGet<Page<ToolExecutionItem>>(`/api/tool-executions?${qs.toString()}`),
  })
  const detailQ = useQuery({
    queryKey: ['tool-executions', 'detail', selectedId],
    queryFn: () => apiGet<ToolExecutionItem & { stdout?: string; stderr?: string; stdout_artifact_id?: string; stderr_artifact_id?: string }>(`/api/tool-executions/${encodeURIComponent(selectedId || '')}`),
    enabled: Boolean(selectedId),
  })
  const [artifactText, setArtifactText] = useState<string | null>(null)
  const [outTab, setOutTab] = useState<'stdout' | 'stderr' | 'exit'>('stdout')

  useEffect(() => {
    setArtifactText(null)
  }, [selectedId, outTab])

  const openDetail = (id: string) => {
    setSelectedId(id)
    setSearchParams({ id }, { replace: true })
  }

  return (
    <div className="space-y-4" data-testid="tool-executions-page">
      <PageHeader title="Tool executions" subtitle="Review the audit log for tool calls, policy blocks, and recorded output." />
      <div className="flex flex-wrap items-center gap-3 rounded-lg border bg-card p-4 [&>input]:w-full [&>select]:w-full sm:[&>input]:w-auto sm:[&>select]:w-auto sm:[&>select]:text-[13px]">
        <label htmlFor="te-name" className="sr-only">Filter by tool name</label>
        <Input id="te-name" className="h-9 w-48" placeholder="Tool name" value={toolName} onChange={(e) => setToolName(e.target.value)} />
        <label htmlFor="te-exit" className="sr-only">Filter by exit status</label>
        <Select id="te-exit" className="h-9 w-40" value={exitStatus} onChange={(e) => setExitStatus(e.target.value)}>
          <option value="">All exit statuses</option>
          {['success', 'error', 'timeout', 'blocked', 'rejected', 'interrupted'].map((s) => <option key={s} value={s}>{s}</option>)}
        </Select>
        <label htmlFor="te-source-exit" className="sr-only">Filter by source execution status</label>
        <Select id="te-source-exit" className="h-9 w-44" value={sourceExitStatus} onChange={(e) => setSourceExitStatus(e.target.value)}>
          <option value="">All source outcomes</option>
          {['success', 'error', 'timeout', 'blocked', 'rejected', 'interrupted'].map((s) => <option key={s} value={s}>{s}</option>)}
        </Select>
        <label htmlFor="te-record-kind" className="sr-only">Filter by record kind</label>
        <Select id="te-record-kind" className="h-9 w-36" value={recordKind} onChange={(e) => setRecordKind(e.target.value)}>
          <option value="">Executions + retrievals</option>
          <option value="execution">Executions</option>
          <option value="retrieval">Retrievals</option>
        </Select>
        <label className="flex items-center gap-2 text-xs">
          <input type="checkbox" checked={blockedOnly} onChange={(e) => setBlockedOnly(e.target.checked)} className="h-4 w-4" />
          Only blocked by scope
        </label>
      </div>

      {listQ.isLoading ? <LoadingBlock /> : null}
      {listQ.error ? <ErrorBanner error={listQ.error} onRetry={() => void listQ.refetch()} /> : null}
      {listQ.data && listQ.data.items.length === 0 ? <EmptyState title="No tool executions match filters" /> : null}

      {listQ.data && listQ.data.items.length > 0 ? (
        <div className="max-h-[65dvh] overflow-auto rounded-lg border bg-card">
          <table className="record-table">
            <thead>
              <tr><th>Tool</th><th>Exit status</th><th>Target summary</th><th>Duration</th><th>Created</th></tr>
            </thead>
            <tbody>
              {listQ.data.items.map((t) => (
                <tr key={t.id} onClick={() => openDetail(t.id)} className="cursor-pointer border-b border-border last:border-0 hover:bg-accent/40" data-testid={`tool-exec-row-${t.id}`}>
                  <td data-label="Tool" className="font-mono text-xs font-medium"><button type="button" onClick={(e) => { e.stopPropagation(); openDetail(t.id) }}>{t.tool_name}</button></td>
                  <td data-label="Exit status" className="text-xs">
                    {t.record_kind === 'retrieval' ? (
                      <div className="space-y-1">
                        <StatusPill status={t.retrieval_status || t.exit_status} />
                        <span className="block text-[11px] text-muted-foreground">Artifact retrieval</span>
                        {t.source_exit_status ? <span className="block text-[11px]">Source: <StatusPill status={t.source_exit_status} /></span> : <span className="block text-[11px] text-muted-foreground">Source not recorded</span>}
                      </div>
                    ) : <StatusPill status={t.exit_status} />}
                    {t.blocked_by_scope ? <span className="ml-2 rounded bg-red-700 px-2 py-0.5 text-[11px] font-bold text-white">BLOCKED BY SCOPE</span> : null}
                  </td>
                  <td data-label="Target summary" data-wide className="max-w-md lg:truncate  font-mono text-xs">{t.target_summary || t.args_display || '-'}</td>
                  <td data-label="Duration" className="text-xs">{Math.round(t.duration_ms || 0)} ms</td>
                  <td data-label="Created" data-wide className="text-xs text-muted-foreground">{fmtTime(t.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}

      {selectedId ? (
        <div className="space-y-3 rounded-lg border border-border bg-card p-4" data-testid="tool-exec-drawer">
          <div className="flex items-center justify-between">
            <h2 className="text-base font-semibold">Execution detail</h2>
            <Button size="sm" variant="ghost" onClick={() => { setSelectedId(null); setSearchParams({}, { replace: true }) }}>Close</Button>
          </div>
          {detailQ.isLoading ? <LoadingBlock rows={2} /> : null}
          {detailQ.data ? (
            <>
              {detailQ.data.blocked_by_scope ? <p className="rounded bg-red-700 px-2 py-1 text-xs font-bold text-white inline-block">BLOCKED BY SCOPE</p> : null}
              <div className="flex flex-wrap items-center gap-2 text-xs">
                {detailQ.data.record_kind === 'retrieval' ? <span>Retrieval: <StatusPill status={detailQ.data.retrieval_status || detailQ.data.exit_status} /></span> : <span>Execution: <StatusPill status={detailQ.data.exit_status} /></span>}
                <span>Exit code: <code>{detailQ.data.exit_code ?? 'not recorded'}</code></span>
                <span>Timed out: <code>{detailQ.data.timed_out ? 'true' : 'false'}</code></span>
              </div>
              {detailQ.data.record_kind === 'retrieval' ? (
                <div className="rounded border border-border p-2 text-xs" data-testid="source-execution-outcome">
                  <p className="font-semibold">Source execution outcome</p>
                  {detailQ.data.source_tool_execution_id ? <a className="underline" href={`/tool-executions?id=${encodeURIComponent(detailQ.data.source_tool_execution_id)}`}>{detailQ.data.source_tool_execution_id}</a> : <p>Not recorded</p>}
                  <p>Status: {detailQ.data.source_exit_status || 'not recorded'} · Exit code: {detailQ.data.source_exit_code ?? 'not recorded'} · Timed out: {detailQ.data.source_timed_out === null || detailQ.data.source_timed_out === undefined ? 'not recorded' : String(detailQ.data.source_timed_out)} · Blocked by scope: {detailQ.data.source_blocked_by_scope === null || detailQ.data.source_blocked_by_scope === undefined ? 'not recorded' : String(detailQ.data.source_blocked_by_scope)}</p>
                </div>
              ) : null}
              {detailQ.data.diagnostics && Object.keys(detailQ.data.diagnostics).length > 0 ? <JsonBlock value={detailQ.data.diagnostics} /> : null}
              <p className="text-xs text-muted-foreground">ID: <code className="font-mono">{detailQ.data.id}</code> · Approval: {detailQ.data.approval_id || 'No approval required by policy'}</p>
              <h3 className="text-xs font-semibold">Arguments</h3>
              <JsonBlock value={detailQ.data.args || detailQ.data.args_display || {}} />
              <div className="flex gap-2" role="tablist" aria-label="Output streams">
                {(['stdout', 'stderr', 'exit'] as const).map((k) => (
                  <Button key={k} size="sm" variant={outTab === k ? 'default' : 'outline'} role="tab" aria-selected={outTab === k} onClick={() => setOutTab(k)}>{k}</Button>
                ))}
              </div>
              <Button
                size="sm"
                variant="secondary"
                disabled={!detailQ.data.artifact_id}
                onClick={() => {
                  const aid = detailQ.data?.artifact_id
                  if (aid) fetchArtifactText(aid).then(setArtifactText).catch((e) => setArtifactText(String(e)))
                }}
              >
                {outTab === 'exit' ? 'Load output / exit artifact' : `Load ${outTab} artifact`}
              </Button>
              {artifactText !== null ? <div><p className="mb-1 text-xs text-muted-foreground">Artifact retrieval succeeded. The source execution outcome is unchanged.</p><pre className="max-h-80 overflow-auto rounded bg-muted p-3 font-mono text-xs whitespace-pre-wrap">{artifactText}</pre></div> : null}
            </>
          ) : null}
        </div>
      ) : null}
    </div>
  )
}

export function LlmRecordingsPage() {
  const [role, setRole] = useState('')
  const [status, setStatus] = useState('')
  const [model, setModel] = useState('')
  const [selectedId, setSelectedId] = useState<string | null>(null)

  const qs = new URLSearchParams({ limit: '200' })
  if (role) qs.set('role', role)
  if (status) qs.set('status', status)
  if (model) qs.set('model', model)

  const listQ = useQuery({
    queryKey: ['llm-calls', role, status, model],
    queryFn: () => apiGet<Page<LlmCallItem>>(`/api/llm-calls?${qs.toString()}`),
  })
  const detailQ = useQuery({
    queryKey: ['llm-calls', 'detail', selectedId],
    queryFn: () => apiGet<LlmCallItem & { request?: { messages?: { role: string; content?: unknown }[]; tools?: unknown[] } }>(`/api/llm-calls/${encodeURIComponent(selectedId || '')}`),
    enabled: Boolean(selectedId),
  })

  return (
    <div className="space-y-4" data-testid="llm-recordings-page">
      <PageHeader title="LLM recordings" subtitle="Inspect recorded conversations, token usage, latency, and cost." />
      <div className="grid gap-3 rounded-lg border bg-card p-4 sm:grid-cols-3 [&>input]:w-full [&>select]:w-full">
        <label htmlFor="lc-role" className="sr-only">Filter by role</label>
        <Input id="lc-role" className="h-9 w-40" placeholder="Role e.g. planner" value={role} onChange={(e) => setRole(e.target.value)} />
        <label htmlFor="lc-status" className="sr-only">Filter by call status</label>
        <Select id="lc-status" className="h-9 w-36" value={status} onChange={(e) => setStatus(e.target.value)}>
          <option value="">All statuses</option>
          <option value="completed">completed</option>
          <option value="failed">failed</option>
          <option value="running">running</option>
        </Select>
        <label htmlFor="lc-model" className="sr-only">Filter by model</label>
        <Input id="lc-model" className="h-9 w-48" placeholder="Model name contains..." value={model} onChange={(e) => setModel(e.target.value)} />
      </div>

      {listQ.isLoading ? <LoadingBlock /> : null}
      {listQ.data && listQ.data.items.length === 0 ? <EmptyState title="No LLM call recordings yet" description="Run a chat turn, task, or retest to record model calls." /> : null}

      {listQ.data && listQ.data.items.length > 0 ? (
        <div className="max-h-[65dvh] overflow-auto rounded-lg border bg-card">
          <table className="record-table">
            <thead>
              <tr><th>Created</th><th>Role</th><th>Model</th><th>Status</th><th>Tokens (in/out/cache)</th><th>Cost</th><th>Latency</th></tr>
            </thead>
            <tbody>
              {listQ.data.items.map((c) => (
                <tr key={c.id} onClick={() => setSelectedId(c.id)} className="cursor-pointer border-b border-border last:border-0 hover:bg-accent/40">
                  <td data-label="Created" data-wide className="text-xs text-muted-foreground">{fmtTime(c.created_at)}</td>
                  <td data-label="Role"><span className="rounded bg-secondary px-2 py-0.5 text-xs font-medium">{c.role}</span></td>
                  <td data-label="Model" className="font-mono text-xs"><button type="button" onClick={(e) => { e.stopPropagation(); setSelectedId(c.id) }}>{c.model || '-'}</button></td>
                  <td data-label="Status"><StatusPill status={c.status} /></td>
                  <td data-label="Tokens (in/out/cache)" data-wide className="font-mono text-xs">{fmtNum(c.input_tokens)}/{fmtNum(c.output_tokens)}/{fmtNum(c.cache_read_tokens)}</td>
                  <td data-label="Cost" className="font-mono text-xs">{c.cost_usd !== null && c.cost_usd !== undefined ? `$${c.cost_usd.toFixed(4)}` : '-'}</td>
                  <td data-label="Latency" className="text-xs">{c.latency_ms ? `${c.latency_ms} ms` : '-'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}

      {selectedId ? (
        <div className="space-y-3 rounded-lg border border-border bg-card p-4" data-testid="llm-call-inspector">
          <div className="flex items-center justify-between">
            <h2 className="text-base font-semibold">Conversation inspector</h2>
            <Button size="sm" variant="ghost" onClick={() => setSelectedId(null)}>Close</Button>
          </div>
          {detailQ.isLoading ? <LoadingBlock rows={2} /> : null}
          {detailQ.data ? (
            <>
              <p className="text-xs text-muted-foreground">{detailQ.data.role} · {detailQ.data.model} · {detailQ.data.latency_ms || 0} ms</p>
              {detailQ.data.request?.tools ? (
                <details className="rounded border border-border p-2 text-xs">
                  <summary className="cursor-pointer font-medium">Tool definitions ({detailQ.data.request.tools.length})</summary>
                  <JsonBlock value={detailQ.data.request.tools} />
                </details>
              ) : null}
              <div className="space-y-2">
                {(detailQ.data.request?.messages || []).map((m, idx) => (
                  <div key={idx} className="rounded border border-border p-2 text-xs">
                    <p className="mb-1 font-semibold uppercase text-muted-foreground">{m.role}</p>
                    <pre className="max-h-48 overflow-auto whitespace-pre-wrap font-mono">{typeof m.content === 'string' ? m.content : JSON.stringify(m.content, null, 2)}</pre>
                  </div>
                ))}
              </div>
              <h3 className="text-xs font-semibold">Response and tool calls</h3>
              <JsonBlock value={{ response: detailQ.data.response, tool_calls: detailQ.data.tool_calls }} />
            </>
          ) : null}
        </div>
      ) : null}
    </div>
  )
}
