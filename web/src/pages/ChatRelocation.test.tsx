import type { ReactNode } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { apiGet, apiSend } from '@/api/client'
import { ToastProvider } from '@/components/Toaster'
import { AssessmentProvider } from '@/components/AssessmentContext'
import App from '@/App'
import { TasksPage } from './TasksPage'
import { ChatPanel } from './ChatPage'
import type { ChatSessionItem } from '@/api/types'

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return { ...actual, apiGet: vi.fn(), apiSend: vi.fn() }
})

vi.mock('@/hooks/useMendicantEvents', () => {
  const subscribe = vi.fn(() => () => {})
  return {
    useMendicantEvents: () => ({ connected: true, resyncCount: 0, subscribe }),
    MendicantEventsProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
  }
})

vi.mock('@/pages/DashboardPage', () => ({
  DashboardPage: () => <div data-testid="dashboard-route">Dashboard</div>,
}))

const mockGet = apiGet as unknown as ReturnType<typeof vi.fn>
const mockSend = apiSend as unknown as ReturnType<typeof vi.fn>

const sessions: ChatSessionItem[] = [
  { id: 'session-a', engagement_id: 'task-1', kind: 'task', title: 'Worker Alpha', mode: 'guided' },
  { id: 'session-b', engagement_id: 'task-2', kind: 'task', title: 'Worker Beta', mode: 'guided' },
]

function installApiMock(overrides: { scopedSessions?: () => Promise<unknown> } = {}) {
  mockGet.mockImplementation((path: string) => {
    if (path === '/api/auth/me') return Promise.resolve({ username: 'admin' })
    if (path === '/api/settings/public-ui') return Promise.resolve({ brand_name: 'Mendicant', version: 'test', theme: 'dark' })
    if (path === '/api/proxy/status') return Promise.resolve({ configured: false, ok: false })
    if (path === '/api/settings/proxy') return Promise.resolve({ proxy_enabled: false })
    if (path === '/api/chat/sessions?limit=200&archived=false') return Promise.resolve({ items: sessions, total: 2 })
    if (path === '/api/chat/sessions?limit=200&archived=false&engagement_id=task-1') {
      if (overrides.scopedSessions) return overrides.scopedSessions()
      return Promise.resolve({ items: sessions.filter((s) => s.engagement_id === 'task-1'), total: 1 })
    }
    if (path === '/api/tasks?limit=200' || path === '/api/tasks?limit=200&archived=false') {
      return Promise.resolve({
        items: [
          { id: 'task-1', name: 'Assessment One', status: 'draft' },
          { id: 'task-2', name: 'Assessment Two', status: 'draft' },
        ],
        total: 2,
      })
    }
    if (path.startsWith('/api/tasks?')) return Promise.resolve({ items: [], total: 0 })
    const messages = path.match(/^\/api\/chat\/sessions\/(session-[ab])\/messages\?limit=200$/)
    if (messages) {
      const id = messages[1] === 'session-a' ? 1 : 2
      return Promise.resolve({
        items: [{ id, role: 'assistant', content: id === 1 ? 'Alpha full history' : 'Beta full history' }],
        active_run: null,
      })
    }
    const session = sessions.find((s) => path === `/api/chat/sessions/${s.id}`)
    if (session) return Promise.resolve(session)
    if (path === '/api/llm-profiles' || path.startsWith('/api/approvals?')) {
      return Promise.resolve({ items: [], total: 0, pending_count: 0 })
    }
    return Promise.resolve({ items: [], total: 0 })
  })
  mockSend.mockResolvedValue({})
}

function queryClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  window.history.replaceState({}, '', '/')
})

