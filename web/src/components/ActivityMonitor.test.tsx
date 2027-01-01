import { afterEach, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, fireEvent } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { ActivityMonitor } from './ActivityMonitor'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

function mount() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <MemoryRouter>
      <QueryClientProvider client={qc}>
        <ActivityMonitor taskId="fixture" intents={[]} showIntent={() => {}} />
      </QueryClientProvider>
    </MemoryRouter>,
  )
}

it('filters by worker and shows recorded errors independently of connection status', async () => {
  const fetch = vi.fn(async (path: string) =>
    Response.json(
      path.endsWith('/workers')
        ? { items: [{ worker_id: 'w-1', status: 'idle', error: 'Fixture error' }] }
        : { items: [{ id: 9, worker_id: 'w-1', kind: 'record', summary: 'Review record' }], total: 1 },
    ),
  )
  vi.stubGlobal('fetch', fetch)
  mount()
  fireEvent.click(await screen.findByRole('button', { name: /w-1/ }))
  fireEvent.click(screen.getByText('Reported error'))
  expect(screen.getByText('Fixture error')).toBeTruthy()
  expect(await screen.findByText('Review record', {selector:'span'})).toBeTruthy()
  expect(
    fetch.mock.calls.some(([url]) => url.includes('/fixture/traces?') && url.includes('worker_id=w-1')),
  ).toBe(true)
})

it('does not represent unavailable activity as empty history', async () => {
  vi.stubGlobal('fetch', async () => Response.json({}, { status: 503 }))
  mount()
  expect(await screen.findByText(/Activity unavailable/)).toBeTruthy()
  expect(screen.queryByText(/No activity recorded/)).toBeNull()
})

it.each(['success', 'error', 'timeout', 'blocked', 'rejected', 'interrupted'])(
  'keeps retrieval success separate from source execution outcome %s',
  async (sourceStatus) => {
    vi.stubGlobal('fetch', vi.fn(async (path: string) => {
      if (path.endsWith('/workers')) return Response.json({ items: [] })
      if (path.includes('/traces')) {
        return Response.json({
          items: [{
            id: 10,
            step_index: 2,
            worker_id: 'w-1',
            kind: 'tool_result',
            tool_name: 'read_artifact',
            summary: 'Read source artifact',
            retrieval_status: 'success',
            outcome: 'success',
            source_exit_status: sourceStatus,
            source_timed_out: sourceStatus === 'timeout',
            source_blocked_by_scope: sourceStatus === 'blocked',
            source_tool_execution_id: 'source-1',
          }],
          total: 1,
        })
      }
      if (path.endsWith('/api/ready')) return Response.json({ ready: true })
      return Response.json({ configured: true, ok: true })
    }))
    mount()
    expect(await screen.findByText('Retrieval')).toBeTruthy()
    expect(screen.getByText('Source')).toBeTruthy()
    fireEvent.click(screen.getAllByText('Read source artifact')[0])
    expect(screen.getByText(`Artifact retrieval: success. Source execution: ${sourceStatus}.`)).toBeTruthy()
  },
)
