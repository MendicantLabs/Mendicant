import { useEffect, useState } from 'react'
import { useMatch, Navigate, NavLink, Outlet, useLocation, useNavigate } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Activity, Bot, Boxes, CheckSquare, Cpu, FileText, FolderOpen, LayoutDashboard, ListChecks,
  Menu, Moon, Network, PanelLeftClose, PanelLeftOpen, Puzzle, Search, Settings,
  Shield, ShieldAlert, Sun, Terminal, Wrench, type LucideIcon,
} from 'lucide-react'
import { apiGet, apiSend, type Page } from '@/api/client'
import type { ApprovalItem, MeResponse, TaskItem } from '@/api/types'
import { useMendicantEvents } from '@/hooks/useMendicantEvents'
import { useAssessment } from './AssessmentContext'
import { cn } from '@/lib/utils'
import { Button } from './ui/button'
import { Input, Select } from './ui/controls'
import { Modal } from './ui/modal'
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

const workspaceNav: { to: string; label: string; icon: LucideIcon }[] = [
  { to: '/dashboard', label: 'Dashboard', icon: LayoutDashboard },
  { to: '/tasks', label: 'Assessments', icon: ListChecks },
  { to: '/findings', label: 'Findings', icon: ShieldAlert },
  { to: '/approvals', label: 'Approval records', icon: CheckSquare },
  { to: '/traffic', label: 'Traffic', icon: Activity },
  { to: '/tool-executions', label: 'Tool executions', icon: Terminal },
  { to: '/llm-recordings', label: 'LLM recordings', icon: FileText },
  { to: '/assets', label: 'Assets', icon: Boxes },
  { to: '/workspace', label: 'Workspace', icon: FolderOpen },
]

const systemNav: { to: string; label: string; icon: LucideIcon }[] = [
  { to: '/settings/llm', label: 'LLM', icon: Cpu },
  { to: '/settings/agent', label: 'Agent', icon: Bot },
  { to: '/settings/mcp', label: 'MCP', icon: Network },
  { to: '/settings/skills', label: 'Skill', icon: Puzzle },
  { to: '/settings/tools', label: 'Tool', icon: Wrench },
  { to: '/settings/logs', label: 'Logs', icon: FileText },
  { to: '/settings/system', label: 'System settings', icon: Settings },
]