describe('assessment chat relocation', () => {
  it('removes the standalone navigation item and redirects a stale route to the dashboard', async () => {
    installApiMock()
    window.history.replaceState({}, '', '/chat')
    render(
      <QueryClientProvider client={queryClient()}>
        <ToastProvider>
          <App />
        </ToastProvider>
      </QueryClientProvider>,
    )

    expect(await screen.findByTestId('dashboard-route')).toBeTruthy()
    await waitFor(() => expect(window.location.pathname).toBe('/dashboard'))
    const nav = screen.getByRole('navigation', { name: 'Main navigation' })
    expect(within(nav).queryByRole('link', { name: 'Chat' })).toBeNull()
    expect(within(nav).queryByRole('link', { name: 'Assessments' })).not.toBeNull()
    expect(screen.queryByTestId('chat-page')).toBeNull()
  })

  it('routes a standalone session link into an available assessment workspace', async () => {
    installApiMock()
    function WorkspaceProbe() {
      const location = useLocation()
      return <div data-testid="workspace-probe">{location.pathname}{location.search}</div>
    }
    render(
      <MemoryRouter initialEntries={['/tasks?session=standalone-session']}>
        <QueryClientProvider client={queryClient()}>
          <ToastProvider>
            <AssessmentProvider>
              <Routes>
                <Route path="/tasks" element={<TasksPage />} />
                <Route path="/tasks/:taskId" element={<WorkspaceProbe />} />
              </Routes>
            </AssessmentProvider>
          </ToastProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    )

    expect(await screen.findByTestId('workspace-probe')).toHaveProperty(
      'textContent',
      '/tasks/task-1?chat=open&session=standalone-session',
    )
  })

  it('defaults to all agent sessions, opens full history, and narrows to the fixed assessment', async () => {
    installApiMock()
    render(
      <MemoryRouter>
        <QueryClientProvider client={queryClient()}>
          <ToastProvider>
            <ChatPanel fixedTaskId="task-1" embedded />
          </ToastProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    )

    expect(await screen.findByRole('button', { name: /Worker Alpha/ })).toBeTruthy()
    expect(screen.getByRole('button', { name: /Worker Beta/ })).toBeTruthy()
    expect(screen.getByLabelText('Chat session scope')).toHaveProperty('value', 'all')

    fireEvent.click(screen.getByRole('button', { name: /Worker Beta/ }))
    expect(await screen.findByText('Beta full history')).toBeTruthy()

    fireEvent.change(screen.getByLabelText('Chat session scope'), { target: { value: 'assessment' } })
    await waitFor(() => {
      expect(mockGet).toHaveBeenCalledWith('/api/chat/sessions?limit=200&archived=false&engagement_id=task-1')
    })
    await waitFor(() => expect(screen.queryByRole('button', { name: /Worker Beta/ })).toBeNull())
    expect(screen.getByRole('button', { name: /Worker Alpha/ })).toBeTruthy()
    expect(await screen.findByText('Alpha full history')).toBeTruthy()
  })

  it('honors repeated session deep links without remounting the panel', async () => {
    installApiMock()
    function DeepLinkHarness() {
      const navigate = useNavigate()
      return (
        <>
          <button onClick={() => navigate('/tasks/task-1?chat=open&session=session-b')}>Open Beta link</button>
          <button onClick={() => navigate('/tasks/task-1?chat=open&session=session-a')}>Open Alpha link</button>
          <ChatPanel fixedTaskId="task-1" embedded />
        </>
      )
    }
    render(
      <MemoryRouter initialEntries={['/tasks/task-1?chat=open&session=session-a']}>
        <QueryClientProvider client={queryClient()}>
          <ToastProvider>
            <DeepLinkHarness />
          </ToastProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    )

    expect(await screen.findByText('Alpha full history')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Open Beta link' }))
    expect(await screen.findByText('Beta full history')).toBeTruthy()

    fireEvent.change(screen.getByLabelText('Chat session scope'), { target: { value: 'assessment' } })
    await waitFor(() => expect(screen.queryByRole('button', { name: /Worker Beta/ })).toBeNull())
    fireEvent.click(screen.getByRole('button', { name: 'Open Alpha link' }))
    expect(await screen.findByText('Alpha full history')).toBeTruthy()
    expect(screen.getByLabelText('Chat session scope')).toHaveProperty('value', 'all')

    fireEvent.click(screen.getByRole('tab', { name: 'Standalone' }))
    await waitFor(() => expect(screen.queryByRole('button', { name: /Worker Alpha/ })).toBeNull())
    fireEvent.click(screen.getByRole('button', { name: 'Open Beta link' }))
    expect(await screen.findByText('Beta full history')).toBeTruthy()
    expect(screen.getByRole('tab', { name: 'All' }).getAttribute('aria-selected')).toBe('true')
  })

  it('clears the out-of-scope conversation immediately while the narrowed query is pending', async () => {
    let resolveScoped!: (value: unknown) => void
    installApiMock({ scopedSessions: () => new Promise((resolve) => { resolveScoped = resolve }) })
    render(
      <MemoryRouter>
        <QueryClientProvider client={queryClient()}>
          <ToastProvider>
            <ChatPanel fixedTaskId="task-1" embedded />
          </ToastProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    )

    fireEvent.click(await screen.findByRole('button', { name: /Worker Beta/ }))
    expect(await screen.findByText('Beta full history')).toBeTruthy()
    fireEvent.change(screen.getByLabelText('Chat session scope'), { target: { value: 'assessment' } })
    expect(screen.queryByText('Beta full history')).toBeNull()
    expect(screen.getByTestId('chat-send-button')).toHaveProperty('disabled', true)

    resolveScoped({ items: [sessions[0]], total: 1 })
    expect(await screen.findByText('Alpha full history')).toBeTruthy()
  })

  it('keeps an unlisted legacy retest transcript readable without a main-agent composer', async () => {
    installApiMock()
    const retest: ChatSessionItem = {
      id: 'retest-session',
      engagement_id: 'task-1',
      kind: 'retest',
      participant_role: 'retester',
      participant_subject_id: 'retest-1',
      participant_incarnation_id: 'retest-1',
      title: 'Historical retest',
      mode: 'guided',
    }
    const baseGet = mockGet.getMockImplementation() as ((path: string) => Promise<unknown>) | undefined
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/chat/sessions?limit=200&archived=false') return Promise.resolve({ items: [sessions[0]], total: 201 })
      if (path === '/api/chat/sessions/retest-session') return Promise.resolve(retest)
      if (path === '/api/chat/sessions/retest-session/messages?limit=200') {
        return Promise.resolve({ items: [{ id: 1, role: 'assistant', content: 'Original retest result' }], active_run: null })
      }
      return baseGet?.(path)
    })
    render(
      <MemoryRouter initialEntries={['/chat?session=retest-session']}>
        <QueryClientProvider client={queryClient()}>
          <ToastProvider>
            <ChatPanel />
          </ToastProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    )

    expect(await screen.findByText('Original retest result')).toBeTruthy()
    expect(screen.getByText(/This participant transcript is read-only/)).toBeTruthy()
    expect(screen.queryByTestId('chat-send-button')).toBeNull()
    const oversight = screen.getByRole('link', { name: 'Open oversight participant conversation' })
    expect(oversight.getAttribute('href')).toContain('/tasks/task-1?tab=agents')
    expect(oversight.getAttribute('href')).toContain('retester%3Aretest-1')
    expect(mockSend).not.toHaveBeenCalled()
  })

  it('keeps the hidden out-of-scope conversation unavailable when the narrowed query fails', async () => {
    installApiMock({ scopedSessions: () => Promise.reject(new Error('Scope unavailable')) })
    render(
      <MemoryRouter>
        <QueryClientProvider client={queryClient()}>
          <ToastProvider>
            <ChatPanel fixedTaskId="task-1" embedded />
          </ToastProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    )

    fireEvent.click(await screen.findByRole('button', { name: /Worker Beta/ }))
    expect(await screen.findByText('Beta full history')).toBeTruthy()
    fireEvent.change(screen.getByLabelText('Chat session scope'), { target: { value: 'assessment' } })
    expect(await screen.findByText('Scope unavailable')).toBeTruthy()
    expect(screen.queryByText('Beta full history')).toBeNull()
    expect(screen.getByTestId('chat-send-button')).toHaveProperty('disabled', true)
  })
})


