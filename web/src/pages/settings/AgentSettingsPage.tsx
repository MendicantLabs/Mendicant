import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { apiGet, apiSend } from '@/api/client'
import type { LlmProfile, RoleConfigItem } from '@/api/types'
import { useToast } from '@/components/Toaster'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Field, Input, Select, Textarea } from '@/components/ui/controls'
import { ErrorBanner, LoadingBlock, PageHeader } from '@/components/ui/common'
import { Modal } from '@/components/ui/modal'

const ROLES = ['decomposer', 'planner', 'worker', 'main_agent', 'reporter', 'retester']

export function AgentSettingsPage() {
  const qc = useQueryClient()
  const { pushToast } = useToast()
  const [activeRole, setActiveRole] = useState('planner')
  const [prompt, setPrompt] = useState('')
  const [profileId, setProfileId] = useState('')
  const [maxSteps, setMaxSteps] = useState('')
  const [temp, setTemp] = useState('')
  const [resetOpen, setResetOpen] = useState(false)
  const [diffSummary, setDiffSummary] = useState<string | null>(null)

  const rolesQ = useQuery({ queryKey: ['roles'], queryFn: () => apiGet<{ items: RoleConfigItem[] }>('/api/roles') })
  const profilesQ = useQuery({ queryKey: ['llm-profiles', 'agent-roles'], queryFn: () => apiGet<{ items: LlmProfile[] }>('/api/llm-profiles') })

  const current = rolesQ.data?.items.find((r) => r.role === activeRole) || null

  useEffect(() => {
    if (!current) return
    setPrompt(current.system_prompt || '')
    setProfileId(current.llm_profile_id || '')
    setMaxSteps(current.max_steps !== null && current.max_steps !== undefined ? String(current.max_steps) : '')
    setTemp(current.temperature !== null && current.temperature !== undefined ? String(current.temperature) : '')
    setDiffSummary(null)
  }, [current])

  const saveMut = useMutation({
    mutationFn: () => {
      const before = current?.system_prompt || ''
      const delta = prompt.length - before.length
      setDiffSummary(`${delta >= 0 ? '+' : ''}${delta} characters changed`)
      return apiSend('PATCH', `/api/roles/${encodeURIComponent(activeRole)}`, {
        system_prompt: prompt,
        llm_profile_id: profileId || null,
        max_steps: maxSteps ? Number(maxSteps) : null,
        temperature: temp ? Number(temp) : null,
      })
    },
    onSuccess: () => { void qc.invalidateQueries({ queryKey: ['roles'] }); pushToast({ title: `Saved ${activeRole} prompt`, tone: 'success' }) },
    onError: (err) => pushToast({ title: 'Save prompt failed', description: err instanceof Error ? err.message : String(err), tone: 'error' }),
  })

  const lines = prompt.split('\n').length
  const estTokens = Math.ceil(prompt.length / 4)

  return (
    <div className="space-y-4" data-testid="agent-settings-page">
      <PageHeader title="Agent prompts & roles" subtitle="System prompt and model bindings per agent role" />
      <p className="rounded-md border border-border bg-card p-3 text-xs text-muted-foreground">
        Applies to new runs and next LLM calls; in-flight turns keep their initial prompt snapshot unless next turn reloads it. Prompt edits are global across tasks.
      </p>
      <div className="flex flex-wrap gap-1.5" role="tablist" aria-label="Agent roles">
        {ROLES.map((r) => (
          <Button key={r} size="sm" variant={activeRole === r ? 'default' : 'outline'} role="tab" aria-selected={activeRole === r} onClick={() => setActiveRole(r)} data-testid={`role-tab-${r}`}>{r}</Button>
        ))}
      </div>

      {rolesQ.isLoading ? <LoadingBlock /> : null}
      {rolesQ.error ? <ErrorBanner error={rolesQ.error} onRetry={() => void rolesQ.refetch()} /> : null}

      {current ? (
        <Card>
          <CardHeader>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div><CardTitle>{current.role}</CardTitle><CardDescription>Role prompt configuration</CardDescription></div>
              <div className="flex gap-2">{current.prompt_is_custom ? <Badge>prompt_is_custom</Badge> : <Badge variant="secondary">default prompt</Badge>}</div>
            </div>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="grid gap-3 sm:grid-cols-3">
              <Field label="Bound default LLM profile" htmlFor="role-profile">
                <Select id="role-profile" value={profileId} onChange={(e) => setProfileId(e.target.value)}>
                  <option value="">Pool / global default</option>
                  {(profilesQ.data?.items || []).map((p) => <option key={p.id} value={p.id}>{p.name} ({p.model})</option>)}
                </Select>
              </Field>
              <Field label="Max steps / tool calls per turn" htmlFor="role-maxsteps">
                <Input id="role-maxsteps" type="number" min={1} value={maxSteps} onChange={(e) => setMaxSteps(e.target.value)} placeholder="Role default" />
              </Field>
              <Field label="Temperature" htmlFor="role-temp">
                <Input id="role-temp" value={temp} onChange={(e) => setTemp(e.target.value)} placeholder="Default" />
              </Field>
            </div>
            <div className="space-y-1.5">
              <div className="flex items-center justify-between text-xs text-muted-foreground">
                <label htmlFor="role-system-prompt" className="font-medium text-foreground">System prompt</label>
                <span>{lines} lines · ~{estTokens} tokens · {prompt.length}/60,000 chars</span>
              </div>
              <Textarea id="role-system-prompt" rows={18} maxLength={60000} className="font-mono text-xs" value={prompt} onChange={(e) => setPrompt(e.target.value)} />
            </div>
            {diffSummary ? <p role="status" className="text-xs text-emerald-700 dark:text-emerald-300">Diff summary: {diffSummary}</p> : null}
            <div className="flex flex-wrap gap-2">
              <Button onClick={() => saveMut.mutate()} disabled={saveMut.isPending || prompt.length > 60000}>Save</Button>
              <Button variant="outline" onClick={() => setResetOpen(true)}>Reset to default</Button>
            </div>
          </CardContent>
        </Card>
      ) : null}

      <Modal open={resetOpen} onClose={() => setResetOpen(false)} title={`Reset ${activeRole} prompt to default`}>
        <div className="space-y-3 text-sm">
          <p>Replace the custom system prompt with Mendicant's built-in default for this role?</p>
          <div className="flex justify-end gap-2">
            <Button variant="outline" onClick={() => setResetOpen(false)}>Cancel</Button>
            <Button variant="destructive" onClick={() => apiSend('POST', `/api/roles/${activeRole}/reset`, {}).then(() => { setResetOpen(false); void qc.invalidateQueries({ queryKey: ['roles'] }); pushToast({ title: 'Prompt reset to default', tone: 'success' }) })}>Reset prompt</Button>
          </div>
        </div>
      </Modal>
    </div>
  )
}
