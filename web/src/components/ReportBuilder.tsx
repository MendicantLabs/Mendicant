import { FileChartColumn, FileDown, FolderOpen } from 'lucide-react'
import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { apiGet, apiSend, triggerDownload, type Page } from '@/api/client'
import type { TaskItem } from '@/api/types'
import { fmtTime } from '@/lib/format'
import { useToast } from './Toaster'
import { Button } from './ui/button'
import { Card, CardContent, CardHeader, CardTitle } from './ui/card'
import { Field, Input, Select } from './ui/controls'

interface ReportResult {
  report_id: string
  filename: string
  download_url: string
  sha256: string
  size_bytes: number
  redacted: boolean
}

interface ReportListItem {
  report_id: string
  filename: string
  download_url: string
  created_at?: string | null
  size_bytes?: number
  redacted?: boolean
}

export function ReportBuilder({ defaultTaskId }: { defaultTaskId?: string }) {
  const [scopeType, setScopeType] = useState<'all' | 'task' | 'selected'>(defaultTaskId ? 'task' : 'all')
  const [taskId, setTaskId] = useState(defaultTaskId || '')
  const [findingIds, setFindingIds] = useState('')
  const [format, setFormat] = useState('markdown')
  const [includeCandidates, setIncludeCandidates] = useState(false)
  const [includeHar, setIncludeHar] = useState(false)
  const [redact, setRedact] = useState(true)
  const [llmSummary, setLlmSummary] = useState(false)
  const [client, setClient] = useState('')
  const [result, setResult] = useState<ReportResult | null>(null)
  const [busy, setBusy] = useState(false)
  const { pushToast } = useToast()
  const qc = useQueryClient()

  const tasksQ = useQuery({ queryKey: ['tasks', 'report-options'], queryFn: () => apiGet<Page<TaskItem>>('/api/tasks') })
  const reportsQ = useQuery({ queryKey: ['reports'], queryFn: () => apiGet<{ items: ReportListItem[] }>('/api/reports') })

  const generate = async () => {
    setBusy(true)
    try {
      const scope: Record<string, unknown> = { type: scopeType }
      if (scopeType === 'task') scope.task_id = taskId || defaultTaskId
      if (scopeType === 'selected') scope.finding_ids = findingIds.split(/[\s,]+/).filter(Boolean)
      const res = await apiSend<ReportResult>('POST', '/api/reports/generate', {
        scope,
        format,
        include_unverified_candidates: includeCandidates,
        include_traffic_har: includeHar,
        redact_secrets: redact,
        write_executive_summary_llm: llmSummary,
        client: client || undefined,
      })
      setResult(res)
      void qc.invalidateQueries({ queryKey: ['reports'] })
      pushToast({ title: 'Report generated', description: res.filename, tone: 'success' })
    } catch (err) {
      pushToast({ title: 'Report generation failed', description: err instanceof Error ? err.message : String(err), tone: 'error' })
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="grid gap-4 lg:grid-cols-2">
      <Card>
        <CardHeader><CardTitle className="flex items-center gap-2"><FileChartColumn className="text-primary" size={18} />Report builder</CardTitle></CardHeader>
        <CardContent className="space-y-4">
          <Field label="Report scope" htmlFor="report-scope">
            <Select id="report-scope" value={scopeType} onChange={(e) => setScopeType(e.target.value as typeof scopeType)}>
              <option value="all">All verified findings</option>
              <option value="task">Single assessment</option>
              <option value="selected">Selected finding IDs</option>
            </Select>
          </Field>
          {scopeType === 'task' ? (
            <Field label="Assessment" htmlFor="report-task">
              <Select id="report-task" value={taskId || defaultTaskId || ''} onChange={(e) => setTaskId(e.target.value)}>
                <option value="">Select an assessment</option>
                {(tasksQ.data?.items || []).map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}
              </Select>
            </Field>
          ) : null}
          {scopeType === 'selected' ? (
            <Field label="Finding IDs (comma separated)" htmlFor="report-fids">
              <Input id="report-fids" value={findingIds} onChange={(e) => setFindingIds(e.target.value)} />
            </Field>
          ) : null}
          <Field label="Format" htmlFor="report-format">
            <Select id="report-format" value={format} onChange={(e) => setFormat(e.target.value)}>
              {['markdown', 'html', 'pdf', 'json', 'csv', 'zip'].map((f) => <option key={f} value={f}>{f.toUpperCase()}</option>)}
            </Select>
          </Field>
          <Field label="Client or company (optional)" htmlFor="report-client">
            <Input id="report-client" value={client} onChange={(e) => setClient(e.target.value)} />
          </Field>
          <div className="space-y-3 border-y py-4 text-[13px]">
            {[
              { id: 'rep-cand', label: 'Include candidates marked as unverified', val: includeCandidates, set: setIncludeCandidates },
              { id: 'rep-har', label: 'Include the traffic HAR file in the ZIP', val: includeHar, set: setIncludeHar },
              { id: 'rep-redact', label: 'Redact secrets', val: redact, set: setRedact },
              { id: 'rep-llm', label: 'Request an executive summary from the language model', val: llmSummary, set: setLlmSummary },
            ].map((item) => (
              <div key={item.id} className="flex items-center gap-2">
                <input id={item.id} type="checkbox" checked={item.val} onChange={(e) => item.set(e.target.checked)} className="h-4 w-4 shrink-0" />
                <label htmlFor={item.id}>{item.label}</label>
              </div>
            ))}
          </div>
          {!redact ? (
            <p role="note" className="rounded-md border border-amber-600 bg-amber-50 p-2 text-xs text-amber-950 dark:bg-amber-950 dark:text-amber-50">
              The audit log records exports with unredacted secrets.
            </p>
          ) : null}
          <Button className="gap-2" onClick={generate} disabled={busy || (scopeType === 'task' && !(taskId || defaultTaskId))} data-testid="generate-report-button">
            <FileDown size={16} />{busy ? 'Generating…' : 'Generate report'}
          </Button>
          {result ? (
            <div className="rounded-md border border-emerald-700 bg-emerald-50 p-3 text-sm text-emerald-950 dark:bg-emerald-950 dark:text-emerald-50" data-testid="report-result">
              <p className="font-semibold">Report ready: {result.filename}</p>
              <p className="font-mono text-xs">SHA-256: {result.sha256.slice(0, 24)}... · {result.size_bytes} bytes</p>
              <Button size="sm" className="mt-2" onClick={() => triggerDownload(result.download_url, result.filename)}>
                Download report
              </Button>
            </div>
          ) : null}
        </CardContent>
      </Card>

      <Card>
        <CardHeader><CardTitle className="flex items-center gap-2"><FolderOpen className="text-primary" size={18} />Generated reports</CardTitle></CardHeader>
        <CardContent className="space-y-2">
          {(reportsQ.data?.items || []).length === 0 ? (
            <div className="grid place-items-center gap-2 py-14 text-center sm:py-28">
              <FileChartColumn className="mb-2 size-14 rounded-xl border bg-muted p-3.5 text-muted-foreground" />
              <h3 className="text-sm font-semibold">No reports yet</h3>
              <p className="max-w-60 text-[13px] text-muted-foreground">Generated reports will appear here for download.</p>
            </div>
          ) : (
            (reportsQ.data?.items || []).map((r) => (
              <div key={r.report_id} className="flex items-center justify-between gap-2 rounded-md border border-border p-2 text-sm">
                <div className="min-w-0">
                  <p className="truncate font-mono text-xs">{r.filename}</p>
                  <p className="text-xs text-muted-foreground">{fmtTime(r.created_at)}</p>
                </div>
                <Button size="sm" variant="outline" onClick={() => triggerDownload(r.download_url, r.filename)}>Download</Button>
              </div>
            ))
          )}
        </CardContent>
      </Card>
    </div>
  )
}
