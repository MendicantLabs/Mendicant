import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { apiGet } from '@/api/client'
import { ActivityInspector } from './ActivityInspector'
import type { OversightActivity, OversightAgent } from './types'

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return { ...actual, apiGet: vi.fn() }
})

const mockGet = apiGet as unknown as ReturnType<typeof vi.fn>
const queryClients: QueryClient[] = []

const worker: OversightAgent = {
  role: 'worker',
  subject_id: 'worker/1',
  display_name: 'Worker One',
  assigned_objective: 'Recorded assignment',
  resolved_model_name: 'model-worker',
  runtime: { present: true, state: 'running', source: 'persisted' },
  runtime_state: 'running',
  heartbeat_at: '2026-01-01T00:00:00Z',
  current_state: {},
  blockers: [],
  recent_activity: [],
  conversation_mode: 'read_only',
}

const activity: OversightActivity = {
  id: 'worker_step:1',
  timestamp: '2026-01-01T00:01:00Z',
  kind: 'tool_result',
  agent_role: 'worker',
  agent_subject_id: 'worker/1',
  summary: 'Recorded tool result step 1 using scanner',
  details: { worker_id: 'worker/1', run_id: 'run-1' },
  record_type: 'historical_record',
}

const executionDetail = {
  id: 'execution-1',
  engagement_id: 'task-1',
  tool_name: 'scanner',
  record_kind: 'retrieval',
  exit_status: 'success',
  retrieval_status: 'success',
  exit_code: 0,
  timed_out: false,
  duration_ms: 42.5,
  blocked_by_scope: false,
  args: { target: 'example.test', token: '[REDACTED]' },
  diagnostics: { error: 'Recorded diagnostic [REDACTED]', retryable: false },
  output_preview: 'Safe output preview',
  artifact: {
    artifact_id: 'artifact-1',
    sha256: 'abc123',
    size_bytes: 128,
    download_url: '/api/artifacts/artifact-1/raw',
  },
  output_download_url: '/api/artifacts/artifact-1/raw',
  traffic_ids: [7, 'traffic/1'],
  source_tool_execution_id: 'source-execution-1',
  source_exit_status: 'timeout',
  source_exit_code: 124,
  source_timed_out: true,
  source_blocked_by_scope: false,
}

function mount(item: OversightActivity = activity, onOpenParticipant = vi.fn(), onClose = vi.fn()) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  queryClients.push(qc)
  render(
    <QueryClientProvider client={qc}>
      <ActivityInspector
        taskId="task-1"
        item={item}
        agents={[worker]}
        onClose={onClose}
        onOpenParticipant={onOpenParticipant}
      />
    </QueryClientProvider>,
  )
  return { onOpenParticipant, onClose }
}

beforeEach(() => {
  mockGet.mockReset()
  mockGet.mockResolvedValue(executionDetail)
})

afterEach(() => {
  cleanup()
  queryClients.splice(0).forEach((client) => client.clear())
})

