import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { apiGet, apiSend, triggerDownload } from '@/api/client'
import { useTheme, type Theme } from '@/components/Theme'
import { useToast } from '@/components/Toaster'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Field, Input, Select } from '@/components/ui/controls'
import { JsonBlock, PageHeader } from '@/components/ui/common'
import { Modal } from '@/components/ui/modal'

interface SystemSettings {
  theme: string
  max_running_tasks: number
  log_level: string
  block_unreviewed_skills: boolean
  budget_defaults: Record<string, unknown>
  report_defaults: Record<string, unknown>
  planner_fallback_tick_s: number
  planner_debounce_s: number
  brand_name: string
}

interface BackupRow { filename?: string; name?: string; size_bytes?: number; size?: number; created_at?: string }

export function SystemSettingsPage() {
  const qc = useQueryClient()
  const { theme, setTheme } = useTheme()
  const { pushToast } = useToast()
  const [brand, setBrand] = useState('')
  const [restoreOpen, setRestoreOpen] = useState(false)
  const [restoreText, setRestoreText] = useState('')

  const sysQ = useQuery({ queryKey: ['settings', 'system'], queryFn: () => apiGet<SystemSettings>('/api/settings/system') })
  const verQ = useQuery({ queryKey: ['system', 'version'], queryFn: () => apiGet<Record<string, unknown>>('/api/system/version') })
  const proxyQ = useQuery({ queryKey: ['settings', 'proxy'], queryFn: () => apiGet<Record<string, unknown>>('/api/settings/proxy') })
  const backupsQ = useQuery({ queryKey: ['backups'], queryFn: () => apiGet<{ items: BackupRow[] }>('/api/backups') })

  const sys = sysQ.data
  const put = (body: Record<string, unknown>, label: string) => {
    apiSend('PUT', '/api/settings/system', body)
      .then(() => { void qc.invalidateQueries({ queryKey: ['settings', 'system'] }); void qc.invalidateQueries({ queryKey: ['public-ui'] }); pushToast({ title: `${label} saved`, tone: 'success' }) })
      .catch((e) => pushToast({ title: 'Save failed', description: e instanceof Error ? e.message : String(e), tone: 'error' }))
  }

  const repDefaults = sys?.report_defaults || {}
  const curRedact = repDefaults.redact_secrets !== false
  const curCand = Boolean(repDefaults.include_unverified_candidates)

  return (
    <div className="space-y-5" data-testid="system-settings-page">
      <PageHeader title="System settings" subtitle="Version, execution policy, proxy, scope safety, backups, appearance and account" />

      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader><CardTitle>Version &amp; system health</CardTitle><CardDescription>Alembic, SQLite, runtime and health status</CardDescription></CardHeader>
          <CardContent className="space-y-3 text-xs">
            <JsonBlock value={verQ.data || {}} maxHeight="220px" />
            <p className="text-muted-foreground">Upgrade command: run <code className="font-mono">./install.sh --update</code> (backs up first, rebuilds, restarts) or <code className="font-mono">docker compose pull && docker compose up -d</code>.</p>
            <Button size="sm" variant="outline" onClick={() => pushToast({ title: 'Release check', description: 'Self-update is disabled inside containers by design; compare with GitHub releases manually.', tone: 'info' })}>Check for updates</Button>
          </CardContent>
        </Card>

        <Card>
          <CardHeader><CardTitle>Assessment execution policy</CardTitle><CardDescription>Single-active assessment model</CardDescription></CardHeader>
          <CardContent className="space-y-2 text-sm">
            <p className="text-xs text-muted-foreground">Mendicant runs at most one assessment at a time. Pausing, completing, or stopping the active assessment safely allows another to start or resume. Configure worker concurrency (1-16) on each assessment.</p>
          </CardContent>
        </Card>

        <Card>
          <CardHeader><CardTitle>Proxy &amp; traffic capture</CardTitle></CardHeader>
          <CardContent className="space-y-3 text-sm">
            <label className="flex items-center gap-2 text-xs"><input type="checkbox" checked={Boolean(proxyQ.data?.proxy_enabled)} onChange={(e) => apiSend('PUT', '/api/settings/proxy', { proxy_enabled: e.target.checked }).then(() => void qc.invalidateQueries({ queryKey: ['settings', 'proxy'] }))} className="h-4 w-4" />Proxy recording enabled</label>
            <label className="flex items-center gap-2 text-xs"><input type="checkbox" checked={Boolean(proxyQ.data?.proxy_auto_bind)} onChange={(e) => apiSend('PUT', '/api/settings/proxy', { proxy_auto_bind: e.target.checked }).then(() => void qc.invalidateQueries({ queryKey: ['settings', 'proxy'] }))} className="h-4 w-4" />Auto-bind HTTP traffic to new findings</label>
            <p className="text-xs text-muted-foreground">Auto-bind can increase token and DB usage. Outbound proxy URL: {String(proxyQ.data?.proxy_outbound || 'none')}</p>
            <a href="/api/proxy/ca.crt" download className="inline-block rounded border border-border px-3 py-1.5 text-xs font-medium hover:bg-accent">Download MITM CA certificate</a>
          </CardContent>
        </Card>

        <Card>
          <CardHeader><CardTitle>Scope &amp; safety</CardTitle></CardHeader>
          <CardContent className="space-y-3 text-xs">
            <label className="flex items-center gap-2"><input type="checkbox" checked={Boolean(sys?.block_unreviewed_skills)} onChange={(e) => put({ block_unreviewed_skills: e.target.checked }, 'Skill policy')} className="h-4 w-4" />Block unreviewed skills</label>
            <Field label="Log level" htmlFor="sys-loglevel"><Select id="sys-loglevel" value={sys?.log_level || 'INFO'} onChange={(e) => put({ log_level: e.target.value }, 'Log level')}><option value="DEBUG">DEBUG</option><option value="INFO">INFO</option><option value="WARNING">WARNING</option><option value="ERROR">ERROR</option></Select></Field>
          </CardContent>
        </Card>

        <Card>
          <CardHeader><CardTitle>Report &amp; export defaults</CardTitle></CardHeader>
          <CardContent className="space-y-2 text-xs">
            <label className="flex items-center gap-2"><input type="checkbox" checked={curRedact} onChange={(e) => put({ report_defaults: { ...repDefaults, redact_secrets: e.target.checked } }, 'Report defaults')} className="h-4 w-4" />Default redact secrets on report export</label>
            <label className="flex items-center gap-2"><input type="checkbox" checked={curCand} onChange={(e) => put({ report_defaults: { ...repDefaults, include_unverified_candidates: e.target.checked } }, 'Report defaults')} className="h-4 w-4" />Default include unverified candidates (off recommended)</label>
          </CardContent>
        </Card>

        <Card>
          <CardHeader><CardTitle>Backup &amp; restore</CardTitle></CardHeader>
          <CardContent className="space-y-2 text-xs">
            <Button size="sm" onClick={() => apiSend('POST', '/api/system/backup', {}).then(() => { void qc.invalidateQueries({ queryKey: ['backups'] }); pushToast({ title: 'Backup created', tone: 'success' }) }).catch((e) => pushToast({ title: 'Backup failed', description: String(e), tone: 'error' }))}>Create backup now</Button>
            <ul className="space-y-1">
              {(backupsQ.data?.items || []).map((b) => {
                const fname = String(b.filename || b.name || '')
                return <li key={fname} className="flex items-center justify-between gap-2 rounded border border-border p-1.5"><span className="truncate font-mono">{fname}</span><Button size="sm" variant="ghost" onClick={() => triggerDownload(`/api/backups/${encodeURIComponent(fname)}/download`, fname)}>Download</Button></li>
              })}
            </ul>
            <Button size="sm" variant="outline" onClick={() => setRestoreOpen(true)}>Restore backup (maintenance restart)</Button>
            <p className="text-muted-foreground">Offline fallback: <code className="font-mono">scripts/offline_backup_restore.py</code> (stdlib-only, server stopped)</p>
          </CardContent>
        </Card>

        <Card className="lg:col-span-2">
          <CardHeader><CardTitle>Appearance &amp; brand</CardTitle></CardHeader>
          <CardContent className="grid gap-4 sm:grid-cols-2">
            <Field label="Theme" htmlFor="sys-theme">
              <Select id="sys-theme" value={theme} onChange={(e) => {
                const value = e.target.value as Theme
                setTheme(value)
                put({ theme: value }, 'Theme')
              }}>
                <option value="light">Light</option><option value="dark">Dark</option><option value="system">System</option>
              </Select>
            </Field>
            <div className="space-y-1.5">
              <Field label="Brand name" htmlFor="brand-name-input"><Input id="brand-name-input" value={brand || sys?.brand_name || ''} onChange={(e) => setBrand(e.target.value)} maxLength={64} /></Field>
              <Button size="sm" disabled={!(brand || sys?.brand_name)} onClick={() => { put({ brand_name: brand || sys?.brand_name || 'Mendicant' }, 'Brand name'); setBrand('') }}>Save brand name</Button>
            </div>
            <div className="sm:col-span-2"><Badge variant="outline">Single admin account (loopback default)</Badge></div>
          </CardContent>
        </Card>
      </div>

      <Modal open={restoreOpen} onClose={() => setRestoreOpen(false)} title="Restore backup warning">
        <div className="space-y-3 text-sm">
          <p>Restoring a backup replaces current database state and may restart services into maintenance mode. Type <code className="font-mono">RESTORE</code> to continue.</p>
          <Field label="Confirmation text" htmlFor="restore-confirm"><Input id="restore-confirm" value={restoreText} onChange={(e) => setRestoreText(e.target.value)} /></Field>
          <div className="flex justify-end gap-2">
            <Button variant="outline" onClick={() => setRestoreOpen(false)}>Cancel</Button>
            <Button variant="destructive" disabled={restoreText !== 'RESTORE'} onClick={() => pushToast({ title: 'Run an offline verified restore', description: 'The restore endpoint needs the archive already present in the server backups directory; for an archive elsewhere, run scripts/offline_backup_restore.py restore with the server stopped.', tone: 'info' })}>Proceed</Button>
          </div>
        </div>
      </Modal>
    </div>
  )
}
