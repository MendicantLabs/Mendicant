import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { apiGet } from '@/api/client'
import { TaskDetailPage } from './TaskDetailPage'

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return { ...actual, apiGet: vi.fn(), apiSend: vi.fn() }
})

vi.mock('@/components/AssessmentContext', () => ({
  useAssessment: () => ({ selection: null, setSelection: vi.fn() }),
}))
vi.mock('@/components/Toaster', () => ({ useToast: () => ({ pushToast: vi.fn() }) }))
vi.mock('@/components/AssignmentDetailsModal', () => ({
  AssignmentDetailsModal: ({ taskId, intentId, onClose }: { taskId: string; intentId: string | null; onClose: () => void }) => intentId ? (
    <div role="dialog" data-testid="assignment-probe" data-task-id={taskId} data-intent-id={intentId}>
      Assignment {intentId}<button onClick={onClose}>Close assignment probe</button>
    </div>
  ) : null,
}))
vi.mock('@/components/ActivityMonitor', () => ({ ActivityMonitor: () => <div>Trace fixture</div> }))
vi.mock('@/components/ReviewChat', () => ({ ReviewChat: () => null }))
vi.mock('@/components/AssessmentGraphPanel', () => ({ AssessmentGraphPanel: () => null }))
vi.mock('@/components/oversight/OversightWorkspace', () => ({ OversightWorkspace: () => null }))
vi.mock('./ChatPage', () => ({ ChatPanel: () => null }))

const mockGet = apiGet as unknown as ReturnType<typeof vi.fn>
const clients: QueryClient[] = []

function LocationProbe() {
  const location = useLocation()
  const navigate = useNavigate()
  return <>
    <output data-testid="location-search">{location.search}</output>
    <button onClick={() => navigate('/tasks/task-2?tab=traces&intent_id=intent-2')}>Open second assessment trace</button>
  </>
}

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  clients.push(client)
  render(
    <MemoryRouter initialEntries={['/tasks/task-1?tab=traces&intent_id=intent-1']}>
      <QueryClientProvider client={client}>
        <LocationProbe />
        <Routes><Route path="/tasks/:taskId" element={<TaskDetailPage />} /></Routes>
      </QueryClientProvider>
    </MemoryRouter>,
  )
}

beforeEach(() => {
  mockGet.mockReset()
  mockGet.mockImplementation((path: string) => {
    if (path === '/api/tasks/task-1' || path === '/api/tasks/task-2') {
      const id = path.endsWith('task-1') ? 'task-1' : 'task-2'
      return Promise.resolve({ id, name: id, status: 'running', mode: 'guided', scope: {}, state_version: 1 })
    }
    if (path.endsWith('/overview')) return Promise.resolve({})
    if (path.includes('/intents?')) return Promise.resolve({ items: [], total: 0 })
    if (path.startsWith('/api/approvals?')) return Promise.resolve({ items: [], total: 0 })
    return Promise.reject(new Error(`Unexpected GET ${path}`))
  })
})

afterEach(() => {
  cleanup()
  clients.splice(0).forEach((client) => client.clear())
})

describe('TaskDetailPage trace assignment navigation', () => {
  it('opens the trace intent, clears it on close, and resets it across assessments', async () => {
    mount()
    const first = await screen.findByTestId('assignment-probe')
    expect(first.getAttribute('data-task-id')).toBe('task-1')
    expect(first.getAttribute('data-intent-id')).toBe('intent-1')

    fireEvent.click(screen.getByRole('button', { name: 'Close assignment probe' }))
    await waitFor(() => expect(screen.queryByTestId('assignment-probe')).toBeNull())
    expect(screen.getByTestId('location-search').textContent).toBe('?tab=traces')
    await new Promise((resolve) => setTimeout(resolve, 0))
    expect(screen.queryByTestId('assignment-probe')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Open second assessment trace' }))
    const second = await screen.findByTestId('assignment-probe')
    expect(second.getAttribute('data-task-id')).toBe('task-2')
    expect(second.getAttribute('data-intent-id')).toBe('intent-2')
    expect(screen.getByTestId('task-detail-page').getAttribute('data-task-id')).toBe('task-2')
  })
})
