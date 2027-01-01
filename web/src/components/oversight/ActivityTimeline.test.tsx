import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen } from '@testing-library/react'
import { apiGet } from '@/api/client'
import { ActivityTimeline } from './ActivityTimeline'
import type { OversightAgent } from './types'

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return { ...actual, apiGet: vi.fn() }
})

const mockGet = apiGet as unknown as ReturnType<typeof vi.fn>
const queryClients: QueryClient[] = []
const sourceStatuses = ['success', 'error', 'timeout', 'blocked', 'rejected', 'interrupted'] as const

const agent: OversightAgent = {
  role: 'worker',
  subject_id: 'worker-1',
  display_name: 'Worker One',
  assigned_objective: 'Recorded assignment',
  resolved_model_name: 'model-worker',
  runtime: { present: true, state: 'running', source: 'persisted' },
  runtime_state: 'running',
  heartbeat_at: '2026-01-01T00:00:00Z',
  current_state: {},
  blockers: [],
  recent_activity: [],
  conversation_mode: 'directive',
}

beforeEach(() => {
  mockGet.mockReset()
})

afterEach(() => {
  cleanup()
  queryClients.splice(0).forEach((client) => client.clear())
})

describe('ActivityTimeline retrieval provenance', () => {
  it.each(sourceStatuses)('shows retrieval success separately from source outcome %s', async (sourceStatus) => {
    mockGet.mockResolvedValue({
      items: [{
        id: `retrieval-${sourceStatus}`,
        timestamp: '2026-01-01T00:01:00Z',
        kind: 'tool_result',
        agent_role: 'worker',
        agent_subject_id: 'worker-1',
        summary: `Artifact read with source ${sourceStatus}`,
        details: {
          tool_name: 'read_artifact',
          retrieval_status: 'success',
          exit_status: 'success',
          source_exit_status: sourceStatus,
          source_timed_out: sourceStatus === 'timeout',
          source_blocked_by_scope: sourceStatus === 'blocked',
        },
        record_type: 'historical_record',
      }],
      total: 1,
    })
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    queryClients.push(qc)
    render(
      <QueryClientProvider client={qc}>
        <ActivityTimeline
          taskId="task-1"
          agents={[agent]}
          selectedAgent={agent}
          scope="all"
          onScopeChange={() => {}}
          onInspect={() => {}}
          onCollapse={() => {}}
        />
      </QueryClientProvider>,
    )

    const retrieval = await screen.findByTestId('retrieval-outcome-badge')
    const source = screen.getByTestId('source-outcome-badge')
    expect(retrieval.textContent).toContain('Retrieval')
    expect(retrieval.textContent).toContain('success')
    expect(source.textContent).toContain('Source')
    expect(source.textContent).toContain(sourceStatus)
  })
})
