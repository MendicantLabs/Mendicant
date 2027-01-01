import { useId, useState } from 'react'
import { Link } from 'react-router-dom'
import { ArrowUpRight, ChartNoAxesCombined } from 'lucide-react'
import type { DashboardSummary } from '@/api/types'
import { Card } from '@/components/ui/card'
import { cn } from '@/lib/utils'

const fmtDay = new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' })
const compact = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 })
type Day = DashboardSummary['token_series'][number]
const seriesKeys = [
  { field: 'input_tokens', label: 'Input', tone: 'text-primary' },
  { field: 'output_tokens', label: 'Output', tone: 'text-violet' },
] as const

// Smooth each segment without overshooting the measured daily totals.
function line(values: number[]) {
  const dx = 600 / Math.max(1, values.length - 1)
  const slopes = values.map((n, i) => {
    const a = n - (values[i - 1] ?? n)
    const b = (values[i + 1] ?? n) - n
    return a * b > 0 ? 2 * a * b / (a + b) : 0
  })
  return values.map((n, i) => i === 0 ? 'M0 ' + n :
    `C${(i - 2 / 3) * dx} ${values[i - 1] + slopes[i - 1] / 3} ${(i - 1 / 3) * dx} ${n - slopes[i] / 3} ${i * dx} ${n}`
  ).join(' ')
}

