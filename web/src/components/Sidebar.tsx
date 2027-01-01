import { useEffect, useRef, useState } from 'react'
import { Link, NavLink, useLocation } from 'react-router-dom'
import {
  Activity, Bot, Boxes, ChevronDown, ChevronsUpDown, CircleCheckBig, Cpu, FileChartColumn,
  FileText, FolderOpen, KeyRound, Layers3, LayoutDashboard, LogOut, MessagesSquare,
  Network, Puzzle, Settings, ShieldAlert, SlidersHorizontal, SquareTerminal, Wrench, X, type LucideIcon,
} from 'lucide-react'
import { cn } from '@/lib/utils'
import { Brand } from './Brand'
import { Button } from './ui/button'

interface NavItem {
  to: string
  label: string
  icon: LucideIcon
}

const workspace: NavItem[] = [
  { to: '/dashboard', label: 'Dashboard', icon: LayoutDashboard },
  { to: '/tasks', label: 'Assessments', icon: Layers3 },
  { to: '/findings', label: 'Findings', icon: ShieldAlert },
  { to: '/assets', label: 'Assets', icon: Boxes },
  { to: '/approvals', label: 'Approvals', icon: CircleCheckBig },
  { to: '/reports', label: 'Reports', icon: FileChartColumn },
]

const records: NavItem[] = [
  { to: '/traffic', label: 'Traffic', icon: Activity },
  { to: '/tool-executions', label: 'Tool executions', icon: SquareTerminal },
  { to: '/llm-recordings', label: 'LLM recordings', icon: MessagesSquare },
  { to: '/workspace', label: 'Workspace', icon: FolderOpen },
]

const system: NavItem[] = [
  { to: '/settings/llm', label: 'LLM profiles', icon: Cpu },
  { to: '/settings/agent', label: 'Agents', icon: Bot },
  { to: '/settings/mcp', label: 'MCP servers', icon: Network },
  { to: '/settings/skills', label: 'Skills', icon: Puzzle },
  { to: '/settings/tools', label: 'Tools', icon: Wrench },
  { to: '/settings/logs', label: 'Logs', icon: FileText },
  { to: '/settings/system', label: 'System', icon: SlidersHorizontal },
]

interface SidebarProps {
  compact?: boolean
  brand: string
  version: string
  username: string
  pending: number
  onPassword: () => void
  onLogout: () => void
  onClose?: () => void
}