export function Layout() {
  const navigate = useNavigate()
  const location = useLocation()
  const qc = useQueryClient()
  const { selection, setSelection, mode } = useAssessment()
  const events = useMendicantEvents()
  const [collapsed, setCollapsed] = useState(false)
  const [mobileOpen, setMobileOpen] = useState(false)
  const [dark, setDark] = useState(() => {
    const saved = localStorage.getItem('mendicant_theme')
    return saved ? saved === 'dark' : document.documentElement.classList.contains('dark')
  })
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
    document.documentElement.classList.toggle('dark', dark)
    localStorage.setItem('mendicant_theme', dark ? 'dark' : 'light')
  }, [dark])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        setSearchOpen(true)
      }
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [])

  useEffect(() => {
    setMobileOpen(false)
  }, [location.pathname])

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
    queryKey:['task',viewing], enabled:!!viewing && !!meQ.data,
    queryFn:()=>apiGet<TaskItem>('/api/tasks/'+encodeURIComponent(viewing)),
  })
  const running = useQuery({
    queryKey:['tasks','active'], enabled:!!meQ.data, refetchInterval:5000,
    queryFn:()=>apiGet<Page<TaskItem>>('/api/tasks?status=running,starting,pausing&limit=1'),
  })
  const isActive = (item?: TaskItem)=>!!item && ['running','starting','pausing'].includes(item.status)
  const first = running.data?.items[0]
  const activeTaskRow = isActive(viewed.data) ? viewed.data : first?.id===viewing && viewed.data ? undefined : first
  const anyRunning = !!activeTaskRow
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

  const navLinkClass = ({ isActive }: { isActive: boolean }) =>
    cn(
      'flex items-center gap-3 rounded-md px-3 py-2 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
      isActive ? 'bg-primary text-primary-foreground' : 'text-foreground hover:bg-accent',
    )

  const renderNavItem = (item: { to: string; label: string; icon: LucideIcon }, badge?: number) => {
    const Icon = item.icon
    return (
      <li key={item.to}>
        <NavLink to={item.to} className={navLinkClass} aria-label={item.label} title={collapsed ? item.label : undefined}>
          <Icon className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span className={cn('flex-1 truncate', collapsed && 'hidden md:sr-only')}>{item.label}</span>
          {badge !== undefined && badge > 0 ? (
            <span data-testid="approval-badge" className="rounded-full bg-destructive px-2 py-0.5 text-xs font-bold text-destructive-foreground" aria-label={`${badge} pending approvals`}>
              {badge}
            </span>
          ) : null}
        </NavLink>
      </li>
    )
  }

  const sidebarContent = (
    <>
      <div className="flex h-14 items-center gap-2 border-b border-border px-4">
        <Shield className="h-6 w-6 shrink-0 text-primary" aria-hidden="true" />
        <span className={cn('truncate text-base font-bold tracking-tight', collapsed && 'hidden')}>{brand}</span>
        <span className={cn('ml-auto rounded bg-muted px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground', collapsed && 'hidden')}>
          {publicUiQ.data?.version || '0.2.0a1'}
        </span>
      </div>
      <nav className="flex-1 space-y-5 overflow-y-auto px-3 py-4" aria-label="Main navigation">
        <div>
          <p className={cn('mb-2 px-3 text-xs font-semibold uppercase tracking-wider text-muted-foreground', collapsed && 'hidden')}>Workspace</p>
          <ul className="space-y-1">{workspaceNav.slice(0,5).map(i=>renderNavItem(i,i.to==='/approvals'?pendingCount:undefined))}</ul>
        </div>
        {[{title:'Records',links:workspaceNav.slice(5)},{title:'Administration',links:systemNav}].map(group=>
          <details key={group.title} open={collapsed || group.links.some(i=>i.to===location.pathname)}>
            <summary className={cn('mb-2 cursor-pointer px-3 text-xs font-semibold uppercase tracking-wider text-muted-foreground',collapsed && 'hidden')}>{group.title}</summary>
            <ul className="space-y-1">{group.links.map(i=>renderNavItem(i))}</ul>
          </details>)}
      </nav>
      <div className="space-y-2 border-t border-border p-3 text-xs">
        <p className={cn('px-1 text-muted-foreground', collapsed && 'hidden')}>English</p>
        <div className={cn('flex flex-wrap gap-1', collapsed && 'flex-col')}>
          <Button size="sm" variant="ghost" onClick={() => setPwOpen(true)}>Change password</Button>
          <Button
            size="sm"
            variant="ghost"
            onClick={() => {
              apiSend('POST', '/api/auth/logout', {}).catch(() => undefined).finally(() => {
                qc.clear()
                navigate('/login')
              })
            }}
          >
            Log out
          </Button>
        </div>
      </div>
    </>
  )

  return (
    <div className="min-h-screen bg-background text-foreground">
      <aside className={cn('fixed inset-y-0 left-0 z-30 hidden flex-col border-r border-border bg-card transition-all md:flex', collapsed ? 'w-16' : 'w-60')}>
        {sidebarContent}
      </aside>

      {mobileOpen ? (
        <div className="fixed inset-0 z-40 bg-black/50 md:hidden" onMouseDown={(e) => { if (e.target === e.currentTarget) setMobileOpen(false) }}>
          <aside className="flex h-full w-64 flex-col bg-card" aria-label="Mobile navigation">
            <div className="flex justify-end p-2">
              <Button size="sm" variant="ghost" onClick={() => setMobileOpen(false)} aria-label="Close navigation menu">Close</Button>
            </div>
            {sidebarContent}
          </aside>
        </div>
      ) : null}

      <div className={cn('md:transition-[padding]', collapsed ? 'md:pl-16' : 'md:pl-60')}>
        <header className="sticky top-0 z-20 flex h-14 items-center gap-2 border-b border-border bg-card/95 px-1 backdrop-blur sm:px-3 md:px-4">
          <Button
            size="sm"
            variant="ghost"
            className="md:hidden"
            onClick={() => setMobileOpen(true)}
            aria-label="Open navigation menu"
          >
            <Menu className="h-4 w-4" aria-hidden="true" />
          </Button>
          <Button
            size="sm"
            variant="ghost"
            className="hidden md:inline-flex"
            onClick={() => setCollapsed(!collapsed)}
            aria-label={collapsed ? 'Expand sidebar' : 'Collapse sidebar'}
          >
            {collapsed ? <PanelLeftOpen className="h-4 w-4" aria-hidden="true" /> : <PanelLeftClose className="h-4 w-4" aria-hidden="true" />}
          </Button>

          <Button variant="outline" size="sm" className="min-w-0 flex-1 max-sm:px-1 justify-start text-muted-foreground sm:max-w-xs" onClick={() => setSearchOpen(true)}>
            <Search className="mr-2 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span className="truncate text-xs">Search tasks, findings, assets...</span>
            <kbd className="ml-auto hidden rounded border border-border px-1 font-mono text-[10px] sm:inline">Ctrl K</kbd>
          </Button>

          <div className="ml-auto flex items-center gap-1.5 sm:gap-2">
            <span
              className="hidden items-center gap-1.5 text-xs text-muted-foreground lg:flex"
              data-testid="sse-status"
              data-connected={events.connected}
              data-resync-count={events.resyncCount}
              title={events.connected ? 'Live SSE connected' : 'Live SSE reconnecting'}
            >
              <span className={cn('h-2 w-2 rounded-full', events.connected ? 'bg-emerald-500' : 'bg-amber-500')} aria-hidden="true" />
              {events.connected ? 'Connected' : 'Reconnecting'}
            </span>
            <Button variant="outline" size="sm" className="hidden sm:inline-flex" onClick={() => navigate('/tasks/new')}>New assessment</Button>
            <span className="hidden items-center gap-1.5 rounded-full border border-border px-2 py-1 text-xs xl:flex" title={`Recording proxy status (${proxyQ.data?.ok ? 'proxy reachable' : 'proxy status'})`}>
              <span className={cn('h-2 w-2 rounded-full', recordingOn ? 'bg-emerald-600' : 'bg-slate-400')} aria-hidden="true" />
              {recordingOn ? 'Recording traffic' : 'Proxy off'}
            </span>
            <Button variant="destructive" size="sm" onClick={() => setEmergencyOpen(true)} disabled={false} data-testid="topbar-emergency-stop">
              Emergency stop
            </Button>
            <Button
              size="sm"
              variant="ghost"
              onClick={() => setDark(!dark)}
              aria-label={dark ? 'Switch to light theme' : 'Switch to dark theme'}
            >
              {dark ? <Sun className="h-4 w-4" aria-hidden="true" /> : <Moon className="h-4 w-4" aria-hidden="true" />}
            </Button>
          </div>
        </header>

        <div className={chatVisible ? 'min-[1150px]:pr-[26rem] 2xl:pr-[30rem]' : undefined}>
        <div className="flex flex-wrap items-center gap-2 border-b border-border bg-muted/30 px-3 py-2 text-xs sm:px-4" data-testid="assessment-context-bar">
          <label htmlFor="global-assessment-selector" className="font-medium text-muted-foreground">Global filter</label>
          <Select
            id="global-assessment-selector"
            data-testid="global-assessment-selector"
            aria-label="Global assessment selector"
            className="h-8 w-full max-w-xs text-xs sm:w-64"
            value={selection}
            onChange={(e) => setSelection(e.target.value)}
          >
            <option value="all">All assessments (aggregate)</option>
            <option value="standalone">Standalone (unassigned)</option>
            {(tasksQ.data?.items || []).map((t) => (
              <option key={t.id} value={t.id}>{t.name} ({t.status})</option>
            ))}
            {mode === 'assessment' && !selectedTaskRow ? <option value={selection}>Selected assessment ({selection.slice(0, 8)})</option> : null}
          </Select>
          <span className="text-muted-foreground" data-testid="selected-context-label">
            {viewing ? 'Viewing '+(viewed.data?.name || 'assessment')+' · independent of global filter' : mode==='all'?'Aggregate view':mode==='standalone'?'Unassigned':'Filtered by assessment'}
          </span>
          <span className="ml-auto" data-testid="running-assessment-indicator">
            {running.isError || viewed.isError ? 'Runtime refresh failed' : activeTaskRow ?
              <NavLink className="font-medium text-teal-700 underline dark:text-teal-300" to={'/tasks/'+activeTaskRow.id}>{activeTaskRow.name} · {activeTaskRow.status}</NavLink>
              : running.isLoading || viewed.isLoading ? 'Checking runtime…' : 'No assessment currently running'}
          </span>
        </div>

        <main className="mx-auto max-w-[1600px] p-3 sm:p-5" id="main-content">
          <Outlet />
          {anyRunning ? <span className="sr-only">Tasks running</span> : null}
        </main>
        </div>
      </div>

      <Modal open={searchOpen} onClose={() => setSearchOpen(false)} title="Global search">
        <label htmlFor="global-search-input" className="sr-only">Search tasks, findings, assets</label>
        <Input id="global-search-input" value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search tasks, findings, assets" data-autofocus />
        <div className="mt-3 space-y-2 text-sm">
          {(searchQ.data?.tasks || []).map((t) => (
            <button key={t.id} type="button" className="block w-full rounded-md border border-border p-2 text-left hover:bg-accent" onClick={() => { setSearchOpen(false); navigate(`/tasks/${t.id}`) }}>
              Task: {t.name}
            </button>
          ))}
          {(searchQ.data?.findings || []).map((f) => (
            <button key={f.id} type="button" className="block w-full rounded-md border border-border p-2 text-left hover:bg-accent" onClick={() => { setSearchOpen(false); navigate(`/findings?expand=${f.id}`) }}>
              Finding: {f.title}
            </button>
          ))}
          {(searchQ.data?.assets || []).map((a) => (
            <button key={a.id} type="button" className="block w-full rounded-md border border-border p-2 text-left font-mono text-xs hover:bg-accent" onClick={() => { setSearchOpen(false); navigate(`/assets?asset=${a.id}`) }}>
              Asset: {a.value}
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
