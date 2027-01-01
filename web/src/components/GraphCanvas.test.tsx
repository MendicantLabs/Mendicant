import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { apiGet, apiSend } from '@/api/client'
import type { GraphNodeData } from '@/api/types'
import { GraphCanvas } from './GraphCanvas'

type FlowNode = { id: string; position: { x: number; y: number } }
type FlowProps = {
  nodes: FlowNode[]
  children?: ReactNode
  onNodeClick: (event: null, node: FlowNode) => void
  onNodeDragStop: (event: null, node: FlowNode) => void
}

const flowMock = vi.hoisted(() => ({
  nodes: [] as FlowNode[],
  onNodeDragStop: null as null | FlowProps['onNodeDragStop'],
}))
const toastMock = vi.hoisted(() => vi.fn())

vi.mock('@xyflow/react', () => ({
  Position: { Left: 'left', Right: 'right' },
  ReactFlow: ({ nodes, children, onNodeClick, onNodeDragStop }: FlowProps) => {
    flowMock.nodes = nodes
    flowMock.onNodeDragStop = onNodeDragStop
    return (
      <div data-testid="mock-flow">
        {nodes.map((node) => <button key={node.id} type="button" onClick={() => onNodeClick(null, node)}>{node.id}</button>)}
        {children}
      </div>
    )
  },
  Background: () => null,
  Controls: () => null,
  MiniMap: () => null,
}))

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return { ...actual, apiGet: vi.fn(), apiSend: vi.fn() }
})

vi.mock('./Toaster', () => ({ useToast: () => ({ pushToast: toastMock }) }))

const mockGet = apiGet as unknown as ReturnType<typeof vi.fn>
const mockSend = apiSend as unknown as ReturnType<typeof vi.fn>
const clients: QueryClient[] = []

const intentNode: GraphNodeData = {
  id: 'intent-1',
  type: 'intent',
  label: 'Failed fixture intent',
  status: 'failed',
  data: { instruction: 'Inspect fixture', created_at: '2026-12-30T00:00:00Z' },
}

function mount(nodes: GraphNodeData[] = [intentNode], props: { truncated?: boolean; readOnly?: boolean; allowRequeue?: boolean } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  clients.push(client)
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <GraphCanvas taskId="task-1" nodes={nodes} edges={[]} {...props} />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  mockGet.mockReset()
  mockSend.mockReset()
  toastMock.mockReset()
  flowMock.nodes = []
  flowMock.onNodeDragStop = null
})

afterEach(() => {
  cleanup()
  clients.splice(0).forEach((client) => client.clear())
})

describe('GraphCanvas evidence inspector', () => {
  it('renders authorized intent, evidence, finding, artifact, and activity links in read-only mode', async () => {
    mockGet.mockResolvedValue({
      instruction: 'Inspect authorized fixture',
      status: 'failed',
      worker_id: 'worker-1',
      worker: { worker_id: 'worker-1', status: 'disconnected' },
      attempts: 1,
      max_attempts: 2,
      correlation_id: 'correlation-1',
      created_at: '2026-12-30T00:00:00Z',
      assets: [{ id: 'asset-1', node_type: 'domain', value: 'fixture.test', in_scope: true }],
      findings: [{ id: 'finding-1', title: 'Candidate fixture', status: 'candidate', severity: 'high' }],
      evidence: [{
        id: 'evidence-1', tool_name: 'fixture', source: 'local fixture', sha256: 'abc123',
        download_url: '/api/evidence/evidence-1/raw', artifact_download_url: '/api/artifacts/artifact-1/raw',
        traffic_interaction_id: 42,
      }],
      facts: [{ id: 'fact-1', statement: 'Observed fixture', provenance: 'agent_reported', created_at: '2026-12-30T00:01:00Z' }],
      steps: [{ id: 1, kind: 'tool_call', summary: 'Recorded fixture step', outcome: 'error', artifact_id: 'artifact-1', worker_id: 'worker-1' }],
    })
    mount([intentNode], { readOnly: true, allowRequeue: false })
    fireEvent.click(screen.getByRole('button', { name: 'intent-1' }))

    expect(await screen.findByTestId('intent-evidence-detail')).toBeTruthy()
    expect(screen.getByText('Inspect authorized fixture')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'domain: fixture.test' }).getAttribute('href')).toBe('/assets?asset=asset-1')
    expect(screen.getByRole('link', { name: 'Candidate fixture' }).getAttribute('href')).toBe('/tasks/task-1?tab=findings&expand=finding-1')
    expect(screen.getByRole('link', { name: 'Open fixture evidence' }).getAttribute('href')).toBe('/api/evidence/evidence-1/raw')
    expect(screen.getByRole('link', { name: 'Download artifact' }).getAttribute('href')).toBe('/api/artifacts/artifact-1/raw')
    expect(screen.getByRole('link', { name: 'Open HTTP traffic' }).getAttribute('href')).toBe('/traffic?interaction=42')
    expect(screen.getByRole('link', { name: 'Open worker activity' }).getAttribute('href')).toBe('/tasks/task-1?tab=agents&agent=worker%3Aworker-1')
    expect(screen.getByRole('link', { name: 'Open step artifact' }).getAttribute('href')).toBe('/api/artifacts/artifact-1/raw')
    expect(screen.getByText(/agent reported/)).toBeTruthy()
    expect(screen.getByTestId('requeue-readonly-note')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Re-queue' })).toBeNull()
    expect(mockSend).not.toHaveBeenCalled()
  })

  it('shows fact provenance and timestamps without fetching intent detail', async () => {
    const factNode: GraphNodeData = {
      id: 'fact-1', type: 'fact', label: 'Agent observation', status: 'active',
      data: {
        provenance: 'agent_reported', source_intent_id: 'intent-1',
        created_at: '2026-12-30T00:00:00Z', updated_at: '2026-12-30T00:02:00Z',
      },
    }
    mount([factNode])
    fireEvent.click(screen.getByRole('button', { name: 'fact-1' }))
    expect(await screen.findByTestId('fact-provenance')).toBeTruthy()
    expect(screen.getByText('agent reported')).toBeTruthy()
    expect(screen.getByText('intent-1')).toBeTruthy()
    expect(mockGet).not.toHaveBeenCalled()
  })

  it('supports intent detail retry without replacing the selected node', async () => {
    mockGet
      .mockRejectedValueOnce(new Error('Intent detail unavailable'))
      .mockResolvedValueOnce({ instruction: 'Recovered detail', status: 'failed', assets: [], findings: [], evidence: [], facts: [], steps: [] })
    mount()
    fireEvent.click(screen.getByRole('button', { name: 'intent-1' }))
    expect((await screen.findByRole('alert')).textContent).toContain('Intent detail unavailable')
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByText('Recovered detail')).toBeTruthy()
    expect(screen.getByLabelText('Node inspector')).toBeTruthy()
  })
})

