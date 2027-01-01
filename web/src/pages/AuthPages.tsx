import { useState, type ReactNode } from 'react'
import { Navigate, useLocation, useNavigate } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { ArrowRight, Eye, EyeOff, Fingerprint, KeyRound, LoaderCircle, LockKeyhole, ShieldCheck, UserRound } from 'lucide-react'
import { apiGet, apiSend } from '@/api/client'
import { Brand } from '@/components/Brand'
import { ThemeSwitch } from '@/components/Theme'
import { Terrain } from '@/components/Terrain'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { Field, Input } from '@/components/ui/controls'
import { cn } from '@/lib/utils'

function AuthLayout({ setup, children }: { setup: boolean; children: ReactNode }) {
  return (
    <div className="relative isolate flex min-h-dvh flex-col overflow-hidden">
      <div className="absolute inset-0 -z-10 bg-[radial-gradient(ellipse_at_center,hsl(var(--primary)/0.07),transparent_70%)]" />
      <div className="absolute inset-0 -z-10 bg-[radial-gradient(hsl(var(--muted-foreground)/0.2)_0.75px,transparent_1px)] bg-[size:28px_28px] [mask-image:linear-gradient(transparent,black_30%,transparent_80%)]" />
      <Terrain className="absolute inset-x-0 top-8 -z-10 h-60 w-full brightness-50 sm:inset-y-0 sm:h-full dark:brightness-100" />
      <header className="flex items-center justify-between px-6 py-5 text-[22px] sm:px-10 sm:py-7">
        <Brand />
        <ThemeSwitch />
      </header>
      <main className="flex flex-1 items-center justify-center px-4 py-6">
        <Card className="w-full max-w-[420px] border-input bg-card/95 p-6 shadow-[0_24px_100px_#0001] backdrop-blur-lg dark:shadow-[0_24px_100px_#0009] sm:p-9">
          <div className="mb-5 inline-flex size-12 items-center justify-center rounded-xl border border-primary/20 bg-primary/[.09] text-primary">
            {setup ? <ShieldCheck size={25} /> : <Fingerprint size={26} />}
          </div>
          <h1 className="text-[28px] font-semibold leading-tight tracking-[-0.04em]">{setup ? 'Create admin account' : 'Sign in to Mendicant'}</h1>
          <p className="mb-6 mt-2 text-sm leading-relaxed text-muted-foreground">
            {setup ? 'Use the one-time setup token from your server console or data directory.' : 'Enter your credentials to access the console.'}
          </p>
          {children}
        </Card>
      </main>
      <footer className="flex items-center justify-center gap-2 px-5 py-7 text-xs text-muted-foreground sm:py-9">
        <LockKeyhole size={13} /> For authorized security research only
      </footer>
    </div>
  )
}

function AuthForm({ setup }: { setup: boolean }) {
  const navigate = useNavigate()
  const location = useLocation()
  const qc = useQueryClient()
  const [token, setToken] = useState('')
  const [username, setUsername] = useState('admin')
  const [password, setPassword] = useState('')
  const [visible, setVisible] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const statusQ = useQuery({ queryKey: ['setup-status'], queryFn: () => apiGet<{ setup_required: boolean }>('/api/setup/status') })
  const prefix = setup ? 'setup' : 'login'
  const strength = [
    password.length >= 12,
    password.length >= 16,
    /[A-Z]/.test(password) && /[a-z]/.test(password),
    /\d|[^A-Za-z0-9]/.test(password),
  ].filter(Boolean).length

  if (statusQ.data && setup !== statusQ.data.setup_required) return <Navigate to={setup ? '/dashboard' : '/setup'} replace />
  return (
    <AuthLayout setup={setup}>
      <form
        className="space-y-5"
        onSubmit={async (e) => {
          e.preventDefault()
          setBusy(true)
          setError(null)
          try {
            if (setup) await apiSend('POST', '/api/setup', { token, username, password })
            else await apiSend('POST', '/api/auth/login', { username, password })
            await qc.invalidateQueries()
            const from = (location.state as { from?: string } | null)?.from
            navigate((!setup && from) || '/dashboard', { replace: true })
          } catch (err) {
            setError(err instanceof Error ? err.message : String(err))
          } finally {
            setBusy(false)
          }
        }}
      >
        {setup && (
          <Field label="Setup token" htmlFor="setup-token">
            <div className="relative">
              <KeyRound size={16} className="absolute left-3.5 top-3.5 text-muted-foreground" />
              <Input id="setup-token" className="h-11 pl-10" placeholder="One-time token" value={token} onChange={(e) => setToken(e.target.value)} required autoComplete="off" data-autofocus />
            </div>
          </Field>
        )}
        <Field label={setup ? 'Admin username' : 'Username'} htmlFor={prefix + '-username'}>
          <div className="relative">
            <UserRound size={16} className="absolute left-3.5 top-3.5 text-muted-foreground" />
            <Input id={prefix + '-username'} className="h-11 pl-10" value={username} onChange={(e) => setUsername(e.target.value)} required autoComplete="username" />
          </div>
        </Field>
        <Field label="Password" htmlFor={prefix + '-password'}>
          <div className="relative">
            <LockKeyhole size={16} className="absolute left-3.5 top-3.5 text-muted-foreground" />
            <Input id={prefix + '-password'} type={visible ? 'text' : 'password'} className="h-11 px-10"
              placeholder={setup ? 'Choose a password' : 'Enter your password'} minLength={setup ? 12 : undefined} value={password}
              onChange={(e) => setPassword(e.target.value)} required autoComplete={setup ? 'new-password' : 'current-password'} />
            <Button aria-label={visible ? 'Hide password' : 'Show password'} onClick={() => setVisible(!visible)} size="icon" variant="ghost" className="absolute right-1 top-1 text-muted-foreground">
              {visible ? <EyeOff size={16} /> : <Eye size={16} />}
            </Button>
          </div>
          {setup && (
            <div aria-live="polite" className="flex items-center gap-3 pt-1">
              <div className="flex flex-1 gap-1" aria-hidden="true">
                {[1, 2, 3, 4].map((n) => <div key={n} className={cn('h-1 flex-1 rounded-full transition-colors', strength >= n ? 'bg-primary' : 'bg-input')} />)}
              </div>
              <p className="text-xs text-muted-foreground">{password.length < 12 ? 'Minimum 12 characters' : 'Strength ' + strength + '/4'}</p>
            </div>
          )}
        </Field>
        {error && <p role="alert" className="rounded-md bg-critical/10 px-3 py-2 text-[13px] text-critical">{error}</p>}
        <Button type="submit" className="h-11 w-full gap-2 text-sm" disabled={busy || (setup && (password.length < 12 || !token))} data-testid={prefix + '-submit'}>
          {setup ? (busy ? 'Creating account…' : 'Complete setup') : (busy ? 'Signing in…' : 'Sign in')}
          {busy ? <LoaderCircle size={16} className="animate-spin" /> : <ArrowRight size={16} />}
        </Button>
      </form>
    </AuthLayout>
  )
}

export function SetupPage() {
  return <AuthForm setup />
}

export function LoginPage() {
  return <AuthForm setup={false} />
}
