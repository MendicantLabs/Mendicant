import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { apiGet, apiSend, type Page } from '@/api/client'
import { useToast } from '@/components/Toaster'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Field, Input, Select } from '@/components/ui/controls'
import { EmptyState, ErrorBanner, JsonBlock, LoadingBlock, PageHeader, StatusPill } from '@/components/ui/common'
import { Modal } from '@/components/ui/modal'

interface McpServerRow {
  id: string
  name: string
  transport: string
  command?: string | null
  args?: string[]
  url?: string | null
  enabled: boolean
  trust?: string
  last_status?: string
  last_error?: string | null
  tool_count: number
  tools_cache?: unknown[]
  timeout_s?: number
}

interface KvRow { key: string; value: string; secret: boolean }

export function McpSettingsPage() {
  const qc = useQueryClient()
  const { pushToast } = useToast()
  const [modalOpen, setModalOpen] = useState(false)
  const [editId, setEditId] = useState<string | null>(null)
  const [name, setName] = useState('')
  const [transport, setTransport] = useState<'stdio' | 'http'>('stdio')
  const [command, setCommand] = useState('')
  const [args, setArgs] = useState<string[]>([])
  const [argDraft, setArgDraft] = useState('')
  const [envRows, setEnvRows] = useState<KvRow[]>([])
  const [url, setUrl] = useState('')
  const [trust, setTrust] = useState('unreviewed')
  const [enabled, setEnabled] = useState(true)
  const [toolsModal, setToolsModal] = useState<unknown | null>(null)

  const listQ = useQuery({ queryKey: ['mcp-servers'], queryFn: () => apiGet<Page<McpServerRow>>('/api/mcp-servers?limit=200') })

  const openForm = (row?: McpServerRow) => {
    setEditId(row?.id || null)
    setName(row?.name || '')
    setTransport(row?.transport === 'http' ? 'http' : 'stdio')
    setCommand(row?.command || '')
    setArgs(row?.args || [])
    const maskedEnv = row ? ((row as unknown as { env?: Record<string, string> }).env || {}) : {}
    setEnvRows(Object.entries(maskedEnv).map(([k, v]) => ({ key: k, value: String(v), secret: false })))
    setUrl(row?.url || '')
    setTrust(row?.trust || 'unreviewed')
    setEnabled(row?.enabled ?? true)
    setModalOpen(true)
  }

  const save = async () => {
    const envObj: Record<string, string> = {}
    for (const r of envRows) if (r.key.trim()) envObj[r.key.trim()] = r.value
    const body: Record<string, unknown> = { name, transport, enabled, trust, args, env: envObj }
    if (transport === 'stdio') body.command = command; else body.url = url
    try {
      await apiSend(editId ? 'PATCH' : 'POST', editId ? `/api/mcp-servers/${editId}` : '/api/mcp-servers', body)
      setModalOpen(false)
      void qc.invalidateQueries({ queryKey: ['mcp-servers'] })
      pushToast({ title: 'MCP server saved', tone: 'success' })
    } catch (err) { pushToast({ title: 'MCP save failed', description: err instanceof Error ? err.message : String(err), tone: 'error' }) }
  }

  return (
    <div className="space-y-4" data-testid="mcp-settings-page">
      <PageHeader
        title="MCP servers"
        subtitle="Stdio and Streamable HTTP MCP servers with tool discovery and trust"
        actions={
          <>
            <Button variant="outline" onClick={() => apiSend('POST', '/api/mcp-servers/reload', {}).then((res) => { void qc.invalidateQueries({ queryKey: ['mcp-servers'] }); pushToast({ title: 'Reloaded MCP servers', description: JSON.stringify(res).slice(0, 160), tone: 'success' }) }).catch((e) => pushToast({ title: 'Reload failed', description: String(e), tone: 'error' }))}>Reload MCP servers</Button>
            <Button onClick={() => openForm()}>Add MCP server</Button>
          </>
        }
      />

      {listQ.isLoading ? <LoadingBlock /> : null}
      {listQ.error ? <ErrorBanner error={listQ.error} onRetry={() => void listQ.refetch()} /> : null}
      {listQ.data && listQ.data.items.length === 0 ? <EmptyState title="No MCP servers configured" description="Add a stdio or Streamable HTTP MCP server to extend agent tools." /> : null}

      {listQ.data && listQ.data.items.length > 0 ? (
        <div className="overflow-x-auto rounded-lg border border-border bg-card">
          <table className="w-full text-left text-sm">
            <thead className="border-b border-border bg-muted/50 text-xs text-muted-foreground"><tr><th className="px-3 py-2">Name</th><th className="px-3 py-2">Transport</th><th className="px-3 py-2">Command / URL</th><th className="px-3 py-2">Enabled</th><th className="px-3 py-2">Status</th><th className="px-3 py-2">Tools</th><th className="px-3 py-2">Actions</th></tr></thead>
            <tbody>
              {listQ.data.items.map((s) => (
                <tr key={s.id} className="border-b border-border last:border-0">
                  <td className="px-3 py-2 font-medium">{s.name}</td>
                  <td className="px-3 py-2"><Badge variant="outline">{s.transport}</Badge></td>
                  <td className="max-w-xs truncate px-3 py-2 font-mono text-xs">{s.transport === 'stdio' ? `${s.command || ''} ${(s.args || []).join(' ')}` : s.url}</td>
                  <td className="px-3 py-2"><input type="checkbox" aria-label={`Enable ${s.name}`} checked={s.enabled} onChange={(e) => apiSend('PATCH', `/api/mcp-servers/${s.id}`, { enabled: e.target.checked }).then(() => void qc.invalidateQueries({ queryKey: ['mcp-servers'] }))} className="h-4 w-4" /></td>
                  <td className="px-3 py-2" title={s.last_error || undefined}><StatusPill status={s.last_status || 'stopped'} /></td>
                  <td className="px-3 py-2 text-xs">{s.tool_count}</td>
                  <td className="px-3 py-2"><div className="flex flex-wrap gap-1">
                    <Button size="sm" variant="outline" onClick={() => apiSend('POST', `/api/mcp-servers/${s.id}/test`, {}).then(setToolsModal).catch((e) => pushToast({ title: 'MCP test failed', description: String(e), tone: 'error' }))}>Test &amp; list tools</Button>
                    <Button size="sm" variant="ghost" onClick={() => apiSend('POST', `/api/mcp-servers/${s.id}/restart`, {}).then(() => { void qc.invalidateQueries({ queryKey: ['mcp-servers'] }); pushToast({ title: 'MCP restart requested', tone: 'success' }) })}>Restart</Button>
                    <Button size="sm" variant="ghost" onClick={() => openForm(s)}>Edit</Button>
                    <Button size="sm" variant="destructive" onClick={() => apiSend('DELETE', `/api/mcp-servers/${s.id}`).then(() => void qc.invalidateQueries({ queryKey: ['mcp-servers'] }))}>Delete</Button>
                  </div></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}

      <Modal open={modalOpen} onClose={() => setModalOpen(false)} title={editId ? 'Edit MCP server' : 'Add MCP server'} wide>
        <div className="space-y-3 text-sm">
          <Field label="Server name" htmlFor="mcp-name" required><Input id="mcp-name" value={name} onChange={(e) => setName(e.target.value)} /></Field>
          <fieldset className="flex gap-4"><legend className="text-xs font-medium">Transport</legend>
            {(['stdio', 'http'] as const).map((t) => <label key={t} className="flex items-center gap-1 text-xs"><input type="radio" name="mcp-transport" checked={transport === t} onChange={() => setTransport(t)} />{t}</label>)}
          </fieldset>
          {transport === 'stdio' ? (
            <>
              <Field label="Command (executable only, no shell string)" htmlFor="mcp-cmd"><Input id="mcp-cmd" className="font-mono" value={command} onChange={(e) => setCommand(e.target.value)} placeholder="/usr/bin/mcp-server" /></Field>
              <div className="space-y-1">
                <p className="text-xs font-medium">Arguments (each argument is a separate token)</p>
                {args.map((a, i) => (
                  <div key={`${a}-${i}`} className="flex items-center gap-2"><code className="flex-1 rounded bg-muted px-2 py-1 font-mono text-xs">{a}</code><Button size="sm" variant="ghost" aria-label={`Remove argument ${i + 1}`} onClick={() => setArgs(args.filter((_, j) => j !== i))}>Remove</Button></div>
                ))}
                <div className="flex gap-2"><Input aria-label="New MCP argument" value={argDraft} onChange={(e) => setArgDraft(e.target.value)} /><Button variant="outline" onClick={() => { if (argDraft) setArgs([...args, argDraft]); setArgDraft('') }}>Add argument</Button></div>
              </div>
            </>
          ) : (
            <Field label="URL" htmlFor="mcp-url"><Input id="mcp-url" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="http://127.0.0.1:9000/mcp" /></Field>
          )}
          <div className="space-y-1.5">
            <p className="text-xs font-medium">Environment key-value pairs</p>
            {envRows.map((r, idx) => (
              <div key={idx} className="flex flex-wrap items-center gap-2">
                <Input aria-label={`Env key ${idx + 1}`} className="h-8 w-32 text-xs" value={r.key} onChange={(e) => setEnvRows(envRows.map((x, i) => i === idx ? { ...x, key: e.target.value } : x))} placeholder="KEY" />
                <Input aria-label={`Env value ${idx + 1}`} className="h-8 flex-1 font-mono text-xs" value={r.value} onChange={(e) => setEnvRows(envRows.map((x, i) => i === idx ? { ...x, value: e.target.value } : x))} placeholder="value" />
                <label className="flex items-center gap-1 text-xs"><input type="checkbox" checked={r.secret} onChange={(e) => setEnvRows(envRows.map((x, i) => i === idx ? { ...x, secret: e.target.checked } : x))} />secret</label>
              </div>
            ))}
            <Button size="sm" variant="ghost" onClick={() => setEnvRows([...envRows, { key: '', value: '', secret: false }])}>Add env row</Button>
          </div>
          <Field label="Trust label" htmlFor="mcp-trust"><Select id="mcp-trust" value={trust} onChange={(e) => setTrust(e.target.value)}><option value="unreviewed">unreviewed</option><option value="reviewed">reviewed</option><option value="quarantined">quarantined</option></Select></Field>
          <div className="flex justify-end gap-2"><Button variant="outline" onClick={() => setModalOpen(false)}>Cancel</Button><Button disabled={!name || (transport === 'stdio' ? !command : !url)} onClick={() => void save()}>Save</Button></div>
        </div>
      </Modal>

      <Modal open={toolsModal !== null} onClose={() => setToolsModal(null)} title="Discovered MCP tools" wide>
        <JsonBlock value={toolsModal} />
      </Modal>
    </div>
  )
}
