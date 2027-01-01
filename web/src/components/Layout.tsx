import { useEffect, useState } from 'react'
import { useMatch, Navigate, NavLink, Outlet, useLocation, useNavigate } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { ChevronDown, Layers3, Menu, OctagonPause, PanelLeftClose, PanelLeftOpen, Plus, Search } from 'lucide-react'
import { ThemeSwitch } from './Theme'
import { MobileSidebar, Sidebar } from './Sidebar'
import { apiGet, apiSend, type Page } from '@/api/client'
import type { ApprovalItem, MeResponse, TaskItem } from '@/api/types'
import { useMendicantEvents } from '@/hooks/useMendicantEvents'
import { useAssessment } from './AssessmentContext'
import { cn } from '@/lib/utils'
import { Button } from './ui/button'
import { Input } from './ui/controls'
import { Modal } from './ui/modal'
import { ErrorBanner } from './ui/common'
import { Skeleton } from './ui/skeleton'

interface PublicUi {
  brand_name: string
  version: string
  theme: string
}

interface SearchResults {
  assets?: { id: string; value: string }[]
  findings?: { id: string; title: string }[]
  tasks?: { id: string; name: string }[]
  facts?: { id: string; summary?: string }[]
}

export function Layout() {
  const navigate = useNavigate()
  const location = useLocation()
  const qc = useQueryClient()
  const { selection, setSelection, mode } = useAssessment()
  const events = useMendicantEvents()
  const [collapsed, setCollapsed] = useState(false)
  const [mobileOpen, setMobileOpen] = useState(false)
  const [searchOpen, setSearchOpen] = useState(false)
  const [q, setQ] = useState('')
  const [emergencyOpen, setEmergencyOpen] = useState(false)
  const [pwOpen, setPwOpen] = useState(false)
  const [curPw, setCurPw] = useState('')
  const [newPw, setNewPw] = useState('')

  const meQ = useQuery({ queryKey: ['auth', 'me'], queryFn: () => apiGet<MeResponse>('/api/auth/me'), retry: false })
  const unauth = (meQ.error as { status?: number } | null)?.status === 401
  const setupQ = useQuery({
    queryKey: ['setup-status'],
    queryFn: () => apiGet<{ setup_required: boolean }>('/api/setup/status'),
    enabled: unauth,
    retry: false,
  })

  const publicUiQ = useQuery({ queryKey: ['public-ui'], queryFn: () => apiGet<PublicUi>('/api/settings/public-ui'), staleTime: 60000 })
  const brand = publicUiQ.data?.brand_name || 'Mendicant'

  useEffect(() => {
    document.title = brand
  }, [brand])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        if (!document.querySelector('dialog[open], [aria-modal=true]')) setSearchOpen(true)
      }
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [])

  useEffect(() => {
    setMobileOpen(false)
    window.scrollTo(0, 0)
  }, [location.pathname])

  useEffect(() => {
    if (!mobileOpen) return
    const desktop = matchMedia('(min-width: 768px)')
    const close = () => { if (desktop.matches) setMobileOpen(false) }
    desktop.addEventListener('change', close)
    return () => desktop.removeEventListener('change', close)
  }, [mobileOpen])

  const approvalsQ = useQuery({
    queryKey: ['approvals', 'pending-badge'],
    queryFn: () => apiGet<Page<ApprovalItem> & { pending_count?: number }>('/api/approvals?status=pending&limit=1'),
    enabled: Boolean(meQ.data),
    refetchInterval: 20000,
  })
  const pendingCount = approvalsQ.data?.pending_count ?? approvalsQ.data?.total ?? 0

  const tasksQ = useQuery({ queryKey: ['tasks', 'topbar'], refetchInterval: 30000, queryFn: () => apiGet<Page<TaskItem>>('/api/tasks?limit=200'), enabled: Boolean(meQ.data) })
  const routeId = useMatch('/tasks/:taskId')?.params.taskId
  const viewing = routeId && routeId !== 'new' ? routeId : ''
  const params = new URLSearchParams(location.search)
  const chatVisible = viewing && (params.get('chat') === 'open' || params.get('tab') === 'chat')
  const viewed = useQuery({
    queryKey: ['task', viewing], enabled: !!viewing && !!meQ.data,
    queryFn: () => apiGet<TaskItem>('/api/tasks/' + encodeURIComponent(viewing)),
  })
  const running = useQuery({
    queryKey: ['tasks', 'active'], enabled: !!meQ.data, refetchInterval: 5000,
    queryFn: () => apiGet<Page<TaskItem>>('/api/tasks?status=running,starting,pausing&limit=1'),
  })
  const isActive = (item?: TaskItem) => !!item && ['running','starting','pausing'].includes(item.status)
  const first = running.data?.items[0]
  const activeTaskRow = isActive(viewed.data) ? viewed.data : first?.id === viewing && viewed.data ? undefined : first
  const selectedTaskRow = (tasksQ.data?.items || []).find((t) => t.id === selection)

  const proxyQ = useQuery({
    queryKey: ['proxy', 'status'],
    queryFn: () => apiGet<{ configured: boolean; ok: boolean }>('/api/proxy/status'),
    enabled: Boolean(meQ.data),
    refetchInterval: 30000,
  })
  const proxySettingsQ = useQuery({
    queryKey: ['settings', 'proxy'],
    queryFn: () => apiGet<{ proxy_enabled: boolean }>('/api/settings/proxy'),
    enabled: Boolean(meQ.data),
  })
  const recordingOn = Boolean(proxySettingsQ.data?.proxy_enabled)

  const searchQ = useQuery({
    queryKey: ['search', q],
    queryFn: () => apiGet<SearchResults>(`/api/search?q=${encodeURIComponent(q)}`),
    enabled: searchOpen && q.trim().length >= 1,
  })

  if (meQ.isLoading) {
    return (
      <div className="p-6" aria-label="Checking session">
        <Skeleton className="mb-4 h-10 w-64" />
        <Skeleton className="h-64 w-full" />
      </div>
    )
  }

  if (unauth) {
    if (setupQ.isLoading) return <div className="p-6"><Skeleton className="h-64 w-full" /></div>
    if (setupQ.data?.setup_required) return <Navigate to="/setup" replace />
    return <Navigate to="/login" replace state={{ from: location.pathname }} />
  }

  if (meQ.error && !meQ.data) {
    return (
      <main className="mx-auto flex min-h-dvh max-w-md flex-col justify-center gap-4 p-5">
        <h1 className="text-2xl font-semibold tracking-tight">Unable to reach {brand}</h1>
        <ErrorBanner error={meQ.error} onRetry={() => void meQ.refetch()} />
      </main>
    )
  }

  const sidebar = {
    brand,
    version: publicUiQ.data?.version || '0.2.0a1',
    username: meQ.data?.username || meQ.data?.user?.username || 'admin',
    pending: pendingCount,
    onPassword: () => { setMobileOpen(false); setPwOpen(true) },
    onLogout: () => {
      apiSend('POST', '/api/auth/logout', {}).catch(() => undefined).finally(() => {
        qc.clear()
        navigate('/login')
      })
    },
  }
  const status = events.connected ? 'Connected' : 'Reconnecting'
  const hasContext = recordingOn || viewing || activeTaskRow || running.isError || viewed.isError
  const isHome = location.pathname === '/dashboard'
  const context = mode === 'all' ? 'All assessments' : mode === 'standalone' ? 'Standalone' : selectedTaskRow?.name || 'Selected assessment'

  return (
    <div className="min-h-dvh">
      <a className="sr-only z-50 rounded-md bg-primary p-3 text-primary-foreground focus:not-sr-only focus:fixed focus:left-2 focus:top-2" href="#main-content">Skip to content</a>
      <aside className={cn('fixed inset-y-0 left-0 z-30 hidden flex-col border-r bg-sidebar transition-[width] md:flex', collapsed ? 'w-[72px]' : 'w-[224px] xl:w-[236px]')}>
        <Sidebar {...sidebar} compact={collapsed} />
      </aside>
      {mobileOpen && <MobileSidebar {...sidebar} onClose={() => setMobileOpen(false)} />}

      <div className={cn('md:transition-[padding]', collapsed ? 'md:pl-[72px]' : 'md:pl-[224px] xl:pl-[236px]')}>
        <header className="sticky top-0 z-20 flex h-16 items-center gap-1 border-b bg-background/95 px-2 backdrop-blur sm:gap-2 sm:px-5 lg:px-7 xl:px-8">
          <Button size="icon" variant="ghost" className="text-muted-foreground md:hidden" onClick={() => setMobileOpen(true)} aria-label="Open navigation menu">
            <Menu size={19} />
          </Button>
          <Button size="icon" variant="ghost" className="-ml-2 hidden text-muted-foreground md:inline-flex" onClick={() => setCollapsed(!collapsed)}
            aria-label={collapsed ? 'Expand sidebar' : 'Collapse sidebar'}>
            {collapsed ? <PanelLeftOpen size={18} /> : <PanelLeftClose size={18} />}
          </Button>
          <div className="mx-1 hidden h-5 border-l md:block" />
          <div data-testid="assessment-context-bar" className="min-w-0">
            <label className="relative flex h-9 min-w-0 max-w-[40vw] items-center gap-2 rounded-md px-1.5 text-xs font-medium hover:bg-accent sm:text-[13px] focus-within:ring-2 focus-within:ring-ring sm:max-w-[230px]">
              <Layers3 size={16} className="hidden shrink-0 text-muted-foreground sm:block" />
              <span className="truncate" data-testid="selected-context-label">{context}</span>
              <ChevronDown size={15} className="shrink-0 text-muted-foreground" />
              <select id="global-assessment-selector" data-testid="global-assessment-selector" aria-label="Global assessment selector"
                className="absolute inset-0 w-full opacity-0" title={'Global filter · ' + context}
                value={selection} onChange={(e) => setSelection(e.target.value)}>
                <option value="all">All assessments</option>
                <option value="standalone">Standalone (unassigned)</option>
                {(tasksQ.data?.items || []).map((t) => (
                  <option key={t.id} value={t.id}>{t.name} ({t.status})</option>
                ))}
                {mode === 'assessment' && !selectedTaskRow && <option value={selection}>Selected assessment ({selection.slice(0, 8)})</option>}
              </select>
            </label>
          </div>
          <Button variant="ghost" size="sm" className="ml-auto size-9 shrink-0 gap-2 px-0 text-muted-foreground lg:mr-2 lg:w-[clamp(180px,19vw,320px)] lg:justify-start lg:border lg:bg-card lg:px-3"
            onClick={() => setSearchOpen(true)} aria-label="Search tasks, findings, assets">
            <Search size={16} />
            <span className="hidden font-normal lg:inline">Search…</span>
            <kbd className="ml-auto hidden rounded border bg-muted px-1.5 py-0.5 text-[10px] lg:inline">{/Mac|iPhone|iPad/.test(navigator.platform) ? '⌘ K' : 'Ctrl K'}</kbd>
          </Button>
          <div className="hidden items-center gap-2 px-2 text-[13px] text-muted-foreground xl:flex" data-testid="sse-status"
            data-connected={events.connected} data-resync-count={events.resyncCount} title={'Live event stream · ' + status}>
            <span className={cn('size-1.5 rounded-full ring-[3px]', events.connected ? 'bg-verified ring-verified/10' : 'bg-medium ring-medium/10')} />
            {status}
          </div>
          <ThemeSwitch />
          <div className="mx-1 hidden h-5 border-l sm:block" />
          {!isHome && location.pathname !== '/tasks' && location.pathname !== '/tasks/new' && (
            <Button variant="outline" size="icon" className="hidden sm:inline-flex" aria-label="New assessment" title="New assessment" onClick={() => navigate('/tasks/new')}>
              <Plus size={17} />
            </Button>
          )}
          <Button size="sm" variant="outline" onClick={() => setEmergencyOpen(true)} data-testid="topbar-emergency-stop"
            className="shrink-0 gap-2 border-critical/30 bg-critical/[0.06] px-2 text-critical hover:border-critical/60 hover:bg-critical/15 hover:text-critical sm:px-3" aria-label="Emergency stop" title="Emergency stop">
            <OctagonPause size={16} />
            <span className="hidden sm:inline">Emergency stop</span>
            <span className="sm:hidden">Stop</span>
          </Button>
        </header>
        <div className={chatVisible ? 'min-[1150px]:pr-[26rem] 2xl:pr-[30rem]' : undefined}>
          <div className={cn('flex flex-wrap items-center gap-2 border-b bg-card px-5 py-2 text-xs text-muted-foreground xl:px-8', !hasContext && 'sr-only')}>
            {recordingOn && <span className="inline-flex items-center gap-1.5 text-critical"><span className="size-1.5 rounded-full bg-current" />Recording traffic</span>}
            {viewing && <span className="break-all">Viewing {viewed.data?.name || 'assessment'} independently of the global filter</span>}
            <span data-testid="running-assessment-indicator" className={cn(viewing && 'ml-auto')}>
              {running.isError || viewed.isError ? 'Runtime refresh failed' : activeTaskRow ?
                <NavLink className="flex items-center gap-2 font-medium text-primary hover:underline" to={'/tasks/' + encodeURIComponent(activeTaskRow.id)}>
                  <span className="size-1.5 rounded-full bg-primary" />{activeTaskRow.name} · {activeTaskRow.status}
                </NavLink>
                : running.isLoading || viewed.isLoading ? 'Checking runtime…' : 'No assessment currently running'}
            </span>
          </div>
          <main className="mx-auto min-w-0 max-w-[1640px] px-4 py-5 sm:px-5 sm:py-6 lg:p-7 xl:px-8 xl:py-7" id="main-content">
            <Outlet />
          </main>
          <footer className="mx-auto flex max-w-[1640px] flex-wrap items-center gap-4 px-5 pb-5 text-xs text-muted-foreground xl:px-8">
            <span className="xl:hidden">{status}</span>
            <span title={proxyQ.data?.ok ? 'Proxy reachable' : 'Recording proxy status'}>{recordingOn ? 'Recording traffic' : 'Proxy off'}</span>
            <span className="ml-auto">{brand} · v{sidebar.version}</span>
          </footer>
        </div>
      </div>

      <Modal open={searchOpen} onClose={() => setSearchOpen(false)} title="Search workspace">
        <label htmlFor="global-search-input" className="sr-only">Search tasks, findings, assets</label>
        <Input id="global-search-input" value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search assessments, findings, and assets…" data-autofocus />
        <div className="mt-3 space-y-2 text-sm">
          {searchQ.isFetching && <p className="text-muted-foreground">Searching…</p>}
          {searchQ.error && <p role="alert" className="text-critical">Search unavailable. Please try again.</p>}
          {(searchQ.data?.tasks || []).map((t) => (
            <button key={t.id} type="button" className="block w-full rounded-md border border-border p-2 text-left hover:bg-accent" onClick={() => { setSearchOpen(false); navigate(`/tasks/${t.id}`) }}>
              Assessment · {t.name}
            </button>
          ))}
          {(searchQ.data?.findings || []).map((f) => (
            <button key={f.id} type="button" className="block w-full rounded-md border border-border p-2 text-left hover:bg-accent" onClick={() => { setSearchOpen(false); navigate(`/findings?expand=${f.id}`) }}>
              Finding · {f.title}
            </button>
          ))}
          {(searchQ.data?.assets || []).map((a) => (
            <button key={a.id} type="button" className="block w-full rounded-md border border-border p-2 text-left font-mono text-xs hover:bg-accent" onClick={() => { setSearchOpen(false); navigate(`/assets?asset=${a.id}`) }}>
              Asset · {a.value}
            </button>
          ))}
          {q && searchQ.data && !(searchQ.data.tasks?.length || searchQ.data.findings?.length || searchQ.data.assets?.length) ? (
            <p className="text-xs text-muted-foreground">No matching tasks, findings, or assets.</p>
          ) : null}
        </div>
      </Modal>

      <Modal open={emergencyOpen} onClose={() => setEmergencyOpen(false)} title="Emergency stop">
        <p className="text-sm">Stop all running tasks and external tool calls now?</p>
        <div className="mt-5 flex justify-end gap-2">
          <Button variant="outline" onClick={() => setEmergencyOpen(false)}>Cancel</Button>
          <Button
            variant="destructive"
            data-testid="confirm-emergency-stop"
            onClick={() => {
              apiSend('POST', '/api/emergency-stop', {})
                .then(() => {
                  setEmergencyOpen(false)
                  void qc.invalidateQueries({ queryKey: ['tasks'] })
                })
                .catch((err) => window.alert(err instanceof Error ? err.message : String(err)))
            }}
          >
            Stop all now
          </Button>
        </div>
      </Modal>

      <Modal open={pwOpen} onClose={() => setPwOpen(false)} title="Change admin password">
        <form
          className="space-y-3"
          onSubmit={(e) => {
            e.preventDefault()
            apiSend('POST', '/api/auth/password', { current_password: curPw, new_password: newPw })
              .then(() => { setPwOpen(false); setCurPw(''); setNewPw('') })
              .catch((err) => window.alert(err instanceof Error ? err.message : String(err)))
          }}
        >
          <div className="space-y-1">
            <label htmlFor="pw-current" className="text-xs font-medium">Current password</label>
            <Input id="pw-current" type="password" value={curPw} onChange={(e) => setCurPw(e.target.value)} required />
          </div>
          <div className="space-y-1">
            <label htmlFor="pw-new" className="text-xs font-medium">New password (min 12 characters)</label>
            <Input id="pw-new" type="password" minLength={12} value={newPw} onChange={(e) => setNewPw(e.target.value)} required />
          </div>
          <div className="flex justify-end gap-2">
            <Button variant="outline" onClick={() => setPwOpen(false)}>Cancel</Button>
            <Button type="submit">Save password</Button>
          </div>
        </form>
      </Modal>
    </div>
  )
}