describe('Chat tool retrieval provenance', () => {
  it.each(['success', 'error', 'timeout', 'blocked', 'rejected', 'interrupted'])(
    'labels retrieval success separately from source %s',
    async (sourceStatus) => {
      installApiMock()
      const baseGet = mockGet.getMockImplementation() as ((path: string) => Promise<unknown>) | undefined
      mockGet.mockImplementation((path: string) => {
        if (path === '/api/chat/sessions/session-a/messages?limit=200') {
          return Promise.resolve({
            items: [{
              id: 1,
              role: 'tool',
              content: 'Recorded artifact content',
              payload: {
                tool_name: 'read_artifact',
                retrieval_status: 'success',
                source_exit_status: sourceStatus,
              },
            }],
            active_run: null,
          })
        }
        return baseGet?.(path)
      })
      render(
        <QueryClientProvider client={queryClient()}>
          <MemoryRouter>
            <ToastProvider>
              <ChatPanel fixedTaskId="task-1" embedded />
            </ToastProvider>
          </MemoryRouter>
        </QueryClientProvider>,
      )

      fireEvent.click(await screen.findByRole('button', { name: /Worker Alpha/ }))
      const record = await screen.findByTestId('chat-tool-1')
      expect(record.textContent).toContain('(retrieval success)')
      expect(record.textContent).toContain(`(source ${sourceStatus})`)
    },
  )
})
