import { useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { CheckCircle2, AlertTriangle } from 'lucide-react'
import { apiGet, apiSend, type Page } from '@/api/client'
import type {
  LlmCapabilitiesResult,
  LlmModelDiscoveryResult,
  LlmProfile,
  LlmTestResult,
} from '@/api/types'
import { useToast } from '@/components/Toaster'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Field, Input, Select, Textarea } from '@/components/ui/controls'
import { ErrorBanner, LoadingBlock, PageHeader } from '@/components/ui/common'
import { Modal } from '@/components/ui/modal'

const PROTOCOL_OPTIONS = [
  { value: 'openai_chat', label: 'OpenAI Chat Completions' },
  { value: 'openai_responses', label: 'OpenAI Responses API' },
  { value: 'openai_completions', label: 'OpenAI Legacy Text Completions' },
  { value: 'anthropic_messages', label: 'Anthropic Messages' },
  { value: 'ollama_native', label: 'Ollama Native Chat' },
] as const

const PROTOCOL_LABEL_MAP: Record<string, string> = {
  ...Object.fromEntries(PROTOCOL_OPTIONS.map((p) => [p.value, p.label])),
  openai: 'OpenAI Chat Completions',
  openai_compatible: 'OpenAI Chat Completions',
  anthropic: 'Anthropic Messages',
}

// Vendor-neutral provider presets. They only pre-fill defaults and never lock protocol choice.
const PROVIDER_PRESETS = [
  { label: 'Custom OpenAI-compatible Chat', provider: 'custom', protocol: 'openai_chat', base_url: '', context_window_k: '' },
  { label: 'OpenAI Chat Completions', provider: 'openai', protocol: 'openai_chat', base_url: 'https://api.openai.com/v1', context_window_k: '' },
  { label: 'OpenAI Responses API', provider: 'openai', protocol: 'openai_responses', base_url: 'https://api.openai.com/v1', context_window_k: '' },
  { label: 'Legacy Text Completions endpoint', provider: 'custom', protocol: 'openai_completions', base_url: '', context_window_k: '' },
  { label: 'Anthropic Messages', provider: 'anthropic', protocol: 'anthropic_messages', base_url: 'https://api.anthropic.com', context_window_k: '' },
  { label: 'Ollama Native local', provider: 'ollama', protocol: 'ollama_native', base_url: 'http://host.docker.internal:11434', context_window_k: '' },
]

interface ProfileFormState {
  name: string
  base_url: string
  model: string
  api_key: string
  api_key_env: string
  auth_method: string
  protocol: string
  provider: string
  max_tokens: string
  temperature: string
  context_window_k: string
  max_concurrent: string
  timeout_s: string
  reasoning_effort: string
  reasoning_budget_tokens: string
  extra_params: string
  enabled: boolean
}

function emptyForm(): ProfileFormState {
  return {
    name: '',
    base_url: '',
    model: '',
    api_key: '',
    api_key_env: '',
    auth_method: 'none',
    protocol: 'openai_chat',
    provider: 'custom',
    max_tokens: '',
    temperature: '',
    context_window_k: '',
    max_concurrent: '',
    timeout_s: '300',
    reasoning_effort: '',
    reasoning_budget_tokens: '',
    extra_params: '{}',
    enabled: true,
  }
}

function optionalNumber(raw: string): number | null {
  const trimmed = raw.trim()
  return trimmed === '' ? null : Number(trimmed)
}

function parseExtra(raw: string): Record<string, unknown> {
  try {
    const value = JSON.parse(raw.trim() || '{}')
    if (value && typeof value === 'object' && !Array.isArray(value)) return value
  } catch { /* Report the same validation error for all invalid input. */ }
  throw new Error('Extra parameters must be a valid JSON object')
}

