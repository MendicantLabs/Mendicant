import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { apiGet } from '@/api/client'
import { ToolExecutionsPage } from './TelemetryPages'

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return { ...actual, apiGet: vi.fn(), fetchArtifactText: vi.fn() }
})

const mockGet = apiGet as unknown as ReturnType<typeof vi.fn>
const queryClients: QueryClient[] = []

const retrieval = {
  id: 'retrieval-1',
  tool_name: 'read_artifact',
  record_kind: 'retrieval',
  exit_status: 'success',
  exit_code: 0,
  timed_out: false,
  retrieval_status: 'success',
  source_tool_execution_id: 'source-1',
  source_exit_status: 'timeout',
  source_exit_code: null,
  source_timed_out: true,
  source_blocked_by_scope: false,
  target_summary: 'artifact-1',
  duration_ms: 2,
  created_at: '2026-01-01T00:00:00Z',
  args: { artifact_id: 'artifact-1' },
}

function mount() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  queryClients.push(qc)
  return render(
    <MemoryRouter>
      <QueryClientProvider client={qc}>
        <ToolExecutionsPage />
      </QueryClientProvider>
    </MemoryRouter>,
  )
}

beforeEach(() => {
  mockGet.mockReset()
  mockGet.mockImplementation((path: string) => {
    if (path === '/api/tool-executions/retrieval-1') return Promise.resolve(retrieval)
    if (path.startsWith('/api/tool-executions?')) return Promise.resolve({ items: [retrieval], total: 1 })
    return Promise.reject(new Error(`Unexpected GET ${path}`))
  })
})

afterEach(() => {
  cleanup()
  queryClients.splice(0).forEach((client) => client.clear())
})

describe('ToolExecutionsPage provenance', () => {
  it('filters timeout and shows retrieval separately from its timed-out source', async () => {
    mount()
    expect(await screen.findByText('Artifact retrieval')).toBeTruthy()
    expect(screen.getByText('Source:')).toBeTruthy()

    fireEvent.change(screen.getByLabelText('Filter by exit status'), { target: { value: 'timeout' } })
    await waitFor(() => {
      expect(mockGet.mock.calls.some(([path]) => String(path).includes('exit_status=timeout'))).toBe(true)
    })
    fireEvent.change(screen.getByLabelText('Filter by source execution status'), { target: { value: 'timeout' } })
    await waitFor(() => {
      expect(mockGet.mock.calls.some(([path]) => String(path).includes('source_exit_status=timeout'))).toBe(true)
    })
    fireEvent.change(screen.getByLabelText('Filter by record kind'), { target: { value: 'retrieval' } })
    await waitFor(() => {
      expect(mockGet.mock.calls.some(([path]) => String(path).includes('record_kind=retrieval'))).toBe(true)
    })
  })

  it.each(['success', 'error', 'timeout', 'blocked', 'rejected', 'interrupted'])(
    'shows source %s details without rewriting retrieval success',
    async (sourceStatus) => {
      mockGet.mockImplementation((path: string) => {
        if (path === '/api/tool-executions/retrieval-1') {
          return Promise.resolve({
            ...retrieval,
            source_exit_status: sourceStatus,
            source_exit_code: sourceStatus === 'success' ? 0 : sourceStatus === 'error' ? 1 : null,
            source_timed_out: sourceStatus === 'timeout',
            source_blocked_by_scope: sourceStatus === 'blocked',
          })
        }
        if (path.startsWith('/api/tool-executions?')) return Promise.resolve({ items: [retrieval], total: 1 })
        return Promise.reject(new Error(`Unexpected GET ${path}`))
      })
      mount()
      fireEvent.click(await screen.findByTestId('tool-exec-row-retrieval-1'))
      expect(await screen.findByTestId('source-execution-outcome')).toBeTruthy()
      expect(screen.getByText('Retrieval:')).toBeTruthy()
      const source = screen.getByTestId('source-execution-outcome')
      expect(source.textContent).toContain(`Status: ${sourceStatus}`)
      expect(source.textContent).toContain(
        `Exit code: ${sourceStatus === 'success' ? '0' : sourceStatus === 'error' ? '1' : 'not recorded'}`,
      )
      expect(source.textContent).toContain(`Timed out: ${String(sourceStatus === 'timeout')}`)
      expect(source.textContent).toContain(`Blocked by scope: ${String(sourceStatus === 'blocked')}`)
    },
  )
})