describe('GraphCanvas interactions and states', () => {
  it('makes Re-queue pending-aware and submits only once', async () => {
    let finish: ((value: { id: string }) => void) | null = null
    mockGet.mockResolvedValue({ instruction: 'Failed fixture', status: 'failed', assets: [], findings: [], evidence: [], facts: [], steps: [] })
    mockSend.mockImplementation(() => new Promise((resolve) => { finish = resolve }))
    mount([intentNode], { allowRequeue: true })
    fireEvent.click(screen.getByRole('button', { name: 'intent-1' }))
    const button = await screen.findByRole('button', { name: 'Re-queue' })
    fireEvent.click(button)
    expect((await screen.findByRole('button', { name: 'Re-queueing…' }) as HTMLButtonElement).disabled).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: 'Re-queueing…' }))
    expect(mockSend).toHaveBeenCalledTimes(1)
    expect(mockSend).toHaveBeenCalledWith('POST', '/api/intents/intent-1/requeue-as-new', {})
    await act(async () => { finish?.({ id: 'intent-2' }) })
    await waitFor(() => expect(toastMock).toHaveBeenCalledWith({ title: 'Intent re-queued as new', tone: 'success' }))
  })

  it('distinguishes true empty, filtered empty, and truncated states', async () => {
    const view = mount([], { truncated: true })
    expect(await screen.findByTestId('graph-empty')).toBeTruthy()
    expect(screen.getByTestId('graph-pagination-banner')).toBeTruthy()

    view.rerender(
      <QueryClientProvider client={clients[clients.length - 1]}>
        <MemoryRouter><GraphCanvas taskId="task-1" nodes={[intentNode]} edges={[]} /></MemoryRouter>
      </QueryClientProvider>,
    )
    fireEvent.change(screen.getByLabelText('Search node by label'), { target: { value: 'no matching node' } })
    expect(await screen.findByTestId('graph-filtered-empty')).toBeTruthy()
    fireEvent.click(screen.getAllByRole('button', { name: 'Clear filters' })[0])
    expect(await screen.findByTestId('mock-flow')).toBeTruthy()
  })

  it('preserves dragged positions when graph data refreshes in the same instance', async () => {
    const view = mount()
    await screen.findByTestId('mock-flow')
    act(() => {
      flowMock.onNodeDragStop?.(null, { id: 'intent-1', position: { x: 777, y: 333 } })
    })
    expect(flowMock.nodes[0].position).toEqual({ x: 777, y: 333 })

    view.rerender(
      <QueryClientProvider client={clients[clients.length - 1]}>
        <MemoryRouter><GraphCanvas taskId="task-1" nodes={[{ ...intentNode, label: 'Updated after refresh' }]} edges={[]} /></MemoryRouter>
      </QueryClientProvider>,
    )
    expect(flowMock.nodes[0].position).toEqual({ x: 777, y: 333 })
  })
})