export function Sidebar({ compact, brand, version, username, pending, onPassword, onLogout, onClose }: SidebarProps) {
  const { pathname } = useLocation()
  const [accountOpen, setAccountOpen] = useState(false)
  const navRef = useRef<HTMLElement>(null)
  const accountRef = useRef<HTMLDivElement>(null)
  const triggerRef = useRef<HTMLButtonElement>(null)
  const initials = username.split(/[ ._-]+/).slice(0, 2).map((word) => word[0]).join('').toUpperCase()
  const settingsActive = pathname.startsWith('/settings/')
  useEffect(() => {
    navRef.current?.querySelector('[aria-current="page"]')?.scrollIntoView({ block: 'nearest' })
  }, [pathname, compact])
  useEffect(() => {
    if (!accountOpen) return
    function dismiss(e: Event) {
      if (!accountRef.current?.contains(e.target as Node)) setAccountOpen(false)
    }
    document.addEventListener('pointerdown', dismiss)
    document.addEventListener('focusin', dismiss)
    return () => {
      document.removeEventListener('pointerdown', dismiss)
      document.removeEventListener('focusin', dismiss)
    }
  }, [accountOpen])

  const navClass = cn('relative flex h-10 items-center gap-3 rounded-md text-[14px] font-medium tracking-[-0.01em] transition-colors',
    compact ? 'justify-center' : 'px-3')
  const idle = 'text-foreground/75 hover:bg-accent/70 hover:text-foreground'

  const navItem = ({ to, label, icon: Icon }: NavItem) => (
    <li key={to}>
      <NavLink to={to} onClick={onClose} title={compact ? label : undefined} aria-label={label}
        className={({ isActive }) => cn(navClass, isActive ? 'bg-primary/[0.11] font-semibold text-primary' : idle)}>
        <Icon size={18} strokeWidth={1.75} aria-hidden="true" />
        {!compact && <span className="flex-1 truncate">{label}</span>}
        {to === '/approvals' && pending > 0 && (
          <span data-testid="approval-badge" aria-label={pending + ' pending approvals'}
            className={cn('rounded-sm bg-medium/15 text-center text-[11px] font-semibold text-medium',
              compact ? 'absolute right-0 top-0 min-w-3.5 bg-card' : 'min-w-5 px-1 leading-5')}>
            {pending}
          </span>
        )}
      </NavLink>
    </li>
  )

  return (
    <>
      <div className={cn('flex h-16 shrink-0 items-center justify-between text-[21px]', compact ? 'justify-center' : 'px-6')}>
        <Link to="/dashboard" className="min-w-0" onClick={onClose}><Brand name={brand} compact={compact} /></Link>
        {onClose && <Button size="icon" variant="ghost" onClick={onClose} aria-label="Close navigation menu"><X size={18} /></Button>}
      </div>
      <nav ref={navRef} className={cn('flex min-h-0 flex-1 flex-col overflow-y-auto pb-4 pt-5', compact ? 'px-3' : 'px-3.5')} aria-label="Main navigation">
        {[{ title: 'Workspace', items: workspace }, { title: 'Monitoring', items: records }].map(({ title, items }) => (
          <div key={title} className={compact ? 'mb-3 border-b pb-3' : 'mb-7'}>
            {!compact && <p className="eyebrow mb-2 px-3 text-muted-foreground/90">{title}</p>}
            <ul className="space-y-0.5">{items.map(navItem)}</ul>
          </div>
        ))}
        <details className="group mt-auto" open={compact || settingsActive}
          onToggle={(e) => {
            if (e.currentTarget.open && !compact) e.currentTarget.scrollIntoView({ block: 'nearest' })
          }}>
          <summary className={cn(navClass, idle, 'list-none [&::-webkit-details-marker]:hidden', compact && 'hidden')}>
            <Settings size={18} strokeWidth={1.75} />
            Settings
            <ChevronDown className="ml-auto transition-transform group-open:rotate-180" size={15} />
          </summary>
          <ul className={cn('space-y-0.5', !compact && 'mt-2 border-l pl-2 ml-5')}>{system.map(navItem)}</ul>
        </details>
      </nav>
      <div ref={accountRef} className={cn('relative border-t py-3', compact ? 'px-2' : 'px-3.5')}
        onKeyDown={(e) => {
          if (accountOpen && e.key === 'Escape') {
            e.preventDefault()
            setAccountOpen(false)
            triggerRef.current?.focus()
          }
        }}>
        <button type="button" aria-label="Account options" aria-expanded={accountOpen} ref={triggerRef}
          className={cn('flex w-full items-center gap-3 rounded-md py-2 text-left hover:bg-accent', compact ? 'justify-center' : 'px-2')}
          onClick={() => setAccountOpen(!accountOpen)}>
          <span className="grid size-9 shrink-0 place-items-center rounded-full border border-primary/20 bg-primary/10 text-[13px] font-semibold text-primary">{initials}</span>
          {!compact && <>
            <span className="min-w-0 flex-1">
              <span className="block truncate text-[13px] font-semibold">{username}</span>
              <span className="block text-xs text-muted-foreground">Administrator</span>
            </span>
            <ChevronsUpDown size={16} className="text-muted-foreground" />
          </>}
        </button>
        {accountOpen && (
          <div className="absolute bottom-[calc(100%-4px)] left-3 z-10 w-52 rounded-lg border bg-popover p-1.5 shadow-xl">
            <div className="truncate px-3 py-2 text-xs text-muted-foreground">{brand} · v{version}</div>
            <Button className="w-full justify-start gap-2" variant="ghost" size="sm" onClick={() => { setAccountOpen(false); onPassword() }}>
              <KeyRound size={15} />Change password
            </Button>
            <Button className="w-full justify-start gap-2" variant="ghost" size="sm" onClick={onLogout}>
              <LogOut size={15} />Log out
            </Button>
          </div>
        )}
      </div>
    </>
  )
}

export function MobileSidebar(props: SidebarProps) {
  const dialog = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const el = dialog.current!
    el.showModal()
    return () => el.close()
  }, [])
  return (
    <dialog ref={dialog} onCancel={props.onClose} aria-label="Mobile navigation"
      onClick={(e) => { if (e.target === e.currentTarget) props.onClose?.() }}
      className="fixed inset-y-0 left-0 m-0 h-dvh max-h-none w-72 bg-sidebar text-foreground backdrop:bg-black/60 backdrop:backdrop-blur-sm">
      <aside className="flex h-full flex-col"><Sidebar {...props} /></aside>
    </dialog>
  )
}
