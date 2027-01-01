import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { apiGet } from '@/api/client'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/controls'
import { PageHeader } from '@/components/ui/common'

export function LogsPage() {
  const [level, setLevel] = useState('')
  const [q, setQ] = useState('')
  const [paused, setPaused] = useState(false)

  const logsQ = useQuery({
    queryKey: ['system', 'logs', level, q, paused],
    queryFn: () => apiGet<{ items: string[] }>(`/api/system/logs?lines=400${level ? `&level=${encodeURIComponent(level)}` : ''}${q ? `&q=${encodeURIComponent(q)}` : ''}`),
    refetchInterval: paused ? false : 5000,
  })

  const download = () => {
    const content = (logsQ.data?.items || []).join('\n') + '\n'
    const blob = new Blob([content], { type: 'text/plain;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = 'mendicant-redacted-logs.txt'
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(url)
  }

  return (
    <div className="space-y-4" data-testid="logs-page">
      <PageHeader
        title="System logs"
        subtitle="Redacted tail of app.log from /data/logs/app.log"
        actions={
          <>
            <Button variant="outline" size="sm" onClick={() => setPaused(!paused)}>{paused ? 'Resume live tail' : 'Pause live tail'}</Button>
            <Button variant="outline" size="sm" onClick={download}>Download redacted logs</Button>
          </>
        }
      />
      <div className="flex flex-wrap items-center gap-2 rounded-lg border border-border bg-card p-3">
        {['', 'DEBUG', 'INFO', 'WARN', 'ERROR'].map((lv) => (
          <Button key={lv || 'all'} size="sm" variant={level === lv ? 'default' : 'outline'} aria-pressed={level === lv} onClick={() => setLevel(lv)}>{lv || 'ALL'}</Button>
        ))}
        <label htmlFor="logs-filter-q" className="sr-only">Filter log text</label>
        <Input id="logs-filter-q" className="h-9 w-64" placeholder="Text filter..." value={q} onChange={(e) => setQ(e.target.value)} />
        <span className="text-xs text-muted-foreground">{paused ? 'Tail paused' : 'Live tail every 5s'}</span>
      </div>
      <div className="max-h-[65vh] overflow-auto rounded-lg bg-slate-950 p-4 font-mono text-xs leading-relaxed text-slate-100" data-testid="logs-viewer" role="log" aria-label="Application log tail">
        {(logsQ.data?.items || []).map((line, i) => (
          <div key={i} className={line.includes('ERROR') ? 'text-red-300' : line.includes('WARN') ? 'text-amber-200' : ''}>{line}</div>
        ))}
        {logsQ.data && logsQ.data.items.length === 0 ? <p className="text-slate-300">No log lines matched. On a host without an app.log file, container logs are available via `docker compose logs app`.</p> : null}
      </div>
    </div>
  )
}
