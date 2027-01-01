import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { apiGet, apiRequest, apiSend, type Page } from '@/api/client'
import { useToast } from '@/components/Toaster'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Field, Input, Select, Textarea } from '@/components/ui/controls'
import { EmptyState, ErrorBanner, JsonBlock, LoadingBlock, PageHeader } from '@/components/ui/common'
import { Modal } from '@/components/ui/modal'

interface SkillRow {
  name: string
  description?: string
  category?: string
  safety_class?: string
  trust: string
  origin?: string
  version?: string
}

interface InstructionalSkillRow {
  id: string
  skill_key: string
  name: string
  description: string
  content: string
  format: string
  origin: string
  source_filename?: string
  version: string
  trust: 'unreviewed' | 'reviewed' | 'quarantined'
  enabled: boolean
  size_bytes?: number
  created_at?: string | null
  updated_at?: string | null
}

interface SkillImportResult {
  kind: 'instructional_skill' | 'custom_tool'
  skill?: InstructionalSkillRow
  custom_tool?: { id: string; name: string }
  message?: string
}

interface SkillForm {
  name: string
  description: string
  version: string
  content: string
}

const emptyForm: SkillForm = { name: '', description: '', version: '', content: '' }

export function SkillsSettingsPage() {
  const qc = useQueryClient()
  const { pushToast } = useToast()

  // Existing executable tool governance state.
  const [trustFilter, setTrustFilter] = useState('')
  const [q, setQ] = useState('')
  const [reviewData, setReviewData] = useState<unknown | null>(null)

  // Instructional skill library state.
  const [libQText, setLibQText] = useState('')
  const [libTrust, setLibTrust] = useState('')
  const [libEnabled, setLibEnabled] = useState('')
  const [formOpen, setFormOpen] = useState(false)
  const [editingId, setEditingId] = useState<string | null>(null)
  const [form, setForm] = useState<SkillForm>(emptyForm)
  const [viewSkill, setViewSkill] = useState<InstructionalSkillRow | null>(null)
  const [deleteSkill, setDeleteSkill] = useState<InstructionalSkillRow | null>(null)
  const [importOpen, setImportOpen] = useState(false)
  const [importMode, setImportMode] = useState<'file' | 'paste'>('file')
  const [importFile, setImportFile] = useState<File | null>(null)
  const [pasteText, setPasteText] = useState('')
  const [pasteFormat, setPasteFormat] = useState('markdown')
  const [pasteFilename, setPasteFilename] = useState('')

  const skillsQ = useQuery({
    queryKey: ['skills', trustFilter, q],
    queryFn: () => apiGet<Page<SkillRow>>(`/api/skills?limit=200${trustFilter ? `&trust=${trustFilter}` : ''}${q ? `&q=${encodeURIComponent(q)}` : ''}`),
  })
  const sysQ = useQuery({ queryKey: ['settings', 'system'], queryFn: () => apiGet<Record<string, unknown>>('/api/settings/system') })

  const libParams = new URLSearchParams({ limit: '200' })
  if (libQText.trim()) libParams.set('q', libQText.trim())
  if (libTrust) libParams.set('trust', libTrust)
  if (libEnabled) libParams.set('enabled', libEnabled)
  const libUrl = `/api/skill-library?${libParams.toString()}`

  const libraryQ = useQuery({
    queryKey: ['skill-library', libQText, libTrust, libEnabled],
    queryFn: () => apiGet<Page<InstructionalSkillRow>>(libUrl),
  })

  const allItems = skillsQ.data?.items || []
  const libItems = libraryQ.data?.items || []

  const openCreate = () => {
    setEditingId(null)
    setForm(emptyForm)
    setFormOpen(true)
  }

  const openEdit = (s: InstructionalSkillRow) => {
    setEditingId(s.id)
    setForm({ name: s.name, description: s.description || '', version: s.version || '', content: s.content })
    setFormOpen(true)
  }

  const saveSkill = async () => {
    try {
      if (editingId) {
        await apiSend('PATCH', `/api/skill-library/${encodeURIComponent(editingId)}`, {
          name: form.name,
          description: form.description,
          version: form.version,
          content: form.content,
        })
        pushToast({ title: 'Skill updated', tone: 'success' })
      } else {
        await apiSend('POST', '/api/skill-library', {
          name: form.name,
          description: form.description,
          version: form.version,
          content: form.content,
        })
        pushToast({ title: 'Skill created (unreviewed, disabled)', tone: 'success' })
      }
      setFormOpen(false)
      void qc.invalidateQueries({ queryKey: ['skill-library'] })
    } catch (err) {
      pushToast({ title: 'Save skill failed', description: err instanceof Error ? err.message : String(err), tone: 'error' })
    }
  }

  const patchLibraryItem = (id: string, body: Record<string, unknown>, okMsg: string) =>
    apiSend('PATCH', `/api/skill-library/${encodeURIComponent(id)}`, body)
      .then(() => {
        void qc.invalidateQueries({ queryKey: ['skill-library'] })
        pushToast({ title: okMsg, tone: 'success' })
      })
      .catch((err) => pushToast({ title: 'Skill update failed', description: err instanceof Error ? err.message : String(err), tone: 'error' }))

  const removeSkill = async () => {
    if (!deleteSkill) return
    try {
      await apiSend('DELETE', `/api/skill-library/${encodeURIComponent(deleteSkill.id)}`)
      pushToast({ title: 'Skill deleted', tone: 'success' })
      setDeleteSkill(null)
      void qc.invalidateQueries({ queryKey: ['skill-library'] })
    } catch (err) {
      pushToast({ title: 'Delete failed', description: err instanceof Error ? err.message : String(err), tone: 'error' })
    }
  }

  const submitImport = async () => {
    try {
      let res: SkillImportResult
      if (importMode === 'file') {
        if (!importFile) {
          pushToast({ title: 'Choose a skill file first', tone: 'error' })
          return
        }
        const fd = new FormData()
        fd.append('file', importFile)
        res = await apiRequest<SkillImportResult>('/api/skill-library/import-file', { method: 'POST', rawBody: fd })
      } else {
        if (!pasteText.trim()) {
          pushToast({ title: 'Paste skill content first', tone: 'error' })
          return
        }
        const body: Record<string, unknown> = { content: pasteText, format: pasteFormat }
        if (pasteFilename.trim()) body.filename = pasteFilename.trim()
        res = await apiSend<SkillImportResult>('POST', '/api/skill-library/import', body)
      }
      if (res.kind === 'custom_tool') {
        pushToast({ title: 'Recognized as custom tool', description: res.message || 'Stored via custom tool registry instead of instructional skills.', tone: 'info' })
        void qc.invalidateQueries({ queryKey: ['skills'] })
        void qc.invalidateQueries({ queryKey: ['custom-tools'] })
      } else {
        pushToast({ title: 'Skill imported', description: 'Stored as unreviewed and disabled. Review content before enabling.', tone: 'success' })
        void qc.invalidateQueries({ queryKey: ['skill-library'] })
      }
      setImportOpen(false)
      setImportFile(null)
      setPasteText('')
      setPasteFilename('')
    } catch (err) {
      pushToast({ title: 'Import rejected', description: err instanceof Error ? err.message : String(err), tone: 'error' })
    }
  }

  return (
    <div className="space-y-6" data-testid="skills-settings-page">
      <PageHeader title="Skills &amp; trust governance" subtitle="Instructional skill library plus executable tool and MCP trust governance" />

      <section className="space-y-4 rounded-lg border border-border bg-card p-4" data-testid="skill-library-section">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="max-w-3xl">
            <h2 className="text-base font-semibold">Instructional skill library</h2>
            <p className="mt-1 text-xs text-muted-foreground">
              Reusable procedures, methodology, and reference material (SKILL.md, Markdown, JSON, YAML). Skills are not executable tools: in this release imported skills are never registered in the tool catalog and never injected into agent prompts. New skills start unreviewed and disabled.
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            <Button size="sm" variant="outline" onClick={openCreate} data-testid="add-skill-button">Add Skill</Button>
            <Button size="sm" onClick={() => setImportOpen(true)} data-testid="import-skill-button">Import Skill</Button>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2 rounded-md border border-border bg-muted/20 p-3">
          <Input
            aria-label="Search instructional skills"
            placeholder="Search skills by name, key, or description..."
            className="h-9 w-64"
            value={libQText}
            onChange={(e) => setLibQText(e.target.value)}
          />
          <Select aria-label="Filter instructional skills by trust" className="h-9 w-40 text-xs" value={libTrust} onChange={(e) => setLibTrust(e.target.value)}>
            <option value="">All trust statuses</option>
            <option value="unreviewed">unreviewed</option>
            <option value="reviewed">reviewed</option>
            <option value="quarantined">quarantined</option>
          </Select>
          <Select aria-label="Filter instructional skills by enabled status" className="h-9 w-36 text-xs" value={libEnabled} onChange={(e) => setLibEnabled(e.target.value)}>
            <option value="">Enabled + disabled</option>
            <option value="true">Enabled only</option>
            <option value="false">Disabled only</option>
          </Select>
          <span className="ml-auto text-xs text-muted-foreground">{libraryQ.data?.total ?? 0} skills</span>
        </div>

        {libraryQ.isLoading ? <LoadingBlock rows={2} /> : null}
        {libraryQ.error ? <ErrorBanner error={libraryQ.error} onRetry={() => void libraryQ.refetch()} /> : null}
        {!libraryQ.isLoading && libItems.length === 0 ? (
          <EmptyState title="No instructional skills found" description="Create a skill manually or import a SKILL.md, Markdown, JSON, or YAML file. Quarantined items stay visible here when filtered." />
        ) : null}

        {libItems.length > 0 ? (
          <div className="overflow-x-auto rounded-md border border-border">
            <table className="w-full text-left text-sm" data-testid="instructional-skills-table">
              <thead className="border-b border-border bg-muted/50 text-xs text-muted-foreground">
                <tr>
                  <th className="px-3 py-2">Name &amp; key</th>
                  <th className="px-3 py-2">Origin &amp; version</th>
                  <th className="px-3 py-2">Trust &amp; review</th>
                  <th className="px-3 py-2">Enabled</th>
                  <th className="px-3 py-2">Actions</th>
                </tr>
              </thead>
              <tbody>
                {libItems.map((s) => (
                  <tr key={s.id} className="border-b border-border last:border-0 align-top" data-testid={`skill-library-row-${s.id}`}>
                    <td className="max-w-sm px-3 py-2.5">
                      <p className="font-medium">{s.name}</p>
                      <p className="font-mono text-[11px] text-muted-foreground">{s.skill_key} · {s.format}</p>
                      <p className="mt-0.5 line-clamp-2 text-xs text-muted-foreground">{s.description || 'No description'}</p>
                    </td>
                    <td className="px-3 py-2.5 text-xs">
                      <p className="font-medium">{s.origin}</p>
                      {s.source_filename ? <p className="font-mono text-[11px] text-muted-foreground">{s.source_filename}</p> : null}
                      <p className="text-muted-foreground">{s.version ? `v${s.version}` : 'No version'}</p>
                    </td>
                    <td className="px-3 py-2.5">
                      <Select
                        aria-label={`Library trust for ${s.name}`}
                        className="h-8 w-32 text-xs"
                        value={s.trust}
                        onChange={(e) => patchLibraryItem(s.id, { trust: e.target.value }, `Trust updated to ${e.target.value}`)}
                      >
                        <option value="unreviewed">unreviewed</option>
                        <option value="reviewed">reviewed</option>
                        <option value="quarantined">quarantined</option>
                      </Select>
                    </td>
                    <td className="px-3 py-2.5 text-xs">
                      <Badge variant={s.enabled ? 'verified' : 'secondary'}>{s.enabled ? 'Enabled' : 'Disabled'}</Badge>
                      <Button
                        size="sm"
                        variant="ghost"
                        className="mt-1 block h-7 px-2 text-xs"
                        aria-label={`${s.enabled ? 'Disable' : 'Enable'} skill ${s.name}`}
                        onClick={() => patchLibraryItem(s.id, { enabled: !s.enabled }, s.enabled ? 'Skill disabled' : 'Skill enabled (reference library only)')}
                      >
                        {s.enabled ? 'Disable' : 'Enable'}
                      </Button>
                    </td>
                    <td className="px-3 py-2.5">
                      <div className="flex flex-wrap gap-1">
                        <Button size="sm" variant="outline" onClick={() => setViewSkill(s)}>View Skill</Button>
                        <Button size="sm" variant="outline" onClick={() => openEdit(s)}>Edit Skill</Button>
                        <Button size="sm" variant="ghost" onClick={() => setDeleteSkill(s)}>Delete Skill</Button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}
      </section>

      <section className="space-y-4 rounded-lg border border-border p-4" data-testid="tool-governance-section">
        <div>
          <h2 className="text-base font-semibold">Executable tools, MCP integrations &amp; quarantine</h2>
          <p className="mt-1 text-xs text-muted-foreground">Trust governance for executable tool catalog entries. Quarantined and blocked entries stay listed here for review even though agents cannot see or invoke them.</p>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-card p-4">
          <div className="flex flex-wrap gap-2 text-xs">
            {(['builtin', 'reviewed', 'unreviewed', 'quarantined'] as const).map((k) => (
              <Badge key={k} variant={k === 'quarantined' ? 'destructive' : k === 'reviewed' || k === 'builtin' ? 'verified' : 'secondary'}>
                {k}: {allItems.filter((s) => s.trust === k).length}
              </Badge>
            ))}
          </div>
          <div className="max-w-md">
            <label className="flex items-center gap-2 text-sm font-medium">
              <input type="checkbox" checked={Boolean(sysQ.data?.block_unreviewed_skills)} onChange={(e) => apiSend('PUT', '/api/settings/system', { block_unreviewed_skills: e.target.checked }).then(() => { void qc.invalidateQueries({ queryKey: ['settings', 'system'] }); void qc.invalidateQueries({ queryKey: ['skills'] }) })} className="h-4 w-4" />
              Block unreviewed skills
            </label>
            <p className="mt-1 text-xs text-muted-foreground">Quarantined tools are always blocked and hidden from agent tool lists, but remain visible to operators here.</p>
          </div>
        </div>

        <div className="flex flex-wrap gap-3 rounded-lg border border-border bg-card p-3">
          <label htmlFor="skill-q" className="sr-only">Filter tools by name or description</label>
          <Input id="skill-q" className="h-9 w-64" placeholder="Filter by name..." value={q} onChange={(e) => setQ(e.target.value)} />
          <Select aria-label="Filter skills by trust" className="h-9 w-40 text-xs" value={trustFilter} onChange={(e) => setTrustFilter(e.target.value)}>
            <option value="">All trust levels</option>
            <option value="builtin">builtin</option><option value="reviewed">reviewed</option><option value="unreviewed">unreviewed</option><option value="quarantined">quarantined</option>
          </Select>
          <Button size="sm" variant="outline" className="h-9" onClick={() => apiSend('POST', '/api/skills/review', {}).then(setReviewData).catch((e) => pushToast({ title: 'Review failed', description: String(e), tone: 'error' }))}>Review diff</Button>
          <Button size="sm" variant="ghost" className="h-9" onClick={() => apiSend('POST', '/api/skills/document', {}).then(() => pushToast({ title: 'Governance ledger documented', tone: 'success' })).catch((e) => pushToast({ title: 'Document failed', description: String(e), tone: 'error' }))}>Document</Button>
        </div>

        {skillsQ.isLoading ? <LoadingBlock /> : null}
        {skillsQ.error ? <ErrorBanner error={skillsQ.error} onRetry={() => void skillsQ.refetch()} /> : null}

        <div className="overflow-x-auto rounded-lg border border-border bg-card">
          <table className="w-full text-left text-sm">
            <thead className="border-b border-border bg-muted/50 text-xs text-muted-foreground"><tr><th className="px-3 py-2">Name</th><th className="px-3 py-2">Category</th><th className="px-3 py-2">Origin</th><th className="px-3 py-2">Trust</th></tr></thead>
            <tbody>
              {allItems.map((s) => (
                <tr key={s.name} className="border-b border-border last:border-0">
                  <td className="px-3 py-2"><p className="font-medium">{s.name}</p><p className="max-w-md truncate text-xs text-muted-foreground">{s.description || ''}</p></td>
                  <td className="px-3 py-2 text-xs">{s.category || s.safety_class || '-'}</td>
                  <td className="px-3 py-2 text-xs">{s.origin || '-'}</td>
                  <td className="px-3 py-2">
                    <Select aria-label={`Trust for ${s.name}`} className="h-8 w-32 text-xs" value={s.trust} onChange={(e) => {
                      const trust = e.target.value
                      apiSend('POST', `/api/skills/${encodeURIComponent(s.name)}/trust`, { trust })
                        .then(() => {
                          void qc.invalidateQueries({ queryKey: ['skills'] })
                          pushToast({ title: trust === 'quarantined' ? 'Tool quarantined: hidden from agents and blocked at execution' : `Trust updated: ${trust}`, tone: trust === 'quarantined' ? 'info' : 'success' })
                        })
                        .catch((err) => pushToast({ title: 'Trust update failed', description: String(err), tone: 'error' }))
                    }}>
                      {['builtin', 'reviewed', 'unreviewed', 'quarantined'].map((t) => <option key={t} value={t}>{t}</option>)}
                    </Select>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <Modal open={formOpen} onClose={() => setFormOpen(false)} title={editingId ? 'Edit Skill' : 'Add Skill'} wide>
        <div className="space-y-3 text-sm">
          <Field label="Name" htmlFor="skill-form-name" required><Input id="skill-form-name" value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} maxLength={200} /></Field>
          <Field label="Description" htmlFor="skill-form-desc"><Input id="skill-form-desc" value={form.description} onChange={(e) => setForm({ ...form, description: e.target.value })} maxLength={8000} /></Field>
          <Field label="Version (optional)" htmlFor="skill-form-version"><Input id="skill-form-version" value={form.version} onChange={(e) => setForm({ ...form, version: e.target.value })} maxLength={64} /></Field>
          <Field label="Instructional content" htmlFor="skill-form-content" hint="Plain reference instructions only. Never executed and never injected into prompts."><Textarea id="skill-form-content" rows={10} value={form.content} onChange={(e) => setForm({ ...form, content: e.target.value })} /></Field>
          <div className="flex justify-end gap-2">
            <Button variant="outline" onClick={() => setFormOpen(false)}>Cancel</Button>
            <Button onClick={() => void saveSkill()} disabled={!form.name.trim() || !form.content.trim()}>Save Skill</Button>
          </div>
        </div>
      </Modal>

      <Modal open={importOpen} onClose={() => setImportOpen(false)} title="Import Skill" wide>
        <div className="space-y-3 text-sm">
          <div className="flex gap-2" role="group" aria-label="Import method">
            <Button size="sm" variant={importMode === 'file' ? 'default' : 'outline'} onClick={() => setImportMode('file')}>Upload file</Button>
            <Button size="sm" variant={importMode === 'paste' ? 'default' : 'outline'} onClick={() => setImportMode('paste')}>Paste content</Button>
          </div>
          {importMode === 'file' ? (
            <Field label="Skill file (.md, SKILL.md, .json, .yaml, .yml, max 1 MiB)" htmlFor="skill-import-file">
              <input id="skill-import-file" type="file" accept=".md,.markdown,.json,.yaml,.yml" className="block w-full text-xs" onChange={(e) => setImportFile(e.target.files?.[0] || null)} />
            </Field>
          ) : (
            <>
              <div className="grid gap-3 sm:grid-cols-2">
                <Field label="Format" htmlFor="skill-paste-format">
                  <Select id="skill-paste-format" value={pasteFormat} onChange={(e) => setPasteFormat(e.target.value)}>
                    <option value="markdown">Markdown / SKILL.md</option>
                    <option value="json">JSON skill definition</option>
                    <option value="yaml">YAML skill definition</option>
                  </Select>
                </Field>
                <Field label="Filename hint (optional)" htmlFor="skill-paste-filename">
                  <Input id="skill-paste-filename" placeholder="SKILL.md" value={pasteFilename} onChange={(e) => setPasteFilename(e.target.value)} />
                </Field>
              </div>
              <Field label="Paste skill content" htmlFor="skill-paste-body">
                <Textarea id="skill-paste-body" rows={10} value={pasteText} onChange={(e) => setPasteText(e.target.value)} placeholder={'---\nname: Example skill\ndescription: Optional description\n---\n# Steps\n...'} />
              </Field>
            </>
          )}
          <p className="text-xs text-muted-foreground">Imports start unreviewed and disabled. YAML uses safe parsing. Credentials or secrets are rejected. Custom tool definitions (with executable and argv_template) are delegated to the custom tool registry.</p>
          <div className="flex justify-end gap-2">
            <Button variant="outline" onClick={() => setImportOpen(false)}>Cancel</Button>
            <Button onClick={() => void submitImport()}>Import</Button>
          </div>
        </div>
      </Modal>

      <Modal open={viewSkill !== null} onClose={() => setViewSkill(null)} title={viewSkill ? `View Skill: ${viewSkill.name}` : 'View Skill'} wide>
        {viewSkill ? (
          <div className="space-y-3 text-xs">
            <div className="grid gap-2 sm:grid-cols-2">
              <p><strong>Key:</strong> <code className="font-mono">{viewSkill.skill_key}</code></p>
              <p><strong>Version:</strong> {viewSkill.version || '-'}</p>
              <p><strong>Origin:</strong> {viewSkill.origin}{viewSkill.source_filename ? ` (${viewSkill.source_filename})` : ''}</p>
              <p><strong>Format:</strong> {viewSkill.format} · <strong>Trust:</strong> {viewSkill.trust} · <strong>Enabled:</strong> {String(viewSkill.enabled)}</p>
            </div>
            <p className="text-sm">{viewSkill.description || 'No description'}</p>
            <pre className="max-h-[50vh] overflow-auto whitespace-pre-wrap rounded-md border border-border bg-background p-3 font-mono text-xs" data-testid="view-skill-content">{viewSkill.content}</pre>
          </div>
        ) : null}
      </Modal>

      <Modal open={deleteSkill !== null} onClose={() => setDeleteSkill(null)} title="Delete Skill">
        <div className="space-y-3 text-sm">
          <p>Delete instructional skill <strong>{deleteSkill?.name}</strong>? This removes the stored library content. It never affects builtin, custom, or MCP tools.</p>
          <div className="flex justify-end gap-2">
            <Button variant="outline" onClick={() => setDeleteSkill(null)}>Cancel</Button>
            <Button variant="destructive" onClick={() => void removeSkill()}>Delete permanently</Button>
          </div>
        </div>
      </Modal>

      <Modal open={reviewData !== null} onClose={() => setReviewData(null)} title="Catalog skill review diff" wide>
        <JsonBlock value={reviewData} />
      </Modal>
    </div>
  )
}
