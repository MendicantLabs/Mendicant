import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { apiGet } from '@/api/client'
import { AssessmentGraphPanel } from './AssessmentGraphPanel'

const eventMock = vi.hoisted(() => ({ connected: true }))

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return { ...actual, apiGet: vi.fn() }
})

vi.mock('@/hooks/useMendicantEvents', () => ({
  useMendicantEvents: () => ({ connected: eventMock.connected }),
}))

vi.mock('@/components/GraphCanvas', () => ({
  GraphCanvas: ({ nodes, edges, truncated, readOnly, allowRequeue }: { nodes: unknown[]; edges: unknown[]; truncated?: boolean; readOnly?: boolean; allowRequeue?: boolean }) => (
    <div data-testid="graph-canvas">{`${nodes.length} nodes, ${edges.length} edges, truncated=${Boolean(truncated)}, readOnly=${Boolean(readOnly)}, allowRequeue=${Boolean(allowRequeue)}`}</div>
  ),
}))

const mockGet = apiGet as unknown as ReturnType<typeof vi.fn>
const clients: QueryClient[] = []

function mount(props: { taskId?: string; taskStatus?: string; readOnly?: boolean } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  clients.push(client)
  const view = render(
    <QueryClientProvider client={client}>
      <AssessmentGraphPanel taskId={props.taskId || 'task-1'} taskStatus={props.taskStatus || 'running'} readOnly={props.readOnly} />
    </QueryClientProvider>,
  )
  return { client, ...view }
}

beforeEach(() => {
  mockGet.mockReset()
  eventMock.connected = true
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  clients.splice(0).forEach((client) => client.clear())
})

describe('AssessmentGraphPanel', () => {
  it('uses the existing task-scoped exploration and asset graph endpoints', async () => {
    mockGet.mockImplementation((path: string) => Promise.resolve(
      path.endsWith('/exploration')
        ? { nodes: [{ id: 'node-1' }], edges: [{ src: 'node-1', dst: 'node-2', relation: 'next' }], truncated: true }
        : { nodes: [{ id: 'asset-1' }, { id: 'asset-2' }], edges: [] },
    ))
    mount()

    expect((await screen.findByTestId('graph-canvas')).textContent).toBe('1 nodes, 1 edges, truncated=true, readOnly=false, allowRequeue=true')
    expect(mockGet).toHaveBeenCalledWith('/api/tasks/task-1/graph/exploration', expect.anything())

    fireEvent.click(screen.getByRole('button', { name: 'Asset graph' }))
    expect((await screen.findByTestId('graph-canvas')).textContent).toBe('2 nodes, 0 edges, truncated=false, readOnly=false, allowRequeue=true')
    expect(mockGet).toHaveBeenCalledWith('/api/tasks/task-1/graph/assets', expect.anything())
  })

  it('keeps initial API failures distinct from an empty graph and supports retry', async () => {
    mockGet
      .mockRejectedValueOnce(new Error('Graph storage unavailable'))
      .mockResolvedValueOnce({ nodes: [], edges: [] })
    mount()

    expect((await screen.findByRole('alert')).textContent).toContain('Graph storage unavailable')
    expect(screen.queryByTestId('graph-canvas')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: /Retry/ }))
    expect((await screen.findByTestId('graph-canvas')).textContent).toContain('0 nodes, 0 edges')
  })

  it('retains rendered evidence when a background refresh fails', async () => {
    mockGet
      .mockResolvedValueOnce({ nodes: [{ id: 'node-1' }], edges: [] })
      .mockRejectedValueOnce(new Error('Refresh unavailable'))
    const { client } = mount()
    expect((await screen.findByTestId('graph-canvas')).textContent).toContain('1 nodes')

    await act(async () => {
      await client.invalidateQueries({ queryKey: ['assessment-graph', 'task-1', 'exploration'] })
    })
    expect((await screen.findByRole('alert')).textContent).toContain('Refresh unavailable')
    expect(screen.getByTestId('graph-canvas').textContent).toContain('1 nodes')
  })

  it('distinguishes paused, disconnected, draft, and historical states', async () => {
    mockGet.mockResolvedValue({ nodes: [], edges: [] })
    const view = mount({ taskStatus: 'paused' })
    expect(await screen.findByTestId('graph-paused-state')).toBeTruthy()
    expect(screen.queryByTestId('graph-historical-state')).toBeNull()

    eventMock.connected = false
    view.rerender(
      <QueryClientProvider client={view.client}>
        <AssessmentGraphPanel taskId="task-1" taskStatus="running" />
      </QueryClientProvider>,
    )
    expect(await screen.findByTestId('graph-disconnected-state')).toBeTruthy()

    eventMock.connected = true
    view.rerender(
      <QueryClientProvider client={view.client}>
        <AssessmentGraphPanel taskId="task-1" taskStatus="draft" />
      </QueryClientProvider>,
    )
    expect(await screen.findByTestId('graph-draft-state')).toBeTruthy()
    expect(screen.getByTestId('graph-canvas').textContent).toContain('allowRequeue=false')

    view.rerender(
      <QueryClientProvider client={view.client}>
        <AssessmentGraphPanel taskId="task-1" taskStatus="completed" />
      </QueryClientProvider>,
    )
    expect(await screen.findByTestId('graph-historical-state')).toBeTruthy()
    expect(screen.getByTestId('graph-canvas').textContent).toContain('readOnly=true')
    expect(screen.getByTestId('graph-canvas').textContent).toContain('allowRequeue=false')

    view.rerender(
      <QueryClientProvider client={view.client}>
        <AssessmentGraphPanel taskId="task-1" taskStatus="stopping" />
      </QueryClientProvider>,
    )
    expect(await screen.findByTestId('graph-historical-state')).toBeTruthy()
    expect(screen.getByTestId('graph-canvas').textContent).toContain('readOnly=true')
  })

  it('ignores broad task invalidation and leaves event debouncing to the shared provider', async () => {
    mockGet.mockResolvedValue({ nodes: [{ id: 'node-1' }], edges: [] })
    const { client } = mount()
    await screen.findByTestId('graph-canvas')
    expect(mockGet).toHaveBeenCalledTimes(1)

    await act(async () => {
      await client.invalidateQueries({ queryKey: ['task'] })
    })
    expect(mockGet).toHaveBeenCalledTimes(1)
  })

  it('switches assessments without showing the previous graph response', async () => {
    mockGet.mockImplementation((path: string) => Promise.resolve(
      path.includes('task-1')
        ? { nodes: [{ id: 'task-one-node' }], edges: [] }
        : { nodes: [{ id: 'task-two-node' }, { id: 'task-two-node-2' }], edges: [] },
    ))
    const view = mount()
    expect((await screen.findByTestId('graph-canvas')).textContent).toContain('1 nodes')

    view.rerender(
      <QueryClientProvider client={view.client}>
        <AssessmentGraphPanel taskId="task-2" taskStatus="running" />
      </QueryClientProvider>,
    )
    expect((await screen.findByTestId('graph-canvas')).textContent).toContain('2 nodes')
    expect(mockGet).toHaveBeenLastCalledWith('/api/tasks/task-2/graph/exploration', expect.anything())
  })
})
