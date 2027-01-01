import { useMemo, useRef, useState } from 'react'
import { ArrowRight, Check } from 'lucide-react'
import { cn } from '@/lib/utils'
import { useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { apiGet, apiSend, type Page } from '@/api/client'
import type { LlmProfile, TaskItem } from '@/api/types'
import { Button } from './ui/button'
import { Field, Input, Select, Textarea } from './ui/controls'

const CATEGORIES = ['exploit', 'bruteforce', 'destructive', 'high_impact', 'package_install']

function newSubmissionKey(): string {
  const id = globalThis.crypto?.randomUUID?.()
    || `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}-${Math.random().toString(36).slice(2)}`
  return `task-create:${id}`.slice(0, 64)
}

export function isValidCidrOrIp(v: string): boolean {
  const s = v.trim()
  const m = s.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?:\/(\d{1,2}))?$/)
  if (m) {
    if (m.slice(1, 5).some((o) => Number(o) > 255)) return false
    if (m[5] !== undefined && Number(m[5]) > 32) return false
    return true
  }
  if (s.includes('/')) {
    const [addr, p] = s.split('/')
    return /^[0-9a-fA-F:]+$/.test(addr) && /^\d+$/.test(p) && Number(p) <= 128
  }
  return false
}

function TagInput({
  id,
  label,
  values,
  onChange,
  placeholder,
  validateCidr = false,
  hint,
}: {
  id: string
  label: string
  values: string[]
  onChange: (next: string[]) => void
  placeholder?: string
  validateCidr?: boolean
  hint?: string
}) {
  const [draft, setDraft] = useState('')
  const [error, setError] = useState<string | null>(null)

  const commit = () => {
    const v = draft.trim()
    if (!v) return
    if (validateCidr && !isValidCidrOrIp(v)) {
      setError('Invalid CIDR: use e.g. 10.0.0.0/24 (prefix 0-32 for IPv4 or 0-128 for IPv6)')
      return
    }
    if (!values.includes(v)) onChange([...values, v])
    setDraft('')
    setError(null)
  }

  return (
    <div className="space-y-1.5">
      <label htmlFor={id} className="block text-sm font-medium">{label}</label>
      {values.length > 0 ? (
        <ul className="flex flex-wrap gap-1.5" aria-label={`${label} chips`}>
          {values.map((v) => (
            <li key={v} className="inline-flex items-center gap-1 rounded-full border border-border bg-secondary px-2.5 py-0.5 font-mono text-xs">
              {v}
              <button type="button" aria-label={`Remove ${v}`} onClick={() => onChange(values.filter((x) => x !== v))} className="ml-1 rounded-full px-1 text-foreground hover:bg-accent">x</button>
            </li>
          ))}
        </ul>
      ) : null}
      <div className="flex gap-2">
        <Input
          id={id}
          value={draft}
          placeholder={placeholder}
          aria-invalid={error ? true : undefined}
          onChange={(e) => { setDraft(e.target.value); setError(null) }}
          onBlur={() => { if (draft.trim()) commit() }}
          onKeyDown={(e) => { if (e.key === 'Enter') { e.preventDefault(); commit() } }}
        />
        <Button type="button" variant="outline" onClick={commit}>Add</Button>
      </div>
      {error ? <p role="alert" className="text-xs text-red-700 dark:text-red-300">{error}</p> : null}
      {hint ? <p className="text-xs text-muted-foreground">{hint}</p> : null}
    </div>
  )
}

