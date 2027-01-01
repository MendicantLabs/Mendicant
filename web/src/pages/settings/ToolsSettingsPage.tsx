import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { apiGet, apiSend } from '@/api/client'
import { useToast } from '@/components/Toaster'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Field, Input, Select, Textarea } from '@/components/ui/controls'
import { JsonBlock, LoadingBlock, PageHeader } from '@/components/ui/common'
import { Modal } from '@/components/ui/modal'

interface ArmoryItem {
  id: string
  name: string
  category_id: string
  description?: string
  executables?: string[]
}

interface ParamRow {
  name: string
  flag: string
  positional: boolean
  type: 'string' | 'integer' | 'boolean'
  required: boolean
  description: string
  sample: string
}

interface CustomToolRow {
  id: string
  name: string
  description?: string
  category?: string
  executable?: string
  enabled?: boolean
  input_schema?: Record<string, unknown>
  argv_template?: string[]
}

export function ToolsSettingsPage() {
  const qc = useQueryClient()
  const { pushToast } = useToast()
  const [catFilter, setCatFilter] = useState('')
  const [modalOpen, setModalOpen] = useState(false)
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [category, setCategory] = useState('custom')
  const [executable, setExecutable] = useState('python3')
  const [params, setParams] = useState<ParamRow[]>([])
  const [testTool, setTestTool] = useState<CustomToolRow | null>(null)
  const [testConfirmed, setTestConfirmed] = useState(false)
  const [testSampleJson, setTestSampleJson] = useState('{}')
  const [testOutput, setTestOutput] = useState<unknown | null>(null)

  const catalogQ = useQuery({
    queryKey: ['tools', 'catalog'],
    queryFn: () => apiGet<{ items: ArmoryItem[]; categories: { id: string; name: string }[]; binary_installed: Record<string, boolean> | null; image: string; manifest_version?: string | null; source: string }>('/api/tools/catalog'),
  })
  const customQ = useQuery({ queryKey: ['custom-tools'], queryFn: () => apiGet<{ items: CustomToolRow[] }>('/api/custom-tools?limit=200') })

  const inputSchema = {
    type: 'object',
    properties: Object.fromEntries(params.filter((p) => p.name).map((p) => [p.name, { type: p.type === 'integer' ? 'integer' : p.type, description: p.description }])),
    required: params.filter((p) => p.required && p.name).map((p) => p.name),
  }
  const argvTemplate = [
    ...params.filter((p) => p.name && !p.positional && p.type !== 'boolean').flatMap((p) => [p.flag || `--${p.name}`, `{${p.name}}`]),
    ...params.filter((p) => p.name && p.positional && p.type !== 'boolean').map((p) => `{${p.name}}`),
  ]
  const sampleArgv = [executable, ...argvTemplate.map((tok) => {
    const m = tok.match(/^\{([a-zA-Z0-9_]+)\}$/)
    if (!m) return tok
    const found = params.find((p) => p.name === m[1])
    return found?.sample || `<${m[1]}>`
  })]

  const saveCustom = async () => {
    try {
      await apiSend('POST', '/api/custom-tools', {
        name, description, category, executable, argv_template: argvTemplate, input_schema: inputSchema, timeout_s: 60, enabled: true,
      })
      setModalOpen(false)
      void qc.invalidateQueries({ queryKey: ['custom-tools'] })
      pushToast({ title: 'Custom CLI tool created', tone: 'success' })
    } catch (err) { pushToast({ title: 'Custom tool create failed', description: err instanceof Error ? err.message : String(err), tone: 'error' }) }
  }

  return (
    <div className="space-y-6" data-testid="tools-settings-page">
      <PageHeader title="Tools & Armory catalog" subtitle="Armory binaries, install status, and custom CLI tool definitions" />

      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div><CardTitle>Armory tool catalog</CardTitle><CardDescription>Read-only exact-image capability manifest. Live verification runs only from explicit readiness or Start.</CardDescription></div>
            <Select aria-label="Filter Armory by category" className="h-9 w-52 text-xs" value={catFilter} onChange={(e) => setCatFilter(e.target.value)}>
              <option value="">All categories</option>
              {(catalogQ.data?.categories || []).map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
            </Select>
          </div>
        </CardHeader>
        <CardContent>
          {catalogQ.data ? <p className="mb-3 font-mono text-[11px] text-muted-foreground">{catalogQ.data.image} · manifest {catalogQ.data.manifest_version || 'unavailable'}</p> : null}
          {catalogQ.isLoading ? <LoadingBlock /> : null}
          <div className="grid max-h-96 gap-2 overflow-y-auto sm:grid-cols-2 lg:grid-cols-3">
            {(catalogQ.data?.items || []).filter((t) => !catFilter || t.category_id === catFilter).map((t) => (
              <div key={t.id} className="rounded-md border border-border p-2.5 text-xs">
                <div className="flex items-center justify-between"><span className="font-medium">{t.name}</span><Badge variant="outline">{t.category_id}</Badge></div>
                <p className="mt-1 line-clamp-2 text-muted-foreground">{t.description || ''}</p>
                <p className="mt-1 font-mono text-[11px] text-muted-foreground">
                  {catalogQ.data?.binary_installed ? ((t.executables || []).map((ex) => `${ex}:${catalogQ.data!.binary_installed![ex] ? 'declared' : 'not declared'}`).join(', ')) : 'No manifest matches this exact image'}
                </p>
              </div>
            ))}
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <div className="flex items-center justify-between"><CardTitle>Custom CLI tools</CardTitle><Button size="sm" onClick={() => setModalOpen(true)}>Build custom tool</Button></div>
          <CardDescription>Parameter builder generates input_schema and token-safe argv_template without shell interpolation</CardDescription>
        </CardHeader>
        <CardContent className="space-y-2">
          {(customQ.data?.items || []).length === 0 ? <p className="text-xs text-muted-foreground">No custom tools registered.</p> : null}
          {(customQ.data?.items || []).map((t) => (
            <div key={t.id} className="flex flex-wrap items-center justify-between gap-2 rounded border border-border p-2 text-xs">
              <div><span className="font-mono font-semibold">{t.name}</span> · {t.executable} · <span className="text-muted-foreground">{t.category}</span></div>
              <div className="flex gap-2">
                <Button size="sm" variant="outline" onClick={() => { setTestTool(t); setTestConfirmed(false); setTestSampleJson('{}'); setTestOutput(null) }}>Test in sandbox</Button>
                <Button size="sm" variant="destructive" onClick={() => apiSend('DELETE', `/api/custom-tools/${t.id}`).then(() => void qc.invalidateQueries({ queryKey: ['custom-tools'] }))}>Delete</Button>
              </div>
            </div>
          ))}
        </CardContent>
      </Card>

      <Modal open={modalOpen} onClose={() => setModalOpen(false)} title="Custom CLI tool builder" wide>
        <div className="space-y-3 text-sm">
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Tool name (letters, digits, underscore)" htmlFor="ct-name"><Input id="ct-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="my_scanner" /></Field>
            <Field label="Safety category" htmlFor="ct-cat"><Select id="ct-cat" value={category} onChange={(e) => setCategory(e.target.value)}>{['custom', 'passive', 'active_recon', 'exploit', 'evidence'].map((c) => <option key={c} value={c}>{c}</option>)}</Select></Field>
            <Field label="Executable binary (bare name or approved path)" htmlFor="ct-exe"><Input id="ct-exe" className="font-mono" value={executable} onChange={(e) => setExecutable(e.target.value)} /></Field>
            <Field label="Description" htmlFor="ct-desc"><Input id="ct-desc" value={description} onChange={(e) => setDescription(e.target.value)} /></Field>
          </div>

          <div className="space-y-2">
            <div className="flex items-center justify-between"><p className="text-xs font-semibold">Parameters</p><Button size="sm" variant="outline" onClick={() => setParams([...params, { name: `param${params.length + 1}`, flag: '', positional: false, type: 'string', required: false, description: '', sample: 'sample' }])}>Add parameter</Button></div>
            {params.map((p, i) => (
              <div key={i} className="grid gap-2 rounded border border-border p-2 sm:grid-cols-4">
                <Input aria-label={`Parameter ${i + 1} name`} placeholder="name" value={p.name} onChange={(e) => setParams(params.map((x, j) => j === i ? { ...x, name: e.target.value.replace(/[^A-Za-z0-9_]/g, '') } : x))} />
                <Input aria-label={`Parameter ${i + 1} flag`} placeholder="--flag" value={p.flag} disabled={p.positional} onChange={(e) => setParams(params.map((x, j) => j === i ? { ...x, flag: e.target.value } : x))} />
                <Select aria-label={`Parameter ${i + 1} type`} value={p.type} onChange={(e) => setParams(params.map((x, j) => j === i ? { ...x, type: e.target.value as ParamRow['type'] } : x))}><option value="string">string</option><option value="integer">integer</option><option value="boolean">boolean</option></Select>
                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <label className="flex items-center gap-1"><input type="checkbox" checked={p.positional} onChange={(e) => setParams(params.map((x, j) => j === i ? { ...x, positional: e.target.checked } : x))} />positional</label>
                  <label className="flex items-center gap-1"><input type="checkbox" checked={p.required} onChange={(e) => setParams(params.map((x, j) => j === i ? { ...x, required: e.target.checked } : x))} />required</label>
                  <button type="button" onClick={() => setParams(params.filter((_, j) => j !== i))} className="underline">Remove</button>
                </div>
              </div>
            ))}
          </div>

          <div className="rounded bg-muted p-3 text-xs">
            <p className="font-semibold">Live argv preview (tokens, never shell):</p>
            <pre className="mt-1 font-mono">{JSON.stringify(sampleArgv)}</pre>
            <p className="mt-2 font-semibold">Generated input_schema:</p>
            <pre className="font-mono">{JSON.stringify(inputSchema)}</pre>
          </div>

          <div className="flex justify-end gap-2"><Button variant="outline" onClick={() => setModalOpen(false)}>Cancel</Button><Button disabled={!/^[A-Za-z0-9_]{1,64}$/.test(name) || !description.trim()} onClick={() => void saveCustom()}>Save custom tool</Button></div>
        </div>
      </Modal>

      <Modal open={Boolean(testTool)} onClose={() => setTestTool(null)} title={`Test custom tool ${testTool?.name}`}>
        <div className="space-y-3 text-sm">
          <p className="text-xs text-muted-foreground">Runs through PolicyGate and the configured executor (sandbox container in Docker mode).</p>
          <label htmlFor="ct-sample-json" className="text-xs font-medium">Sample args JSON</label>
          <Textarea id="ct-sample-json" className="font-mono text-xs" value={testSampleJson} onChange={(e) => setTestSampleJson(e.target.value)} />
          <label className="flex items-center gap-2 text-xs"><input type="checkbox" checked={testConfirmed} onChange={(e) => setTestConfirmed(e.target.checked)} className="h-4 w-4" />confirmed: true — authorize test execution</label>
          <Button disabled={!testConfirmed} onClick={() => {
            try {
              const sample_args = JSON.parse(testSampleJson) as Record<string, unknown>
              apiSend('POST', `/api/custom-tools/${testTool!.id}/test`, { confirmed: true, sample_args, dry_run: false }).then(setTestOutput).catch((e) => pushToast({ title: 'Test failed', description: String(e), tone: 'error' }))
            } catch { pushToast({ title: 'Invalid sample JSON', tone: 'error' }) }
          }}>Run test</Button>
          {testOutput ? <JsonBlock value={testOutput} /> : null}
        </div>
      </Modal>
    </div>
  )
}