describe('ActivityInspector', () => {
  it('renders safe labeled activity fields and supports close and participant navigation without fetching without an execution ID', () => {
    const { onOpenParticipant, onClose } = mount()

    const inspector = screen.getByTestId('activity-inspector')
    expect(within(inspector).getByRole('heading', { name: 'Activity inspector' })).toBeTruthy()
    expect(within(inspector).getByText('Run id')).toBeTruthy()
    expect(within(inspector).getByText('run-1')).toBeTruthy()
    expect(mockGet).not.toHaveBeenCalled()

    fireEvent.click(within(inspector).getByRole('button', { name: 'Open participant conversation' }))
    expect(onOpenParticipant).toHaveBeenCalledWith(worker)
    fireEvent.click(within(inspector).getByRole('button', { name: 'Close inspector' }))
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('loads same-assessment execution evidence with redacted arguments, outcomes, output, and evidence links', async () => {
    mount({ ...activity, details: { ...activity.details, tool_execution_id: 'execution-1' } })

    const detail = await screen.findByTestId('activity-execution-detail')
    expect(mockGet).toHaveBeenCalledWith('/api/tool-executions/execution-1', expect.anything())
    expect(within(detail).getByText('scanner')).toBeTruthy()
    expect(detail.textContent).toContain('[REDACTED]')
    expect(detail.textContent).toContain('example.test')
    expect(screen.getByTestId('source-outcome-badge').textContent).toContain('timeout')
    expect(detail.textContent).toContain('Retrieval')
    expect(detail.textContent).toContain('42.5')
    expect(detail.textContent).toContain('Recorded diagnostic [REDACTED]')
    expect(detail.textContent).toContain('Safe output preview')
    expect(detail.textContent).toContain('source-execution-1')
    expect(detail.textContent).toContain('124')
    expect(within(detail).getByText('artifact-1')).toBeTruthy()
    expect(within(detail).queryByRole('link', { name: 'Download artifact' })).toBeNull()
    expect(detail.textContent).toContain('Raw artifact downloads are not exposed in oversight activity.')
    expect(within(detail).getByRole('link', { name: 'Open traffic interaction 7' }).getAttribute('href')).toBe('/tasks/task-1?tab=traffic&interaction=7')
    expect(within(detail).getByRole('link', { name: 'Open traffic interaction traffic/1' }).getAttribute('href')).toBe('/tasks/task-1?tab=traffic&interaction=traffic%2F1')
  })

  it('never renders execution data returned for another assessment', async () => {
    mockGet.mockResolvedValue({
      ...executionDetail,
      engagement_id: 'task-2',
      tool_name: 'cross-assessment-tool',
      args: { command: 'CROSS_ASSESSMENT_ARGS' },
      output_preview: 'CROSS_ASSESSMENT_OUTPUT',
    })
    mount({ ...activity, details: { tool_execution_id: 'execution-1' } })

    expect(await screen.findByText('Execution detail is unavailable for this assessment.')).toBeTruthy()
    expect(screen.queryByTestId('activity-execution-detail')).toBeNull()
    expect(screen.queryByText('cross-assessment-tool')).toBeNull()
    expect(screen.queryByText(/CROSS_ASSESSMENT_ARGS/)).toBeNull()
    expect(screen.queryByText(/CROSS_ASSESSMENT_OUTPUT/)).toBeNull()
    expect(screen.queryByRole('link', { name: 'Download artifact' })).toBeNull()
    expect(screen.queryByRole('link', { name: /Open traffic interaction/ })).toBeNull()
  })

  it('offers retry after a detail failure and gives an honest empty-output state', async () => {
    mockGet.mockRejectedValueOnce(new Error('Detail request failed'))
    mockGet.mockResolvedValueOnce({
      ...executionDetail,
      record_kind: 'execution',
      retrieval_status: null,
      output_preview: null,
      artifact: null,
      output_download_url: null,
      artifact_id: null,
      traffic_ids: [],
    })
    mount({ ...activity, details: { tool_execution_id: 'execution-1' } })

    expect(await screen.findByText('Detail request failed')).toBeTruthy()
    expect(screen.queryByTestId('activity-execution-detail')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Retry execution detail' }))

    const detail = await screen.findByTestId('activity-execution-detail')
    expect(detail.textContent).toContain('No output preview is available for this execution.')
    expect(detail.textContent).toContain('No artifact metadata recorded.')
    expect(detail.textContent).toContain('No traffic interactions recorded.')
    await waitFor(() => expect(mockGet).toHaveBeenCalledTimes(2))
  })
})


describe('ActivityInspector retrieval outcome labels', () => {
  it.each(['success', 'error', 'timeout', 'blocked', 'rejected', 'interrupted'])(
    'keeps retrieval and source %s outcomes distinct',
    async (sourceStatus) => {
      mockGet.mockResolvedValue({
        ...executionDetail,
        source_exit_status: sourceStatus,
        source_timed_out: sourceStatus === 'timeout',
        source_blocked_by_scope: sourceStatus === 'blocked',
      })
      mount({ ...activity, details: { ...activity.details, tool_execution_id: 'execution-1' } })

      await screen.findByTestId('activity-execution-detail')
      expect(screen.getByTestId('retrieval-outcome-badge').textContent).toContain('Retrieval')
      expect(screen.getByTestId('retrieval-outcome-badge').textContent).toContain('success')
      expect(screen.getByTestId('source-outcome-badge').textContent).toContain('Source')
      expect(screen.getByTestId('source-outcome-badge').textContent).toContain(sourceStatus)
      expect(screen.queryByTestId('execution-outcome-badge')).toBeNull()
    },
  )
})