export function TaskWizard({ onDone }: { onDone?: () => void }) {
  const navigate = useNavigate()
  const [step, setStep] = useState(1)
  const [name, setName] = useState('')
  const [company, setCompany] = useState('')
  const [objective, setObjective] = useState('')
  const [roe, setRoe] = useState('')
  const [networks, setNetworks] = useState<string[]>([])
  const [domains, setDomains] = useState<string[]>([])
  const [denied, setDenied] = useState<string[]>([])
  const [portsText, setPortsText] = useState('')
  const [startsAt, setStartsAt] = useState('')
  const [endsAt, setEndsAt] = useState('')
  const [autoPopulate, setAutoPopulate] = useState(true)
  const [roleBindings, setRoleBindings] = useState<Record<string, string>>({})
  const [concurrency, setConcurrency] = useState(4)
  const [tokenBudget, setTokenBudget] = useState('')
  const [costBudget, setCostBudget] = useState('')
  const [timeMinutes, setTimeMinutes] = useState('')
  const [mode, setMode] = useState<'recon' | 'guided' | 'auto'>('guided')
  const [autonomyAck, setAutonomyAck] = useState(false)
  const [alwaysAsk, setAlwaysAsk] = useState<string[]>(['exploit'])
  const [networkMode, setNetworkMode] = useState<'bridge_egress' | 'proxy_only'>('bridge_egress')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const submissionRef = useRef<{ fingerprint: string; key: string } | null>(null)

  const tasksQ = useQuery({ queryKey: ['tasks', 'wizard-companies'], queryFn: () => apiGet<Page<TaskItem>>('/api/tasks?limit=200') })
  const profilesQ = useQuery({ queryKey: ['llm-profiles', 'wizard'], queryFn: () => apiGet<Page<LlmProfile>>('/api/llm-profiles') })
  const companies = useMemo(() => Array.from(new Set((tasksQ.data?.items || []).map((t) => t.company).filter(Boolean))), [tasksQ.data])

  const parsePorts = (): { ports: number[] | null; error: string | null } => {
    if (!portsText.trim()) return { ports: null, error: null }
    const parts = portsText.split(',').map((p) => p.trim()).filter(Boolean)
    const nums = parts.map(Number)
    if (nums.some((n) => !Number.isInteger(n) || n < 1 || n > 65535)) return { ports: null, error: 'Allowed ports must be comma-separated integers 1..65535' }
    return { ports: Array.from(new Set(nums)), error: null }
  }

  const validateStep = (s: number): string | null => {
    if (s === 1) {
      if (!name.trim()) return 'Task name is required'
      if (!objective.trim()) return 'Objective is required'
    }
    if (s === 2) {
      const p = parsePorts()
      if (p.error) return p.error
      if (startsAt && endsAt && new Date(endsAt).getTime() <= new Date(startsAt).getTime()) return 'End time must be after start time'
    }
    if (s === 4) {
      if (mode === 'auto' && !autonomyAck) return 'Auto mode requires the authorization acknowledgment checkbox'
    }
    return null
  }

  const next = () => {
    const err = validateStep(step)
    if (err) { setError(err); return }
    setError(null)
    setStep((s) => Math.min(4, s + 1))
  }

  const createTask = async () => {
    if (busy) return
    const err = validateStep(1) || validateStep(2) || validateStep(4)
    if (err) { setError(err); return }
    setBusy(true)
    setError(null)
    try {
      const { ports } = parsePorts()
      const bindings = Object.fromEntries(Object.entries(roleBindings).filter(([, v]) => v))
      const body = {
        name: name.trim(),
        company: company.trim(),
        objective: objective.trim(),
        rules_of_engagement: roe,
        mode,
        autonomy_acknowledged: mode === 'auto' ? autonomyAck : false,
        concurrency,
        network_mode: networkMode,
        token_budget: tokenBudget ? Number(tokenBudget) : null,
        cost_budget_usd: costBudget ? Number(costBudget) : null,
        time_budget_s: timeMinutes ? Math.round(Number(timeMinutes) * 60) : null,
        scope: {
          allowed_networks: networks,
          allowed_domains: domains,
          denied_targets: denied,
          allowed_ports: ports,
          starts_at: startsAt ? new Date(startsAt).toISOString() : null,
          ends_at: endsAt ? new Date(endsAt).toISOString() : null,
        },
        config: {
          role_bindings: bindings,
          always_ask_categories: mode === 'auto' ? alwaysAsk : [],
          auto_populate_assets: autoPopulate,
        },
      }
      const fingerprint = JSON.stringify(body)
      if (!submissionRef.current || submissionRef.current.fingerprint !== fingerprint) {
        submissionRef.current = { fingerprint, key: newSubmissionKey() }
      }
      const created = await apiSend<TaskItem>('POST', '/api/tasks', body, {
        headers: { 'Idempotency-Key': submissionRef.current.key },
      })
      onDone?.()
      navigate(`/tasks/${encodeURIComponent(created.id)}`)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setBusy(false)
    }
  }

  const profiles = (profilesQ.data?.items || []).filter((p) => p.enabled !== false)

  return (
    <div className="space-y-5" data-testid="task-wizard">
      <ol className="flex gap-1.5 border-b pb-5 sm:gap-3" aria-label="Wizard steps">
        {['Basics', 'Scope', 'Models & budgets', 'Autonomy & sandbox'].map((label, idx) => {
          const n = idx + 1
          return (
            <li key={label} aria-current={step === n ? 'step' : undefined}
              className={cn('flex min-w-0 flex-1 flex-col gap-2.5 font-medium text-muted-foreground', step === n && 'flex-[3] text-foreground sm:flex-1')}>
              <span className={cn('h-1 rounded-full bg-border', n <= step && 'bg-primary')} />
              <span className="flex items-center gap-1.5 text-xs">
                <span className={cn('grid size-5 shrink-0 place-items-center rounded-full bg-muted font-mono text-[11px]',
                  n === step && 'bg-primary text-primary-foreground', n < step && 'bg-primary/10 text-primary')}>
                  {n < step ? <Check size={13} /> : n}
                </span>
                <span className={step === n ? '' : 'sr-only sm:not-sr-only'}>{label}</span>
              </span>
            </li>
          )
        })}
      </ol>

      {step === 1 ? (
        <div className="space-y-4">
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="Name" htmlFor="wiz-name" required>
              <Input id="wiz-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="Quarterly security review" />
            </Field>
            <Field label="Company / client" htmlFor="wiz-company">
              <Input id="wiz-company" list="company-options" value={company} onChange={(e) => setCompany(e.target.value)} />
              <datalist id="company-options">{companies.map((c) => <option key={c} value={c} />)}</datalist>
            </Field>
          </div>
          <Field label="Objective" htmlFor="wiz-objective" required>
            <Textarea id="wiz-objective" rows={4} value={objective} onChange={(e) => setObjective(e.target.value)} placeholder="Describe the goals and expected outcomes for this assessment…" />
          </Field>
          <Field label="Rules of engagement" htmlFor="wiz-roe" hint="Include permitted hours, rate limits, prohibited techniques, and lockout risks.">
            <Textarea id="wiz-roe" placeholder="Document the agreed boundaries and restrictions…" rows={3} value={roe} onChange={(e) => setRoe(e.target.value)} />
          </Field>
        </div>
      ) : null}

      {step === 2 ? (
        <div className="space-y-4">
          <TagInput id="wiz-networks" label="Allowed networks" values={networks} onChange={setNetworks} validateCidr placeholder="10.10.10.0/24" hint="IP or CIDR notation. Invalid CIDRs are flagged on blur." />
          <TagInput id="wiz-domains" label="Allowed domains" values={domains} onChange={setDomains} placeholder="example.com" />
          <TagInput id="wiz-denied" label="Denied targets / exclusions" values={denied} onChange={setDenied} placeholder="10.10.10.5" hint="Deny always wins over allow." />
          <Field label="Allowed ports (comma separated, blank = any port)" htmlFor="wiz-ports">
            <Input id="wiz-ports" value={portsText} onChange={(e) => setPortsText(e.target.value)} placeholder="80, 443, 8080" />
          </Field>
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Window start (local time)" htmlFor="wiz-start">
              <Input id="wiz-start" type="datetime-local" value={startsAt} onChange={(e) => setStartsAt(e.target.value)} />
            </Field>
            <Field label="Window end (local time)" htmlFor="wiz-end">
              <Input id="wiz-end" type="datetime-local" value={endsAt} onChange={(e) => setEndsAt(e.target.value)} />
            </Field>
          </div>
          <div className="flex items-center gap-2">
            <input id="wiz-autopop" type="checkbox" checked={autoPopulate} onChange={(e) => setAutoPopulate(e.target.checked)} className="h-4 w-4" />
            <label htmlFor="wiz-autopop" className="text-sm">Auto-populate initial assets from scope CIDRs/domains</label>
          </div>
        </div>
      ) : null}

      {step === 3 ? (
        <div className="space-y-4">
          <div className="grid gap-3 sm:grid-cols-2">
            {[
              { key: 'planner', label: 'Planner profile' },
              { key: 'worker', label: 'Worker default profile' },
              { key: 'main_agent', label: 'Main-agent chat profile' },
              { key: 'reporter', label: 'Reporter profile' },
              { key: 'retester', label: 'Retester profile' },
            ].map((r) => (
              <Field key={r.key} label={r.label} htmlFor={`wiz-bind-${r.key}`}>
                <Select id={`wiz-bind-${r.key}`} value={roleBindings[r.key] || ''} onChange={(e) => setRoleBindings({ ...roleBindings, [r.key]: e.target.value })}>
                  <option value="">Global role binding</option>
                  {profiles.map((p) => <option key={p.id} value={p.id}>{p.name} ({p.provider}/{p.model})</option>)}
                </Select>
              </Field>
            ))}
            <Field label="Worker concurrency (1-16)" htmlFor="wiz-concurrency">
              <Input id="wiz-concurrency" type="number" min={1} max={16} value={concurrency} onChange={(e) => setConcurrency(Math.min(16, Math.max(1, Number(e.target.value) || 1)))} />
            </Field>
          </div>
          <div className="grid gap-3 sm:grid-cols-3">
            <Field label="Max tokens budget" htmlFor="wiz-tokbud">
              <Input id="wiz-tokbud" type="number" min={0} value={tokenBudget} onChange={(e) => setTokenBudget(e.target.value)} placeholder="Optional" />
            </Field>
            <Field label="Max cost USD" htmlFor="wiz-costbud">
              <Input id="wiz-costbud" type="number" min={0} step="0.01" value={costBudget} onChange={(e) => setCostBudget(e.target.value)} placeholder="Optional" />
            </Field>
            <Field label="Max runtime minutes" htmlFor="wiz-timebud">
              <Input id="wiz-timebud" type="number" min={1} value={timeMinutes} onChange={(e) => setTimeMinutes(e.target.value)} placeholder="Optional" />
            </Field>
          </div>
        </div>
      ) : null}

      {step === 4 ? (
        <div className="space-y-4">
          <fieldset className="space-y-2">
            <legend className="text-sm font-medium">Autonomy mode</legend>
            {[
              { value: 'recon', title: 'Recon', desc: 'Passive and low-impact checks auto-run; active scans and exploitation ask first.' },
              { value: 'guided', title: 'Guided (Recommended)', desc: 'Human-in-the-loop approvals on high-impact and state-changing actions.' },
              { value: 'auto', title: 'Auto', desc: 'Runs tools autonomously inside hard scope and budget caps.' },
            ].map((m) => (
              <label key={m.value} className={`block cursor-pointer rounded-md border p-3 ${mode === m.value ? 'border-primary bg-accent' : 'border-border'}`}>
                <div className="flex items-center gap-2">
                  <input type="radio" name="wiz-mode" value={m.value} checked={mode === m.value} onChange={() => setMode(m.value as typeof mode)} className="h-4 w-4" />
                  <span className="font-medium">{m.title}</span>
                </div>
                <p className="mt-1 pl-6 text-xs text-muted-foreground">{m.desc}</p>
              </label>
            ))}
          </fieldset>

          {mode === 'auto' ? (
            <div className="space-y-3 rounded-md border border-amber-600 bg-amber-50 p-3 dark:bg-amber-950/30">
              <div className="flex items-start gap-2">
                <input id="wiz-auto-ack" type="checkbox" checked={autonomyAck} onChange={(e) => setAutonomyAck(e.target.checked)} className="mt-1 h-4 w-4" />
                <label htmlFor="wiz-auto-ack" className="text-sm font-medium">I have authorization and accept autonomous execution within this scope</label>
              </div>
              <fieldset className="space-y-1">
                <legend className="text-xs font-medium">Even in Auto, always ask me before:</legend>
                {CATEGORIES.map((cat) => (
                  <label key={cat} className="flex items-center gap-2 text-sm">
                    <input
                      type="checkbox"
                      checked={alwaysAsk.includes(cat)}
                      onChange={(e) => setAlwaysAsk(e.target.checked ? [...alwaysAsk, cat] : alwaysAsk.filter((c) => c !== cat))}
                      className="h-4 w-4"
                    />
                    {cat}
                  </label>
                ))}
              </fieldset>
            </div>
          ) : null}

          <fieldset className="space-y-2">
            <legend className="text-sm font-medium">Sandbox network mode</legend>
            {[
              { value: 'bridge_egress', title: 'bridge_egress', desc: 'Direct sandbox network egress. Raw nmap SYN scans work. Scope enforced by policy gate plus recording proxy on HTTP.', badge: 'Scope enforcement: Policy gate' },
              { value: 'proxy_only', title: 'proxy_only', desc: 'Hard network egress isolation: task network has no internet route. All outbound TCP/HTTP goes through scope-enforcing recording proxy.', badge: 'Scope enforcement: Network + proxy' },
            ].map((nm) => (
              <label key={nm.value} className={`block cursor-pointer rounded-md border p-3 ${networkMode === nm.value ? 'border-primary bg-accent' : 'border-border'}`}>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="flex items-center gap-2 font-mono text-sm font-medium">
                    <input type="radio" name="wiz-netmode" value={nm.value} checked={networkMode === nm.value} onChange={() => setNetworkMode(nm.value as typeof networkMode)} className="h-4 w-4" />
                    {nm.title}
                  </span>
                  <span className="rounded-full border border-border bg-card px-2 py-0.5 text-xs font-medium">{nm.badge}</span>
                </div>
                <p className="mt-1 pl-6 text-xs text-muted-foreground">{nm.desc}</p>
              </label>
            ))}
          </fieldset>

          <div className="rounded-md border border-border bg-muted/40 p-3 text-xs">
            <p className="font-semibold">Scope summary</p>
            <p className="mt-1 font-mono text-emerald-800 dark:text-emerald-200">Allow networks: {networks.join(', ') || 'none'} | domains: {domains.join(', ') || 'none'}</p>
            <p className="mt-1 font-mono text-red-800 dark:text-red-200">Deny: {denied.join(', ') || 'none'}</p>
          </div>
        </div>
      ) : null}

      {error ? <p role="alert" className="text-sm text-red-700 dark:text-red-300">{error}</p> : null}

      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border pt-4">
        <Button variant="outline" onClick={() => (step === 1 ? (onDone ? onDone() : navigate('/tasks')) : setStep(step - 1))}>
          {step === 1 ? 'Cancel' : 'Back'}
        </Button>
        <div className="flex flex-wrap gap-2">
          {step < 4 ? <Button onClick={next} className="gap-2">Next <ArrowRight size={15} /></Button> : null}
          {step === 4 ? (
            <Button onClick={() => void createTask()} disabled={busy}>
              {busy ? 'Saving draft…' : 'Save draft'}
            </Button>
          ) : null}
        </div>
      </div>
    </div>
  )
}
