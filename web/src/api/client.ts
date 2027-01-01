import type { paths } from './schema'

type ApiGetPath = {
  [P in keyof paths]: paths[P] extends { get: unknown } ? P : never
}[keyof paths]

// Compile-time linkage to generated OpenAPI paths: removing or renaming these
// backend routes in openapi.json causes `tsc --noEmit` to fail.
const _routeContract: ApiGetPath[] = [
  '/api/auth/me',
  '/api/setup/status',
  '/api/dashboard/summary',
  '/api/tasks',
  '/api/findings',
  '/api/approvals',
  '/api/llm-profiles',
  '/api/chat/sessions',
  '/api/traffic',
  '/api/tool-executions',
  '/api/llm-calls',
  '/api/assets',
  '/api/workspace',
  '/api/reports',
  '/api/tasks/{task_id}/oversight',
  '/api/tasks/{task_id}/oversight/activity',
  '/api/tasks/{task_id}/oversight/conversations/{conversation_id}',
]
void _routeContract

export class ApiClientError extends Error {
  status: number
  code: string
  details: Record<string, unknown>
  correlationId: string | null

  constructor(status: number, code: string, message: string, details: Record<string, unknown> = {}, correlationId: string | null = null) {
    super(message)
    this.name = 'ApiClientError'
    this.status = status
    this.code = code
    this.details = details
    this.correlationId = correlationId
  }
}

function getCookie(name: string): string {
  const parts = document.cookie.split(';')
  for (const part of parts) {
    const [k, ...rest] = part.trim().split('=')
    if (k === name) return decodeURIComponent(rest.join('='))
  }
  return ''
}

function isMutating(method: string): boolean {
  return !['GET', 'HEAD', 'OPTIONS'].includes(method.toUpperCase())
}

interface RequestOptions {
  method?: string
  body?: unknown
  headers?: Record<string, string>
  signal?: AbortSignal
  rawBody?: BodyInit
}

export async function apiRequest<T = unknown>(path: string, opts: RequestOptions = {}): Promise<T> {
  const method = (opts.method || (opts.body !== undefined || opts.rawBody !== undefined ? 'POST' : 'GET')).toUpperCase()
  const headers: Record<string, string> = { ...(opts.headers || {}) }
  if (isMutating(method)) {
    const csrf = getCookie('mendicant_csrf')
    if (csrf && !headers['X-CSRF-Token']) headers['X-CSRF-Token'] = csrf
  }
  let body: BodyInit | undefined
  if (opts.rawBody !== undefined) {
    body = opts.rawBody
  } else if (opts.body !== undefined) {
    if (opts.body instanceof FormData) {
      body = opts.body
    } else {
      headers['Content-Type'] = 'application/json'
      body = JSON.stringify(opts.body)
    }
  }

  const resp = await fetch(path, {
    method,
    headers,
    body,
    credentials: 'same-origin',
    signal: opts.signal,
  })

  const ctype = resp.headers.get('content-type') || ''
  if (resp.status === 204) return undefined as T
  if (!ctype.includes('json')) {
    if (!resp.ok) {
      throw new ApiClientError(resp.status, `http_${resp.status}`, `Request failed with HTTP ${resp.status}`)
    }
    return (await resp.text()) as unknown as T
  }

  const data = (await resp.json()) as Record<string, unknown>
  if (!resp.ok) {
    const errObj = (data?.error || {}) as Record<string, unknown>
    const msg = String(errObj.message || (data as Record<string, unknown>).message || `HTTP ${resp.status}`)
    const code = String(errObj.code || `http_${resp.status}`)
    const cid = (errObj.correlation_id as string) || resp.headers.get('x-correlation-id') || null
    throw new ApiClientError(resp.status, code, msg, (errObj.details as Record<string, unknown>) || {}, cid)
  }
  return data as T
}

export function apiGet<T = unknown>(path: string, signal?: AbortSignal): Promise<T> {
  return apiRequest<T>(path, { method: 'GET', signal })
}

export function apiSend<T = unknown>(
  method: string,
  path: string,
  body?: unknown,
  options: Pick<RequestOptions, 'headers' | 'signal'> = {},
): Promise<T> {
  return apiRequest<T>(path, { method, body, ...options })
}

export interface Page<T> {
  items: T[]
  total: number
  limit?: number
  offset?: number
  [key: string]: unknown
}

export async function fetchArtifactText(artifactId: string): Promise<string> {
  const resp = await fetch(`/api/artifacts/${encodeURIComponent(artifactId)}/raw`, { credentials: 'same-origin' })
  if (!resp.ok) throw new ApiClientError(resp.status, `http_${resp.status}`, `Artifact download failed (${resp.status})`)
  return resp.text()
}

export function triggerDownload(url: string, filename?: string): void {
  const a = document.createElement('a')
  a.href = url
  if (filename) a.download = filename
  a.rel = 'noopener'
  document.body.appendChild(a)
  a.click()
  a.remove()
}
