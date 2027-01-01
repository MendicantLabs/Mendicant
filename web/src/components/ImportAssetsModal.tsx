import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { apiGet, apiRequest, type Page } from '@/api/client'
import type { TaskItem } from '@/api/types'
import { useToast } from './Toaster'
import { Button } from './ui/button'
import { Field, Input, Select } from './ui/controls'
import { Modal } from './ui/modal'

export function ImportAssetsModal({
  open,
  onClose,
  defaultTaskId,
}: {
  open: boolean
  onClose: () => void
  defaultTaskId?: string
}) {
  const [file, setFile] = useState<File | null>(null)
  const [taskId, setTaskId] = useState(defaultTaskId || '')
  const [company, setCompany] = useState('')
  const [format, setFormat] = useState('')
  const [busy, setBusy] = useState(false)
  const { pushToast } = useToast()
  const qc = useQueryClient()

  const tasksQ = useQuery({ queryKey: ['tasks', 'import'], queryFn: () => apiGet<Page<TaskItem>>('/api/tasks?limit=200'), enabled: open })

  const submit = async () => {
    if (!file || busy) return
    setBusy(true)
    try {
      const fd = new FormData()
      fd.append('file', file)
      if (taskId) fd.append('task_id', taskId)
      if (company) fd.append('company', company)
      if (format) fd.append('format', format)
      const res = await apiRequest<{ imported?: number; created?: number; updated?: number; assets_created?: number }>('/api/assets/import', { method: 'POST', rawBody: fd })
      const count = res.imported ?? res.assets_created ?? res.created ?? 'done'
      pushToast({ title: 'Asset import complete', description: `Result: ${typeof count === 'number' ? `${count} assets` : JSON.stringify(res).slice(0, 120)}`, tone: 'success' })
      void qc.invalidateQueries({ queryKey: ['assets'] })
      void qc.invalidateQueries({ queryKey: ['task'] })
      onClose()
    } catch (err) {
      pushToast({ title: 'Import failed', description: err instanceof Error ? err.message : String(err), tone: 'error' })
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal open={open} onClose={onClose} title="Import assets">
      <div className="space-y-3 text-sm">
        <Field label="Asset file (nmap XML, Burp XML, nuclei JSONL, CSV, JSON)" htmlFor="asset-import-file" required hint="Format auto-detected from extension unless overridden below.">
          <Input id="asset-import-file" type="file" accept=".xml,.json,.jsonl,.csv,.txt" onChange={(e) => setFile(e.target.files?.[0] || null)} />
        </Field>
        <Field label="Format override (optional)" htmlFor="asset-import-format">
          <Select id="asset-import-format" value={format} onChange={(e) => setFormat(e.target.value)}>
            <option value="">Auto-detect from filename</option>
            <option value="nmap">nmap XML</option>
            <option value="burp">Burp XML</option>
            <option value="nuclei">nuclei JSONL</option>
            <option value="csv">CSV</option>
            <option value="json">JSON</option>
          </Select>
        </Field>
        {!defaultTaskId ? (
          <Field label="Attach to target task (optional)" htmlFor="asset-import-task">
            <Select id="asset-import-task" value={taskId} onChange={(e) => setTaskId(e.target.value)}>
              <option value="">Global asset graph only</option>
              {(tasksQ.data?.items || []).map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}
            </Select>
          </Field>
        ) : null}
        <Field label="Company label (optional)" htmlFor="asset-import-company">
          <Input id="asset-import-company" value={company} onChange={(e) => setCompany(e.target.value)} />
        </Field>
        <div className="flex justify-end gap-2">
          <Button variant="outline" onClick={onClose}>Cancel</Button>
          <Button disabled={!file || busy} onClick={submit}>{busy ? 'Importing...' : 'Import assets'}</Button>
        </div>
      </div>
    </Modal>
  )
}
