import type { ReactNode } from 'react'
import { AlertTriangle, Inbox } from 'lucide-react'
import { ApiClientError } from '@/api/client'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { verdictLabel } from '@/lib/format'
import { cn } from '@/lib/utils'

export function SeverityBadge({ severity }: { severity: string }) {
  const s = (severity || 'info').toLowerCase()
  if (s === 'critical' || s === 'high' || s === 'medium' || s === 'low') {
    return <Badge variant={s}>{s.charAt(0).toUpperCase() + s.slice(1)}</Badge>
  }
  return <Badge variant="secondary">Info</Badge>
}

export function StatusPill({ status }: { status?: string | null }) {
  const s = (status || 'unknown').toLowerCase()
  const cls = cn('inline-flex w-fit items-center gap-1.5 whitespace-nowrap rounded-full px-2.5 py-1 text-[11.5px] font-medium leading-tight', {
    'bg-primary/10 text-primary': s === 'running',
    'bg-verified/10 text-verified': ['done', 'verified', 'completed', 'approved', 'success', 'healthy'].includes(s),
    'bg-low/10 text-low': ['active', 'queued', 'in_progress', 'starting'].includes(s),
    'bg-medium/10 text-medium': ['scope denied', 'blocked', 'candidate', 'pending', 'paused', 'requires_approval', 'cannot_confirm', 'approval_required'].includes(s),
    'bg-critical/10 text-critical': ['failed', 'rejected', 'critical', 'retracted'].includes(s),
  })
  return (
    <span className={cn('bg-secondary text-muted-foreground', cls)}>
      <span className="size-1.5 rounded-full bg-current" aria-hidden="true" />
      {s.charAt(0).toUpperCase() + s.slice(1).replaceAll('_', ' ')}
    </span>
  )
}

export function RetestBadge({ status }: { status?: string | null }) {
  if (!status) return null
  if (status === 'still_reproducible') return <Badge variant="critical">Still reproducible</Badge>
  if (status === 'fixed') return <Badge variant="verified">Fixed</Badge>
  if (status === 'cannot_confirm') return <Badge className="border-amber-700 bg-amber-100 text-amber-950 dark:bg-amber-900 dark:text-amber-50">Cannot confirm</Badge>
  return <Badge variant="outline">{verdictLabel(status)}</Badge>
}

export function PageHeader({
  title,
  subtitle,
  actions,
}: {
  title: string
  subtitle?: string
  actions?: ReactNode
}) {
  return (
    <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
      <div className="min-w-0 break-words">
        <h1 className="text-[26px] font-semibold leading-tight tracking-[-0.04em] sm:text-[30px]">{title}</h1>
        {subtitle ? <p className="mt-1.5 text-sm text-muted-foreground">{subtitle}</p> : null}
      </div>
      {actions ? <div className="flex flex-wrap items-center gap-2">{actions}</div> : null}
    </div>
  )
}

export function EmptyState({
  title,
  description,
  actionLabel,
  onAction,
}: {
  title: string
  description?: string
  actionLabel?: string
  onAction?: () => void
}) {
  return (
    <div className="flex flex-col items-center justify-center rounded-lg border border-border bg-card px-6 py-14 text-center">
      <Inbox className="mb-4 size-12 rounded-lg border border-primary/15 bg-primary/10 p-3 text-primary" aria-hidden="true" />
      <h2 className="text-base font-semibold">{title}</h2>
      {description ? <p className="mt-1 max-w-md text-sm text-muted-foreground">{description}</p> : null}
      {actionLabel && onAction ? (
        <Button className="mt-4" onClick={onAction}>
          {actionLabel}
        </Button>
      ) : null}
    </div>
  )
}

export function ErrorBanner({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  const msg = error instanceof Error ? error.message : String(error || 'Unknown error')
  const cid = error instanceof ApiClientError ? error.correlationId : null
  return (
    <div role="alert" className="mb-4 flex flex-wrap items-center justify-between gap-3 rounded-md border border-critical/30 bg-critical/5 p-4 text-critical">
      <div className="flex min-w-0 items-start gap-2 text-sm [overflow-wrap:anywhere]">
        <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
        <div>
          <p className="font-medium">{msg}</p>
          {cid ? <p className="font-mono text-xs">Correlation ID: {cid}</p> : null}
        </div>
      </div>
      {onRetry ? (
        <Button variant="outline" size="sm" onClick={onRetry}>
          Retry
        </Button>
      ) : null}
    </div>
  )
}

export function LoadingBlock({ rows = 3 }: { rows?: number }) {
  return (
    <div role="status" className="space-y-3" aria-label="Loading content">
      {Array.from({ length: rows }).map((_, i) => (
        <Skeleton key={i} className="h-16 w-full" />
      ))}
    </div>
  )
}

export function JsonBlock({ value, maxHeight }: { value: unknown; maxHeight?: string }) {
  let text: string
  try {
    text = typeof value === 'string' ? value : JSON.stringify(value, null, 2)
  } catch {
    text = String(value)
  }
  return (
    <pre
      className="overflow-auto rounded-md border border-border bg-muted p-3 font-mono text-xs text-foreground"
      style={maxHeight ? { maxHeight } : { maxHeight: '360px' }}
    >
      {text}
    </pre>
  )
}