export function LlmSettingsPage() {
  const qc = useQueryClient()
  const { pushToast } = useToast()
  const [modalOpen, setModalOpen] = useState(false)
  const [editingId, setEditingId] = useState<string | null>(null)
  const [editingHasStoredKey, setEditingHasStoredKey] = useState(false)
  const [form, updateForm] = useState<ProfileFormState>(emptyForm())
  const [showKey, setShowKey] = useState(false)
  const [formError, setFormError] = useState<string | null>(null)
  const [testResult, setTestResult] = useState<LlmTestResult | null>(null)
  const [capResult, setCapResult] = useState<LlmCapabilitiesResult | null>(null)
  const [discResult, setDiscResult] = useState<LlmModelDiscoveryResult | null>(null)
  const [testing, setTesting] = useState(false)
  const [capTesting, setCapTesting] = useState(false)
  const [discLoading, setDiscLoading] = useState(false)
  const [defaultProf, setDefaultProf] = useState('')
  const [plannerProf, setPlannerProf] = useState('')
  const [workerProf, setWorkerProf] = useState('')
  const [cardDiscovery, setCardDiscovery] = useState<Record<string, LlmModelDiscoveryResult>>({})
  const [cardBusy, setCardBusy] = useState<Record<string, string | null>>({})

  const profilesQ = useQuery({ queryKey: ['llm-profiles'], queryFn: () => apiGet<Page<LlmProfile>>('/api/llm-profiles?limit=200') })

  const items = profilesQ.data?.items || []

  const setModalReset = () => {
    setTestResult(null)
    setCapResult(null)
    setDiscResult(null)
    setFormError(null)
  }

  const revision = useRef(0)
  const setForm = (next: ProfileFormState) => {
    revision.current++
    setModalReset()
    updateForm(next)
  }

  const buildEditorProbeBody = (): Record<string, unknown> => {
    const body: Record<string, unknown> = {
      name: form.name.trim() || 'unsaved',
      provider: form.provider.trim() || 'custom',
      protocol: form.protocol,
      model: form.model.trim(),
      base_url: form.base_url.trim(),
      auth_method: form.auth_method,
      max_tokens: optionalNumber(form.max_tokens),
      context_window_k: optionalNumber(form.context_window_k),
      temperature: optionalNumber(form.temperature),
      timeout_s: Number(form.timeout_s) || 300,
      reasoning_effort: form.reasoning_effort || null,
      reasoning_budget_tokens: optionalNumber(form.reasoning_budget_tokens),
    }
    if (editingId) body.profile_id = editingId
    body.extra_params = parseExtra(form.extra_params)
    if (form.auth_method === 'api_key' && form.api_key) body.api_key = form.api_key
    if (form.auth_method === 'env' && form.api_key_env.trim()) body.api_key_env = form.api_key_env.trim()
    if (form.auth_method !== 'env') body.api_key_env = null
    return body
  }

  const saveMutation = useMutation({
    mutationFn: async () => {
      const extra = parseExtra(form.extra_params)
      const body: Record<string, unknown> = {
        name: form.name.trim(),
        provider: form.provider.trim() || 'custom',
        protocol: form.protocol,
        model: form.model.trim(),
        base_url: form.base_url.trim(),
        max_tokens: optionalNumber(form.max_tokens),
        context_window_k: optionalNumber(form.context_window_k),
        temperature: optionalNumber(form.temperature),
        max_concurrent: form.max_concurrent.trim() === '' ? 0 : Number(form.max_concurrent),
        timeout_s: Number(form.timeout_s) || 300,
        reasoning_effort: form.reasoning_effort || null,
        reasoning_budget_tokens: optionalNumber(form.reasoning_budget_tokens),
        extra_params: extra,
        enabled: form.enabled,
        auth_method: form.auth_method,
      }
      if (form.auth_method === 'api_key') {
        if (form.api_key) body.api_key = form.api_key
        body.api_key_env = null
      } else if (form.auth_method === 'env') {
        body.api_key_env = form.api_key_env.trim() || null
      } else {
        body.api_key_env = null
      }
      return editingId
        ? apiSend('PATCH', `/api/llm-profiles/${encodeURIComponent(editingId)}`, body)
        : apiSend('POST', '/api/llm-profiles', body)
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['llm-profiles'] })
      setModalOpen(false)
      setModalReset()
      pushToast({ title: 'LLM profile saved', tone: 'success' })
    },
    onError: (err) => setFormError(err instanceof Error ? err.message : String(err)),
  })

  const openAdd = () => {
    setEditingId(null)
    setShowKey(false)
    setEditingHasStoredKey(false)
    setForm(emptyForm())
    setModalReset()
    setModalOpen(true)
  }

  const openEdit = (p: LlmProfile) => {
    setEditingId(p.id)
    setShowKey(false)
    setEditingHasStoredKey(Boolean(p.has_api_key))
    const rawProto = p.protocol || 'openai_chat'
    const canonicalProto = rawProto === 'openai' || rawProto === 'openai_compatible' ? 'openai_chat' : rawProto === 'anthropic' ? 'anthropic_messages' : rawProto
    setForm({
      name: p.name,
      base_url: p.base_url || '',
      model: p.model || '',
      api_key: '',
      api_key_env: p.api_key_env || '',
      auth_method: p.auth_method || (p.api_key_env ? 'env' : p.has_api_key ? 'api_key' : 'none'),
      protocol: canonicalProto,
      provider: p.provider || 'custom',
      max_tokens: p.max_tokens != null ? String(p.max_tokens) : '',
      temperature: p.temperature != null ? String(p.temperature) : '',
      context_window_k: p.context_window_k != null ? String(p.context_window_k) : '',
      max_concurrent: p.max_concurrent != null && p.max_concurrent !== 0 ? String(p.max_concurrent) : '',
      timeout_s: p.timeout_s != null ? String(p.timeout_s) : '300',
      reasoning_effort: p.reasoning_effort || '',
      reasoning_budget_tokens: p.reasoning_budget_tokens != null ? String(p.reasoning_budget_tokens) : '',
      extra_params: JSON.stringify(p.extra_params || {}, null, 2),
      enabled: p.enabled !== false,
    })
    setModalReset()
    setModalOpen(true)
  }

  const runModalConnectionTest = async () => {
    const requestRevision = revision.current
    setTesting(true)
    setTestResult(null)
    try {
      const res = await apiSend<LlmTestResult>('POST', '/api/llm-profiles/test', buildEditorProbeBody())
      if (revision.current !== requestRevision) return
      setTestResult(res)
    } catch (err) {
      if (revision.current !== requestRevision) return
      const msg = err instanceof Error ? err.message : String(err)
      setTestResult({ ok: false, error_redacted: msg })
    } finally {
      setTesting(false)
    }
  }

  const runModalCapabilitiesTest = async () => {
    const requestRevision = revision.current
    setCapTesting(true)
    setCapResult(null)
    try {
      const res = await apiSend<LlmCapabilitiesResult>('POST', '/api/llm-profiles/capabilities', buildEditorProbeBody())
      if (revision.current !== requestRevision) return
      setCapResult(res)
    } catch (err) {
      if (revision.current !== requestRevision) return
      pushToast({ title: 'Capability test failed', description: err instanceof Error ? err.message : String(err), tone: 'error' })
    } finally {
      setCapTesting(false)
    }
  }

  const runModalDiscovery = async () => {
    const requestRevision = revision.current
    setDiscLoading(true)
    setDiscResult(null)
    try {
      const res = await apiSend<LlmModelDiscoveryResult>('POST', '/api/llm-profiles/models', buildEditorProbeBody())
      if (revision.current !== requestRevision) return
      setDiscResult(res)
    } catch (err) {
      if (revision.current !== requestRevision) return
      setDiscResult({
        ok: false,
        models: [],
        count: 0,
        checked_at: new Date().toISOString(),
        error_redacted: err instanceof Error ? err.message : String(err),
      })
    } finally {
      setDiscLoading(false)
    }
  }

  const runCardTest = async (p: LlmProfile) => {
    setCardBusy((m) => ({ ...m, [p.id]: 'test' }))
    try {
      const res = await apiSend<LlmTestResult>('POST', `/api/llm-profiles/${encodeURIComponent(p.id)}/test`, {})
      pushToast({
        title: res.ok ? `Connected in ${res.latency_ms} ms` : 'Connection failed',
        description: res.error_redacted || (res.tool_calling_ok ? 'Tool calling verified' : res.warning || ''),
        tone: res.ok ? 'success' : 'error',
      })
    } catch (err) {
      pushToast({ title: 'Test failed', description: err instanceof Error ? err.message : String(err), tone: 'error' })
    } finally {
      setCardBusy((m) => ({ ...m, [p.id]: null }))
    }
  }

  const runCardRefreshModels = async (p: LlmProfile) => {
    setCardBusy((m) => ({ ...m, [p.id]: 'models' }))
    try {
      const res = await apiSend<LlmModelDiscoveryResult>('POST', `/api/llm-profiles/${encodeURIComponent(p.id)}/models`, {})
      setCardDiscovery((m) => ({ ...m, [p.id]: res }))
    } catch (err) {
      setCardDiscovery((m) => ({
        ...m,
        [p.id]: {
          ok: false,
          models: [],
          count: 0,
          checked_at: new Date().toISOString(),
          error_redacted: err instanceof Error ? err.message : String(err),
        },
      }))
    } finally {
      setCardBusy((m) => ({ ...m, [p.id]: null }))
    }
  }

  const runCardCapabilities = async (p: LlmProfile) => {
    setCardBusy((m) => ({ ...m, [p.id]: 'caps' }))
    try {
      const res = await apiSend<LlmCapabilitiesResult>('POST', `/api/llm-profiles/${encodeURIComponent(p.id)}/capabilities`, {})
      pushToast({
        title: `${p.name} capabilities`,
        description: Object.entries(res.capabilities)
          .map(([k, v]) => `${k}: ${v.status}`)
          .join(' · ') || (res.error_redacted || 'No results'),
        tone: res.ok ? 'info' : 'error',
      })
    } catch (err) {
      pushToast({ title: 'Capability test failed', description: err instanceof Error ? err.message : String(err), tone: 'error' })
    } finally {
      setCardBusy((m) => ({ ...m, [p.id]: null }))
    }
  }

  const discoveredIds = discResult?.ok ? discResult.models.map((m) => m.id) : []

  return (
    <div className="space-y-5" data-testid="llm-settings-page">
      <PageHeader
        title="LLM profiles"
        subtitle="Provider-independent model profiles, protocols, discovery, and live connection tests"
        actions={<Button onClick={openAdd} data-testid="add-llm-profile">Add LLM profile</Button>}
      />

      <Card>
        <CardHeader><CardTitle>Global active defaults</CardTitle><CardDescription>Default profile used when a role has no explicit binding.</CardDescription></CardHeader>
        <CardContent className="space-y-4">
          <div className="grid gap-3 sm:grid-cols-3">
            <Field label="Default profile" htmlFor="default-prof"><Select id="default-prof" value={defaultProf} onChange={(e) => setDefaultProf(e.target.value)}><option value="">Keep current</option>{items.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</Select></Field>
            <Field label="Planner profile" htmlFor="planner-prof"><Select id="planner-prof" value={plannerProf} onChange={(e) => setPlannerProf(e.target.value)}><option value="">Keep current</option>{items.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</Select></Field>
            <Field label="Worker profile" htmlFor="worker-prof"><Select id="worker-prof" value={workerProf} onChange={(e) => setWorkerProf(e.target.value)}><option value="">Keep current</option>{items.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</Select></Field>
          </div>
          <Button
            size="sm"
            onClick={() => {
              const body: Record<string, unknown> = {}
              if (defaultProf) body.default_profile_id = defaultProf
              if (plannerProf) body.planner_profile_id = plannerProf
              if (workerProf) body.worker_profile_id = workerProf
              apiSend('POST', '/api/settings/llm/active', body)
                .then(() => { void qc.invalidateQueries({ queryKey: ['llm-profiles'] }); pushToast({ title: 'Active LLM defaults saved', tone: 'success' }) })
                .catch((e) => pushToast({ title: 'Save failed', description: String(e), tone: 'error' }))
            }}
          >
            Save defaults
          </Button>
        </CardContent>
      </Card>

      {profilesQ.isLoading ? <LoadingBlock /> : null}
      {profilesQ.error ? <ErrorBanner error={profilesQ.error} onRetry={() => void profilesQ.refetch()} /> : null}

      <div className="grid gap-4 md:grid-cols-2">
        {items.map((p) => (
          <Card key={p.id} data-testid={`llm-profile-card-${p.id}`}>
            <CardHeader className="pb-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <CardTitle className="text-base">{p.name}</CardTitle>
                <Badge variant="secondary">{PROTOCOL_LABEL_MAP[p.protocol || ''] || p.protocol}</Badge>
              </div>
              <CardDescription className="font-mono text-xs">{p.provider}/{p.model} · {p.base_url}</CardDescription>
            </CardHeader>
            <CardContent className="space-y-3 text-xs">
              <div className="flex flex-wrap gap-1.5">
                {p.is_default ? <Badge variant="verified">Global default</Badge> : null}
                {p.is_planner_default ? <Badge>Planner default</Badge> : null}
                {p.is_worker_default ? <Badge>Worker default</Badge> : null}
                <Badge variant={p.health === 'healthy' || p.health === 'ok' ? 'verified' : 'secondary'}>{p.health === 'cooldown' ? 'Cooling down' : p.health || 'Healthy'}</Badge>
                {p.enabled === false ? <Badge variant="secondary">Disabled</Badge> : null}
                <span className="rounded border border-border px-2 py-0.5">
                  {p.auth_method === 'env' || (!p.has_api_key && p.api_key_env)
                    ? `Env: ${p.api_key_env}`
                    : p.has_api_key
                      ? `Configured ...${p.api_key_last4 || '****'}`
                      : 'Keyless local'}
                </span>
              </div>
              <p className="text-muted-foreground">
                Concurrency {p.max_concurrent ? p.max_concurrent : 'Unlimited'} · Context {p.context_window_k ? `${p.context_window_k}k` : 'provider default'} · Timeout {p.timeout_s || 300}s
              </p>
              {cardDiscovery[p.id] ? (
                <div className="rounded border border-border bg-muted/30 p-2">
                  {cardDiscovery[p.id].ok ? (
                    <>
                      <p className="font-medium">{cardDiscovery[p.id].count} model(s) served · checked {new Date(cardDiscovery[p.id].checked_at).toLocaleString()}</p>
                      {cardDiscovery[p.id].models.length > 0 ? (
                        <ul className="mt-1 max-h-24 list-disc overflow-y-auto pl-4 font-mono text-[11px]">
                          {cardDiscovery[p.id].models.map((m) => <li key={m.id}>{m.id}</li>)}
                        </ul>
                      ) : null}
                    </>
                  ) : (
                    <p className="text-red-700 dark:text-red-300">Discovery failed: {cardDiscovery[p.id].error_redacted}</p>
                  )}
                </div>
              ) : null}
              <div className="flex flex-wrap gap-2">
                <Button size="sm" variant="outline" disabled={cardBusy[p.id] != null} onClick={() => void runCardTest(p)}>Test connection</Button>
                <Button size="sm" variant="outline" disabled={cardBusy[p.id] != null} onClick={() => void runCardRefreshModels(p)}>{cardBusy[p.id] === 'models' ? 'Refreshing...' : 'Refresh served models'}</Button>
                <Button size="sm" variant="outline" disabled={cardBusy[p.id] != null} onClick={() => void runCardCapabilities(p)}>Test capabilities</Button>
                <Button size="sm" variant="outline" onClick={() => openEdit(p)}>Edit</Button>
                <Button size="sm" variant="ghost" onClick={() => apiSend('POST', '/api/settings/llm/active', { default_profile_id: p.id }).then(() => { void qc.invalidateQueries({ queryKey: ['llm-profiles'] }); pushToast({ title: 'Default profile updated', tone: 'success' }) })}>Set default</Button>
                <Button size="sm" variant="destructive" onClick={() => apiSend('DELETE', `/api/llm-profiles/${p.id}`).then(() => { void qc.invalidateQueries({ queryKey: ['llm-profiles'] }); pushToast({ title: 'Profile deleted', tone: 'success' }) })}>Delete</Button>
              </div>
            </CardContent>
          </Card>
        ))}
      </div>

      <Modal open={modalOpen} onClose={() => setModalOpen(false)} title={editingId ? 'Edit LLM profile' : 'Add LLM profile'} wide>
        <div className="space-y-3">
          {!editingId ? (
            <Field label="Provider preset (fills defaults only)" htmlFor="llm-template">
              <Select
                id="llm-template"
                value=""
                onChange={(e) => {
                  const t = PROVIDER_PRESETS.find((x) => x.label === e.target.value)
                  if (t) {
                    setForm({
                      ...form,
                      provider: t.provider,
                      protocol: t.protocol,
                      base_url: t.base_url || form.base_url,
                      context_window_k: t.context_window_k || form.context_window_k,
                      name: form.name || t.provider,
                    })
                  }
                }}
              >
                <option value="">Choose a preset (fills defaults; protocol stays editable)</option>
                {PROVIDER_PRESETS.map((t) => <option key={t.label} value={t.label}>{t.label}</option>)}
              </Select>
            </Field>
          ) : null}

          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Name" htmlFor="prof-name" required><Input id="prof-name" value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} /></Field>
            <Field label="Provider label" htmlFor="prof-provider" hint="Vendor or gateway label only; does not select protocol"><Input id="prof-provider" value={form.provider} onChange={(e) => setForm({ ...form, provider: e.target.value })} /></Field>
            <Field label="Protocol" htmlFor="prof-proto">
              <Select id="prof-proto" value={form.protocol} onChange={(e) => setForm({ ...form, protocol: e.target.value })}>
                {PROTOCOL_OPTIONS.map((p) => <option key={p.value} value={p.value}>{p.label}</option>)}
              </Select>
            </Field>
            <Field label="Base URL" htmlFor="prof-base" hint="Inside Docker, use host.docker.internal or LAN IP rather than 127.0.0.1 for host services"><Input id="prof-base" placeholder="http://host.docker.internal:8000/v1 or https://.../v1" value={form.base_url} onChange={(e) => setForm({ ...form, base_url: e.target.value })} /></Field>
            <Field label="Authentication method" htmlFor="prof-auth">
              <Select id="prof-auth" value={form.auth_method} onChange={(e) => setForm({ ...form, auth_method: e.target.value })}>
                <option value="none">Keyless / none</option>
                <option value="api_key">Stored API key</option>
                <option value="env">Environment variable on server</option>
              </Select>
            </Field>
            {form.auth_method === 'api_key' ? (
              <Field label="API key" htmlFor="prof-key" hint={editingHasStoredKey ? 'Re-enter your key if the destination changes' : undefined}>
                <div className="flex gap-1">
                  <Input id="prof-key" type={showKey ? 'text' : 'password'} placeholder={editingHasStoredKey ? 'Leave blank to keep existing key' : 'API key'} value={form.api_key} onChange={(e) => setForm({ ...form, api_key: e.target.value })} autoComplete="off" />
                  <Button size="sm" variant="outline" onClick={() => setShowKey(!showKey)} type="button">{showKey ? 'Hide' : 'Show'}</Button>
                </div>
              </Field>
            ) : form.auth_method === 'env' ? (
              <Field label="API key env var" htmlFor="prof-keyenv" hint="Read by server process environment (inside app container when using Docker)"><Input id="prof-keyenv" value={form.api_key_env} onChange={(e) => setForm({ ...form, api_key_env: e.target.value })} placeholder="API_KEY" /></Field>
            ) : (
              <Field label="Model discovery note" htmlFor="prof-keyless-note" hint="No credential header is sent for keyless profiles."><Input id="prof-keyless-note" value="Keyless authentication" readOnly disabled /></Field>
            )}
            <Field label="Model" htmlFor="prof-model" hint="Pick a discovered model or type any model ID manually">
              <div className="space-y-1">
                <Input id="prof-model" list="discovered-models-datalist" placeholder="Model ID" value={form.model} onChange={(e) => setForm({ ...form, model: e.target.value })} />
                <datalist id="discovered-models-datalist">
                  {discoveredIds.map((id) => <option key={id} value={id} />)}
                </datalist>
                {discoveredIds.length > 0 ? (
                  <Select aria-label="Select discovered model" value="" onChange={(e) => { if (e.target.value) setForm({ ...form, model: e.target.value }) }}>
                    <option value="">Select from {discoveredIds.length} discovered model(s)...</option>
                    {discoveredIds.map((id) => <option key={id} value={id}>{id}</option>)}
                  </Select>
                ) : null}
              </div>
            </Field>
            <Field label="Max tokens (blank = provider default)" htmlFor="prof-maxtok">
              <Input id="prof-maxtok" type="number" min={1} value={form.max_tokens} onChange={(e) => setForm({ ...form, max_tokens: e.target.value })} />
            </Field>
            <Field label="Temperature (blank = provider default)" htmlFor="prof-temp"><Input id="prof-temp" type="number" step="0.1" min={0} max={2} value={form.temperature} onChange={(e) => setForm({ ...form, temperature: e.target.value })} /></Field>
            <Field label="Context window K tokens (blank = provider default)" htmlFor="prof-ctx"><Input id="prof-ctx" type="number" min={1} value={form.context_window_k} onChange={(e) => setForm({ ...form, context_window_k: e.target.value })} /></Field>
            <Field label="Max concurrent (blank or 0 = unlimited)" htmlFor="prof-mc"><Input id="prof-mc" type="number" min={0} placeholder="blank = unlimited" value={form.max_concurrent} onChange={(e) => setForm({ ...form, max_concurrent: e.target.value })} /></Field>
            <Field label="Timeout seconds (default 300)" htmlFor="prof-timeout"><Input id="prof-timeout" type="number" min={1} value={form.timeout_s} onChange={(e) => setForm({ ...form, timeout_s: e.target.value })} /></Field>
            <Field label="Reasoning effort (blank = model default)" htmlFor="prof-reff">
              <Select id="prof-reff" value={form.reasoning_effort} onChange={(e) => setForm({ ...form, reasoning_effort: e.target.value })}>
                <option value="">Provider/model default</option>
                <option value="low">low</option>
                <option value="medium">medium</option>
                <option value="high">high</option>
              </Select>
            </Field>
            <Field label="Reasoning budget tokens (Anthropic thinking)" htmlFor="prof-rbud"><Input id="prof-rbud" type="number" min={1} placeholder="blank = off" value={form.reasoning_budget_tokens} onChange={(e) => setForm({ ...form, reasoning_budget_tokens: e.target.value })} /></Field>
            <Field label="Enabled" htmlFor="prof-enabled">
              <Select id="prof-enabled" value={form.enabled ? 'yes' : 'no'} onChange={(e) => setForm({ ...form, enabled: e.target.value === 'yes' })}>
                <option value="yes">Enabled</option>
                <option value="no">Disabled</option>
              </Select>
            </Field>
          </div>

          <Field label="Extra params JSON (protocol-specific)" htmlFor="prof-extra" hint="Merged into request body; cannot override reserved protocol fields."><Textarea id="prof-extra" rows={3} className="font-mono text-xs" value={form.extra_params} onChange={(e) => setForm({ ...form, extra_params: e.target.value })} /></Field>

          <div className="flex flex-wrap gap-2">
            <Button variant="outline" disabled={discLoading} onClick={() => void runModalDiscovery()} data-testid="discover-models-btn" type="button">
              {discLoading ? 'Discovering...' : 'Discover Models'}
            </Button>
            <Button
              variant="outline"
              disabled={testing}
              onClick={() => void runModalConnectionTest()}
              data-testid="modal-test-connection"
              type="button"
            >
              {testing ? 'Testing...' : 'Test Connection'}
            </Button>
            <Button variant="outline" disabled={capTesting} onClick={() => void runModalCapabilitiesTest()} data-testid="test-capabilities-btn" type="button">
              {capTesting ? 'Testing...' : 'Test Capabilities'}
            </Button>
            <Button onClick={() => saveMutation.mutate()} disabled={saveMutation.isPending || !form.name || !form.model || !form.base_url} data-testid="save-llm-profile" type="button">
              {saveMutation.isPending ? 'Saving...' : 'Save profile'}
            </Button>
          </div>

          {discResult ? (
            <div className="rounded-md border border-border p-3 text-xs" data-testid="discover-models-result">
              {discResult.ok ? (
                <p>Served models: {discResult.count} discovered (check {new Date(discResult.checked_at).toLocaleTimeString()}). Select from the Model dropdown above or type manually.</p>
              ) : (
                <p className="text-red-700 dark:text-red-300">Model discovery failed: {discResult.error_redacted || 'Endpoint may not support model listing'}</p>
              )}
            </div>
          ) : null}

          {form.base_url.trim().startsWith('http://') && form.auth_method!=='none' && <p className="text-xs text-amber-700 dark:text-amber-300">HTTP sends credentials without encryption. Use HTTPS when available.</p>}
          {formError ? <p role="alert" className="text-sm text-red-700 dark:text-red-300">{formError}</p> : null}

          {testResult ? (
            <div
              role="status"
              data-testid="profile-test-result"
              className={`rounded-md border p-3 text-sm ${testResult.ok ? 'border-emerald-600 bg-emerald-50 text-emerald-950 dark:bg-emerald-950 dark:text-emerald-50' : 'border-red-600 bg-red-50 text-red-950 dark:bg-red-950 dark:text-red-50'}`}
            >
              {testResult.ok ? (
                <div className="flex items-start gap-2">
                  <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-emerald-700 dark:text-emerald-300" aria-hidden="true" />
                  <div>
                    <p className="font-semibold">Connected in {Math.round(testResult.latency_ms || 0)} ms</p>
                    {testResult.tool_calling_ok ? (
                      <p className="mt-1 text-xs">Tool calling verified (native)</p>
                    ) : (
                      <p className="mt-1 flex items-center gap-1 text-xs"><AlertTriangle className="h-3.5 w-3.5" aria-hidden="true" />Chat works, but model did not emit tool calls in test</p>
                    )}
                    {testResult.suggested_max_tokens ? (
                      <p className="mt-1 text-xs">
                        Suggested max tokens hint: {testResult.suggested_max_tokens}{' '}
                        <button type="button" className="underline" onClick={() => setForm({ ...form, max_tokens: String(testResult.suggested_max_tokens) })}>Apply</button>
                      </p>
                    ) : null}
                    {testResult.models && testResult.models.length > 0 ? <p className="mt-1 font-mono text-xs">Models: {testResult.models.slice(0, 12).join(', ')}</p> : null}
                  </div>
                </div>
              ) : (
                <p className="text-xs font-medium">Connection failed: {testResult.error_redacted || testResult.warning || 'Unknown provider error'}</p>
              )}
            </div>
          ) : null}

          {capResult ? (
            <div className="rounded-md border border-border p-3 text-xs" data-testid="capabilities-result">
              <p className="mb-2 font-semibold">Capability probe results ({capResult.protocol})</p>
              <div className="space-y-1">
                {Object.entries(capResult.capabilities).map(([key, val]) => (
                  <div key={key} className="flex flex-wrap items-center gap-2">
                    <span className="font-mono">{key}:</span>
                    <Badge variant={val.status === 'supported' ? 'verified' : val.status === 'unsupported' ? 'secondary' : 'outline'}>
                      {val.status === 'supported' ? 'Supported' : val.status === 'unsupported' ? 'Unsupported' : 'Unknown'}
                    </Badge>
                    {val.reason ? <span className="text-muted-foreground">{val.reason}</span> : null}
                  </div>
                ))}
              </div>
              {capResult.error_redacted ? <p className="mt-2 text-red-700 dark:text-red-300">{capResult.error_redacted}</p> : null}
            </div>
          ) : null}
        </div>
      </Modal>
    </div>
  )
}
