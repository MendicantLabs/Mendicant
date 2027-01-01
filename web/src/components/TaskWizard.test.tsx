import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { apiGet, apiSend } from '@/api/client'
import { TaskWizard } from './TaskWizard'

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return { ...actual, apiGet: vi.fn(), apiSend: vi.fn() }
})

const mockGet = apiGet as unknown as ReturnType<typeof vi.fn>
const mockSend = apiSend as unknown as ReturnType<typeof vi.fn>
const queryClients: QueryClient[] = []

function LocationProbe() {
  const location = useLocation()
  return <output data-testid="pathname">{location.pathname}</output>
}

function mountWizard() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  queryClients.push(qc)
  return render(
    <MemoryRouter initialEntries={['/tasks/new']}>
      <QueryClientProvider client={qc}>
        <LocationProbe />
        <TaskWizard />
      </QueryClientProvider>
    </MemoryRouter>,
  )
}

async function reachFinalStep() {
  fireEvent.change(await screen.findByLabelText(/^Name/), { target: { value: 'Draft lifecycle test' } })
  fireEvent.change(screen.getByLabelText(/^Objective/), { target: { value: 'Save without executing' } })
  fireEvent.click(screen.getByRole('button', { name: 'Next' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Next' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Next' }))
  return screen.findByRole('button', { name: 'Create task' })
}

beforeEach(() => {
  mockGet.mockReset()
  mockSend.mockReset()
  mockGet.mockImplementation((path: string) => {
    if (path === '/api/tasks?limit=200') return Promise.resolve({ items: [], total: 0 })
    if (path === '/api/llm-profiles') return Promise.resolve({ items: [], total: 0 })
    return Promise.reject(new Error(`Unexpected GET ${path}`))
  })
})

afterEach(() => {
  cleanup()
  queryClients.splice(0).forEach((client) => client.clear())
})

describe('TaskWizard lifecycle contract', () => {
  it('creates only a draft and reuses one idempotency key on retry', async () => {
    mockSend
      .mockRejectedValueOnce(new Error('Temporary create failure'))
      .mockResolvedValueOnce({ id: 'task-1', status: 'draft', started_at: null })
    mountWizard()
    const createButton = await reachFinalStep()

    expect(screen.queryByRole('button', { name: /Create & start/i })).toBeNull()
    fireEvent.click(createButton)
    await screen.findByRole('alert')
    expect(mockSend).toHaveBeenCalledTimes(1)

    fireEvent.click(await screen.findByRole('button', { name: 'Create task' }))
    await waitFor(() => expect(screen.getByTestId('pathname').textContent).toBe('/tasks/task-1'))
    expect(mockSend).toHaveBeenCalledTimes(2)

    const calls = mockSend.mock.calls
    expect(calls.every((call) => call[0] === 'POST' && call[1] === '/api/tasks')).toBe(true)
    expect(calls.some((call) => String(call[1]).endsWith('/start') || String(call[1]).endsWith('/resume'))).toBe(false)
    const firstKey = calls[0][3]?.headers?.['Idempotency-Key']
    const retryKey = calls[1][3]?.headers?.['Idempotency-Key']
    expect(firstKey).toMatch(/^task-create:/)
    expect(firstKey.length).toBeLessThanOrEqual(64)
    expect(retryKey).toBe(firstKey)
  })

  it('guards a pending create against duplicate submissions', async () => {
    let resolveCreate: ((value: { id: string; status: string }) => void) | undefined
    mockSend.mockImplementation(() => new Promise((resolve) => { resolveCreate = resolve }))
    mountWizard()
    const createButton = await reachFinalStep()

    fireEvent.click(createButton)
    const pendingButton = await screen.findByRole('button', { name: 'Creating draft…' })
    expect((pendingButton as HTMLButtonElement).disabled).toBe(true)
    fireEvent.click(pendingButton)
    expect(mockSend).toHaveBeenCalledTimes(1)

    resolveCreate?.({ id: 'task-2', status: 'draft' })
    await waitFor(() => expect(screen.getByTestId('pathname').textContent).toBe('/tasks/task-2'))
    expect(mockSend).toHaveBeenCalledTimes(1)
  })
})
