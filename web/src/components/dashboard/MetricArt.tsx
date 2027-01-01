import { useId } from 'react'

export type Illustration = 'layers' | 'shield' | 'cubes' | 'terminal'

// All four illustrations use the same isometric grid and translucent faces.
export function MetricArt({ type }: { type: Illustration }) {
  const id = useId()
  const surface = 'url(#' + id + '-face)'
  const side = 'url(#' + id + '-side)'
  return (
    <svg className="pointer-events-none absolute -right-1 top-1/2 w-[49%] max-w-36 -translate-y-1/2 transition-transform duration-300 group-hover:-translate-y-[53%]" viewBox="0 0 144 144" aria-hidden="true">
      <defs>
        <linearGradient id={id + '-face'} x2="0.5" y2="1">
          <stop stopColor="currentColor" stopOpacity=".45" />
          <stop offset="1" stopColor="currentColor" stopOpacity=".04" />
        </linearGradient>
        <linearGradient id={id + '-side'} x2="0" y2="1">
          <stop stopColor="currentColor" stopOpacity=".22" />
          <stop offset="1" stopColor="currentColor" stopOpacity=".05" />
        </linearGradient>
        <radialGradient id={id + '-fade'}>
          <stop offset=".28" stopColor="white" />
          <stop offset="1" stopColor="white" stopOpacity="0" />
        </radialGradient>
        <mask id={id + '-mask'}><circle cx="72" cy="72" r="71" fill={'url(#' + id + '-fade)'} /></mask>
        <pattern id={id + '-grid'} width="32" height="18" patternUnits="userSpaceOnUse">
          <path d="M0 0 32 18M0 18 32 0" stroke="currentColor" opacity=".3" strokeWidth=".65" />
          <circle cx="16" cy="9" r="1" fill="currentColor" />
        </pattern>
      </defs>
      <g mask={'url(#' + id + '-mask)'}>
        <rect width="144" height="144" fill="currentColor" opacity=".075" />
        <rect width="144" height="144" fill={'url(#' + id + '-grid)'} opacity=".55" />
      </g>
      <g stroke="currentColor" strokeWidth="1.45" fill="none" strokeLinejoin="round" strokeLinecap="round">
        {type === 'layers' && [81, 68, 55].map((y, i) => (
          <g key={y} transform={'translate(72 ' + y + ')'} opacity={0.5 + i * 0.25}>
            <path d="M-32 0v5L0 23 32 5V0L0 18Z" fill={side} />
            <path d="M-32 0 0-18 32 0 0 18Z" fill="hsl(var(--card))" />
            <path d="M-32 0 0-18 32 0 0 18Z" fill={surface} />
            <path d="M0 18v5" />
          </g>
        ))}
        {type === 'shield' && <g>
          <path d="m47 45 8-5q11 5 24-9l23 22c0 25-4 43-34 55l-8-5" fill={side} opacity=".72" />
          <path d="m47 45q9 4 24-9 8 13 23 22c0 24-6 39-26 50-16-11-25-33-21-63Z" fill={surface} />
          <path d="M52 52q8 1 18-9 7 11 18 18c0 17-4 31-20 40-12-10-19-28-16-49Z" opacity=".6" />
          <path d="m71 36 8-5m15 27 8-5" />
          <path d="m69 62-.5 13m-.3 7v.5" strokeWidth="3.6" />
        </g>}
        {type === 'cubes' && [[54, 68], [90, 68], [72, 36]].map(([x, y]) => (
          <g key={x} transform={'translate(' + x + ' ' + y + ')'}>
            <path d="M0 0 15 8.5v18L0 35l-15-8.5v-18Z" fill="hsl(var(--card))" />
            <path d="M0 0 15 8.5 0 17-15 8.5Z" fill={surface} />
            <path d="M0 17v18L-15 26.5v-18Z" fill={side} />
            <path d="M0 17v18L15 26.5v-18Z" fill={surface} opacity=".65" />
          </g>
        ))}
        {type === 'terminal' && <g transform="translate(41 55) skewY(-20)">
          <rect x="7" y="7" width="57" height="48" rx="5" fill={side} opacity=".7" />
          <rect width="57" height="48" rx="5" fill="hsl(var(--card))" />
          <rect width="57" height="48" rx="5" fill={surface} />
          <path d="M0 12H57M2 47l7 7M56 2l7 7" />
          <path d="M7 6h.3m4.5 0h.3m4.5 0h.3M13 23l8 7-8 7m13 0h13" strokeWidth="2.5" />
        </g>}
      </g>
    </svg>
  )
}
