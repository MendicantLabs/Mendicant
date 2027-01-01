import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { apiGet, apiSend } from '@/api/client'
import { AssignmentDetailsModal } from './AssignmentDetailsModal'

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return { ...actual, apiGet: vi.fn(), apiSend: vi.fn() }
})

const toastMock = vi.hoisted(() => vi.fn())
vi.mock('./Toaster', () => ({ useToast: () => ({ pushToast: toastMock }) }))

const mockGet = apiGet as unknown as ReturnType<typeof vi.fn>
const mockSend = apiSend as unknown as ReturnType<typeof vi.fn>
const clients: QueryClient[] = []

function mount(props: { taskStatus?: string; archived?: boolean } = {}, onClose = vi.fn()) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  clients.push(client)
  render(
    <QueryClientProvider client={client}>
      <AssignmentDetailsModal
        taskId="task-1"
        taskStatus={props.taskStatus || 'running'}
        archived={props.archived}
        intentId="intent-1"
        onClose={onClose}
      />
    </QueryClientProvider>,
  )
  return onClose
}

beforeEach(() => {
  mockGet.mockReset()
  mockSend.mockReset()
  toastMock.mockReset()
  mockGet.mockResolvedValue({ id: 'intent-1', engagement_id: 'task-1', task_id: 'task-1', status: 'failed', instruction: 'Recorded assignment' })
})

afterEach(() => {
  cleanup()
  clients.splice(0).forEach((client) => client.clear())
})

describe('AssignmentDetailsModal', () => {
  it('re-queues an eligible failed intent once while the mutation is pending', async () => {
    let finish: ((value: unknown) => void) | undefined
    mockSend.mockReturnValue(new Promise((resolve) => { finish = resolve }))
    const onClose = mount()
    const button = await screen.findByRole('button', { name: 'Re-queue as new' })

    fireEvent.click(button)
    expect((await screen.findByRole('button', { name: 'Re-queueing…' }) as HTMLButtonElement).disabled).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: 'Re-queueing…' }))
    expect(mockSend).toHaveBeenCalledTimes(1)
    expect(mockSend).toHaveBeenCalledWith('POST', '/api/intents/intent-1/requeue-as-new', {})

    finish?.({ id: 'intent-2' })
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1))
  })

  it.each([
    { taskStatus: 'completed', archived: false },
    { taskStatus: 'stopped', archived: false },
    { taskStatus: 'failed', archived: false },
    { taskStatus: 'archived', archived: false },
    { taskStatus: 'running', archived: true },
  ])('hides Re-queue for historical task $taskStatus (archived=$archived)', async ({ taskStatus, archived }) => {
    mount({ taskStatus, archived })
    expect(await screen.findByText('Recorded assignment')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Re-queue as new' })).toBeNull()
    expect(screen.getByTestId('assignment-requeue-unavailable').textContent).toContain('lifecycle or read-only')
    expect(mockSend).not.toHaveBeenCalled()
  })

  it('does not offer Re-queue for an ineligible intent status', async () => {
    mockGet.mockResolvedValue({ id: 'intent-1', engagement_id: 'task-1', status: 'queued', instruction: 'Queued assignment' })
    mount()
    expect(await screen.findByText('Queued assignment')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Re-queue as new' })).toBeNull()
    expect(screen.getByTestId('assignment-requeue-unavailable').textContent).toContain('failed or interrupted')
  })

  it('rejects a cross-assessment deep link without exposing assignment details or mutations', async () => {
    mockGet.mockResolvedValue({ id: 'intent-1', engagement_id: 'task-2', status: 'failed', instruction: 'Other assessment secret instruction' })
    mount()
    expect(await screen.findByText(/belongs to a different assessment/)).toBeTruthy()
    expect(screen.queryByText('Other assessment secret instruction')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Re-queue as new' })).toBeNull()
    expect(mockSend).not.toHaveBeenCalled()
  })
})