export function TokenChart({ series }: { series: Day[] }) {
  const id = useId()
  const [cursor, setCursor] = useState<number | null>(null)
  const max = Math.max(0, ...series.flatMap((d) => [d.input_tokens, d.output_tokens]))
  if (!max) {
    return (
      <div className="grid h-[212px] place-content-center justify-items-center gap-2 text-center text-sm text-muted-foreground">
        <ChartNoAxesCombined className="mb-1 size-7" />
        <p>No token usage in this period</p>
      </div>
    )
  }
  const step = 10 ** Math.floor(Math.log10(max / 4))
  const limit = Math.ceil(max / (4 * step)) * step * 4
  const dates = series.map((d) => fmtDay.format(new Date(d.date)))
  const last = series.length - 1
  const count = Math.min(last, 6)
  const pos = (i: number) => i / Math.max(last, 1) * 100 + '%'
  const day = cursor === null ? null : series[cursor]
  const total = (field: 'input_tokens' | 'output_tokens') => series.reduce((acc, d) => acc + d[field], 0)
  return (
    <div>
      <div className="mb-6 flex flex-wrap gap-x-5 gap-y-2 text-xs">
        {seriesKeys.map(({ field, label, tone }) => (
          <span key={field} className="inline-flex items-center gap-2 text-muted-foreground" title={total(field).toLocaleString() + ' tokens'}>
            <span className={cn('size-2 rounded-full bg-current', tone)} />
            {label}<span className="font-medium tabular-nums text-foreground">{compact.format(total(field))}</span>
          </span>
        ))}
      </div>
      <div className="ml-10 mr-3.5 pb-7">
        <div className="relative h-[165px] cursor-crosshair touch-pan-y rounded-sm"
          role="slider" tabIndex={0} aria-label="Daily token usage, use arrow keys to inspect dates"
          aria-valuemin={0} aria-valuemax={last} aria-valuenow={cursor ?? last}
          aria-valuetext={dates[cursor ?? last] + ', ' + (day || series[last]).input_tokens + ' input, ' + (day || series[last]).output_tokens + ' output tokens'}
          onPointerMove={(event) => {
            const box = event.currentTarget.getBoundingClientRect()
            setCursor(Math.max(0, Math.min(last, Math.round(last * (event.clientX - box.left) / box.width))))
          }}
          onFocus={() => setCursor((v) => v ?? last)}
          onBlur={() => setCursor(null)}
          onPointerLeave={() => setCursor(null)}
          onKeyDown={(event) => {
            const i = cursor ?? last
            const next = { ArrowLeft: i - 1, ArrowRight: i + 1, ArrowUp: i + 1, ArrowDown: i - 1, Home: 0, End: last }[event.key]
            if (next !== undefined) {
              event.preventDefault()
              setCursor(Math.max(0, Math.min(last, next)))
            }
            if (event.key === 'Escape') setCursor(null)
          }}>
          {[0, 1, 2, 3, 4].map((tick) => (
            <div className="absolute w-full border-t border-dashed border-border last:border-solid" key={tick} style={{ bottom: tick * 25 + '%' }}>
              <span className="absolute right-full mr-3 -translate-y-1/2 text-[11px] tabular-nums text-muted-foreground">{compact.format(limit * tick / 4)}</span>
            </div>
          ))}
          <svg className="absolute inset-0 h-full w-full overflow-visible" viewBox="0 0 600 180" preserveAspectRatio="none" aria-hidden="true">
            {seriesKeys.map(({ field, tone }) => {
              const path = line(series.map((s) => 180 * (1 - s[field] / limit)))
              return (
                <g key={field} className={tone}>
                  <defs>
                    <linearGradient id={id + field} x2="0" y2="1">
                      <stop stopColor="currentColor" stopOpacity=".24" />
                      <stop offset="1" stopColor="currentColor" stopOpacity=".015" />
                    </linearGradient>
                  </defs>
                  <path d={path + ' L600 180 H0Z'} fill={'url(#' + id + field + ')'} />
                  <path d={path} stroke="currentColor" fill="none" strokeWidth="2.1" vectorEffect="non-scaling-stroke" />
                </g>
              )
            })}
          </svg>
          {Array.from({ length: count + 1 }, (_, i) => {
            const index = Math.round(i / Math.max(1, count) * last)
            return (
              <span key={index} style={{ left: pos(index) }} className={cn('absolute top-full mt-2.5 -translate-x-1/2 whitespace-nowrap text-[11px] text-muted-foreground', i % 2 && i !== count && 'hidden sm:block')}>
                {dates[index]}
              </span>
            )
          })}
          {day && cursor !== null && (
            <div className="pointer-events-none absolute inset-y-0 border-l border-dashed border-muted-foreground" style={{ left: pos(cursor) }}>
              {seriesKeys.map(({ field, tone }) => (
                <span key={field} style={{ bottom: day[field] / limit * 100 + '%' }}
                  className={cn('absolute -left-px size-2.5 -translate-x-1/2 translate-y-1/2 rounded-full border-2 border-card bg-current', tone)} />
              ))}
              <div className={cn('absolute top-1.5 min-w-32 space-y-1.5 rounded-md border bg-popover p-3 text-xs shadow-xl',
                cursor > last / 2 ? 'right-2' : 'left-2')}>
                <p className="font-semibold">{dates[cursor]}</p>
                {seriesKeys.map(({ field, label, tone }) => (
                  <p key={field} className="flex justify-between gap-3">{label}<span className={cn('tabular-nums', tone)}>{day[field].toLocaleString()}</span></p>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  )
}

const categories = [
  { key: 'critical', label: 'Critical', tone: 'text-critical' },
  { key: 'high', label: 'High', tone: 'text-high' },
  { key: 'medium', label: 'Medium', tone: 'text-medium' },
  { key: 'low', label: 'Low', tone: 'text-low' },
  { key: 'info', label: 'Info', tone: 'text-muted-foreground' },
] as const

export function SeverityChart({ counts }: { counts: DashboardSummary['confirmed_findings'] }) {
  const [hover, setHover] = useState<string | null>(null)
  const rows = categories.filter(({ key }) => key !== 'info' || counts.info).map((row) => ({
    ...row, value: counts[row.key] || 0,
    share: counts.total ? (counts[row.key] || 0) / counts.total * 100 : 0,
  }))
  const current = rows.find((r) => r.key === hover)
  const single = rows.some((r) => r.share === 100)
  return (
    <Card className="flex flex-col p-5 sm:p-[22px]">
      <div className="flex items-center justify-between gap-2">
        <h2 className="panel-title">Findings by severity</h2>
        <Link to="/findings" aria-label="View findings" className="panel-link rounded-md p-1 hover:bg-accent"><ArrowUpRight size={17} /></Link>
      </div>
      <div className="flex flex-1 flex-wrap items-center justify-evenly gap-x-5 gap-y-4 py-5">
        <div className="relative grid aspect-square w-[46%] min-w-32 max-w-[190px] place-content-center text-center">
          <svg viewBox="0 0 120 120" className="absolute inset-0 size-full -rotate-90" aria-hidden="true" fill="none" strokeWidth="12">
            {!counts.total && <circle cx="60" cy="60" r="53" className="stroke-muted" />}
            {rows.map(({ key, tone, share }, i) => {
              if (!share) return null
              const offset = rows.slice(0, i).reduce((sum, r) => sum + r.share, 0)
              const gap = single ? 0 : Math.min(0.9, share / 4)
              return (
                <circle key={key} cx="60" cy="60" r="53" pathLength="100" strokeDasharray={`${share - gap} 100`} strokeDashoffset={-offset - gap / 2}
                  className={cn('stroke-current transition-opacity', tone, hover && hover !== key && 'opacity-30')}
                  onMouseEnter={() => setHover(key)} onMouseLeave={() => setHover(null)} />
              )
            })}
          </svg>
          <span className="text-3xl font-semibold tracking-tight">{compact.format(current?.value ?? counts.total)}</span>
          <span className="text-xs text-muted-foreground">{current?.label || 'Total'}</span>
        </div>
        <ul className="min-w-[132px] max-w-56 flex-1 space-y-4 text-[13px]">
          {rows.map(({ label, key, tone, value, share }) => (
            <li key={key} className="flex items-center gap-2" onMouseEnter={() => setHover(key)} onMouseLeave={() => setHover(null)}>
              <span className={cn('size-2 rounded-full bg-current', tone)} />
              <span className="flex-1 text-foreground/85">{label}</span>
              <span className="font-semibold tabular-nums">{value.toLocaleString()}</span>
              <span className="w-9 text-right text-xs tabular-nums text-muted-foreground">{Math.round(share)}%</span>
            </li>
          ))}
        </ul>
      </div>
      <div className="flex items-center justify-between gap-2 border-t pt-4 text-[13px]">
        <span className="text-muted-foreground">Awaiting verification</span>
        <Link to="/findings?status=candidate,pending" className="inline-flex items-center gap-1.5 font-medium hover:text-primary">
          {counts.pending ?? counts.candidate ?? 0} <ArrowUpRight size={14} />
        </Link>
      </div>
    </Card>
  )
}
