export function fmtNum(n: number | undefined | null): string {
  if (n === undefined || n === null) return '0'
  if (Math.abs(n) >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`
  if (Math.abs(n) >= 10_000) return `${(n / 1000).toFixed(1)}k`
  return String(n)
}

export function fmtCost(v: number | undefined | null): string {
  if (v === undefined || v === null) return 'Cost unknown'
  return `$${v.toFixed(4)}`
}

export function fmtTime(iso?: string | null): string {
  if (!iso) return '-'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return String(iso)
  return d.toLocaleString()
}

export function fmtRelative(iso?: string | null): string {
  if (!iso) return '-'
  const t = new Date(iso).getTime()
  if (Number.isNaN(t)) return String(iso)
  const secs = Math.max(0, Math.floor((Date.now() - t) / 1000))
  if (secs < 60) return `${secs}s ago`
  const mins = Math.floor(secs / 60)
  if (mins < 60) return `${mins}m ${secs % 60}s ago`
  const hrs = Math.floor(mins / 60)
  return `${hrs}h ${mins % 60}m ago`
}



export function verdictLabel(conclusion?: string | null): string {
  switch (conclusion) {
    case 'still_reproducible':
      return 'Still reproducible'
    case 'fixed':
      return 'Fixed'
    case 'cannot_confirm':
      return 'Cannot confirm'
    default:
      return 'Not retested'
  }
}

export function safeUrlTransform(url: string): string {
  const trimmed = (url || '').trim()
  if (!trimmed) return ''
  if (trimmed.startsWith('/') || trimmed.startsWith('#')) return trimmed
  try {
    const u = new URL(trimmed)
    if (u.protocol === 'http:' || u.protocol === 'https:' || u.protocol === 'mailto:') return trimmed
  } catch {
    return ''
  }
  return ''
}

export function buildCurlCommand(input: {
  method: string
  scheme: string
  host: string
  port: number
  path: string
  req_headers?: Record<string, string>
  body?: string
}): string {
  const defaultPort = input.scheme === 'https' ? 443 : 80
  const hostPart = input.host.includes(':') ? `[${input.host}]` : input.host
  const url = `${input.scheme}://${hostPart}${input.port !== defaultPort ? `:${input.port}` : ''}${input.path}`
  const parts = ['curl', '-i', '-X', input.method.toUpperCase(), JSON.stringify(url)]
  for (const [k, v] of Object.entries(input.req_headers || {})) {
    const safeVal = v.replace(/[\r\n]/g, ' ')
    parts.push('-H', JSON.stringify(`${k}: ${safeVal}`))
  }
  if (input.body) parts.push('--data-raw', JSON.stringify(input.body))
  return parts.join(' ')
}
