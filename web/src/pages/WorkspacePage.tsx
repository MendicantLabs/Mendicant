import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { apiGet, apiRequest, type Page } from '@/api/client'
import type { TaskItem } from '@/api/types'
import { useToast } from '@/components/Toaster'
import { useAssessment } from '@/components/AssessmentContext'
import { EmptyState, PageHeader } from '@/components/ui/common'

interface WsEntry {
  path: string
  name: string
  is_dir: boolean
  size: number
}

export function WorkspaceBrowser({ taskId }: { taskId?: string }) {
  const [selected, setSelected] = useState<string | null>(null)
  const [preview, setPreview] = useState<string | null>(null)
  const { pushToast } = useToast()
  const qc = useQueryClient()

  const listQ = useQuery({
    queryKey: ['workspace', taskId || 'global'],
    queryFn: () => apiGet<Page<WsEntry> & { root: string }>(`/api/workspace${taskId ? `?task_id=${encodeURIComponent(taskId)}` : ''}`),
  })

  const openFile = async (path: string) => {
    setSelected(path)
    const data = await apiGet<{ content?: string; text?: string; path?: string }>(`/api/workspace/file?path=${encodeURIComponent(path)}${taskId ? `&task_id=${encodeURIComponent(taskId)}` : ''}`).catch(() => null)
    setPreview(data ? String(data.content ?? data.text ?? '') : '(Preview unavailable for binary or oversized file)')
  }

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-card p-3 text-xs">
        <span>Workspace root: <code className="font-mono">{listQ.data?.root || 'default'}</code></span>
        <label className="cursor-pointer rounded border border-border px-2.5 py-1 font-medium hover:bg-accent">
          Upload file
          <input
            type="file"
            className="sr-only"
            aria-label="Upload workspace file"
            onChange={(e) => {
              const file = e.target.files?.[0]
              if (!file) return
              const fd = new FormData()
              fd.append('file', file)
              apiRequest(`/api/workspace/upload${taskId ? `?task_id=${encodeURIComponent(taskId)}` : ''}`, { method: 'POST', rawBody: fd })
                .then(() => { void qc.invalidateQueries({ queryKey: ['workspace'] }); pushToast({ title: 'File uploaded', tone: 'success' }) })
                .catch((err) => pushToast({ title: 'Upload failed', description: err instanceof Error ? err.message : String(err), tone: 'error' }))
            }}
          />
        </label>
      </div>
      <div className="grid gap-3 md:grid-cols-2">
        <ul className="max-h-96 space-y-1 overflow-y-auto rounded-md border border-border bg-card p-2 text-sm">
          {(listQ.data?.items || []).map((f) => (
            <li key={f.path}>
              <button type="button" onClick={() => { if (!f.is_dir) void openFile(f.path) }} className={`w-full rounded px-2 py-1 text-left font-mono text-xs hover:bg-accent ${selected === f.path ? 'bg-accent' : ''}`}>
                {f.is_dir ? '[dir]' : '[file]'} {f.path} {!f.is_dir ? `(${f.size} B)` : ''}
              </button>
            </li>
          ))}
          {listQ.data && listQ.data.items.length === 0 ? <li className="p-3 text-xs text-muted-foreground">Workspace is empty.</li> : null}
        </ul>
        <div className="rounded-md border border-border bg-card p-3">
          <p className="mb-2 text-xs font-medium">Preview {selected ? `: ${selected}` : ''}</p>
          <pre className="max-h-80 overflow-auto whitespace-pre-wrap font-mono text-xs">{preview ?? 'Select a file on the left to preview its contents.'}</pre>
        </div>
      </div>
    </div>
  )
}

export function WorkspacePage() {
  const { selection, mode } = useAssessment()
  const tasksQ = useQuery({ queryKey: ['tasks', 'workspace-scope'], queryFn: () => apiGet<Page<TaskItem>>('/api/tasks?limit=200'), enabled: mode === 'assessment' })
  const name = tasksQ.data?.items.find((x) => x.id === selection)?.name || 'Selected assessment'
  return (
    <div className="space-y-4" data-testid="workspace-page">
      <PageHeader
        title="Workspace"
        subtitle={mode === 'all'
          ? 'Workspaces are isolated per assessment. Choose an assessment or Standalone above to browse files.'
          : mode === 'standalone'
            ? 'Explicit Standalone (unassigned) workspace selected'
            : `Workspace scoped to assessment: ${name}`}
      />
      {mode === 'all' ? (
        <EmptyState
          title="Select an assessment or Standalone workspace"
          description="All Assessments is an aggregate read-only context. To avoid mixing roots or writing to a default workspace by accident, pick a specific assessment or Standalone in the top selector."
        />
      ) : mode === 'standalone' ? (
        <WorkspaceBrowser key="standalone" taskId="standalone" />
      ) : (
        <WorkspaceBrowser key={selection} taskId={selection} />
      )}
    </div>
  )
}
