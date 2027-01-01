import { useState } from 'react'
import { Navigate, useLocation, useNavigate } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { apiGet, apiSend } from '@/api/client'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Field, Input } from '@/components/ui/controls'

export function SetupPage() {
  const navigate = useNavigate()
  const qc = useQueryClient()
  const [token, setToken] = useState('')
  const [username, setUsername] = useState('admin')
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const statusQ = useQuery({ queryKey: ['setup-status'], queryFn: () => apiGet<{ setup_required: boolean }>('/api/setup/status') })

  const strength = (() => {
    let s = 0
    if (password.length >= 12) s++
    if (password.length >= 16) s++
    if (/[A-Z]/.test(password) && /[a-z]/.test(password)) s++
    if (/\d/.test(password) || /[^A-Za-z0-9]/.test(password)) s++
    return s
  })()

  if (statusQ.data && !statusQ.data.setup_required) return <Navigate to="/dashboard" replace />

  return (
    <div className="flex min-h-screen items-center justify-center bg-background p-4">
      <Card className="w-full max-w-md">
        <CardHeader>
          <CardTitle className="text-2xl">Mendicant first-run setup</CardTitle>
          <CardDescription>Create the single admin account using the one-time setup token from the server console or data directory.</CardDescription>
        </CardHeader>
        <CardContent>
          <form
            className="space-y-4"
            onSubmit={(e) => {
              e.preventDefault()
              setBusy(true)
              setError(null)
              apiSend('POST', '/api/setup', { token, username, password })
                .then(async () => {
                  await qc.invalidateQueries()
                  navigate('/dashboard', { replace: true })
                })
                .catch((err) => setError(err instanceof Error ? err.message : String(err)))
                .finally(() => setBusy(false))
            }}
          >
            <Field label="Setup token" htmlFor="setup-token" required>
              <Input id="setup-token" value={token} onChange={(e) => setToken(e.target.value)} required autoComplete="off" data-autofocus />
            </Field>
            <Field label="Admin username" htmlFor="setup-username" required>
              <Input id="setup-username" value={username} onChange={(e) => setUsername(e.target.value)} required autoComplete="username" />
            </Field>
            <Field label="Password" htmlFor="setup-password" required hint="Minimum 12 characters.">
              <Input id="setup-password" type="password" minLength={12} value={password} onChange={(e) => setPassword(e.target.value)} required autoComplete="new-password" />
            </Field>
            <div aria-live="polite" className="space-y-1">
              <p className="text-xs text-muted-foreground">Password strength: {strength}/4</p>
              <div className="h-1.5 w-full overflow-hidden rounded bg-muted">
                <div className="h-full bg-primary transition-all" style={{ width: `${strength * 25}%` }} />
              </div>
            </div>
            {error ? <p role="alert" className="text-sm text-red-700 dark:text-red-300">{error}</p> : null}
            <Button type="submit" className="w-full" disabled={busy || password.length < 12 || !token} data-testid="setup-submit">
              {busy ? 'Creating account...' : 'Complete setup'}
            </Button>
          </form>
        </CardContent>
      </Card>
    </div>
  )
}

export function LoginPage() {
  const navigate = useNavigate()
  const location = useLocation()
  const qc = useQueryClient()
  const [username, setUsername] = useState('admin')
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const statusQ = useQuery({ queryKey: ['setup-status'], queryFn: () => apiGet<{ setup_required: boolean }>('/api/setup/status') })
  if (statusQ.data?.setup_required) return <Navigate to="/setup" replace />

  return (
    <div className="flex min-h-screen items-center justify-center bg-background p-4">
      <Card className="w-full max-w-md">
        <CardHeader>
          <CardTitle className="text-2xl">Sign in to Mendicant</CardTitle>
          <CardDescription>Loopback-bound operator console</CardDescription>
        </CardHeader>
        <CardContent>
          <form
            className="space-y-4"
            onSubmit={(e) => {
              e.preventDefault()
              setBusy(true)
              setError(null)
              apiSend('POST', '/api/auth/login', { username, password })
                .then(async () => {
                  await qc.invalidateQueries()
                  const dest = (location.state as { from?: string } | null)?.from || '/dashboard'
                  navigate(dest, { replace: true })
                })
                .catch((err) => setError(err instanceof Error ? err.message : String(err)))
                .finally(() => setBusy(false))
            }}
          >
            <Field label="Username" htmlFor="login-username" required>
              <Input id="login-username" value={username} onChange={(e) => setUsername(e.target.value)} required autoComplete="username" />
            </Field>
            <Field label="Password" htmlFor="login-password" required>
              <Input id="login-password" type="password" value={password} onChange={(e) => setPassword(e.target.value)} required autoComplete="current-password" />
            </Field>
            {error ? <p role="alert" className="text-sm text-red-700 dark:text-red-300">{error}</p> : null}
            <Button type="submit" className="w-full" disabled={busy} data-testid="login-submit">
              {busy ? 'Signing in...' : 'Sign in'}
            </Button>
          </form>
        </CardContent>
      </Card>
    </div>
  )
}
