import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { apiGet, apiSend } from '@/api/client'
import { ToastProvider } from '@/components/Toaster'
import { OversightWorkspace } from './OversightWorkspace'
import type {
  OversightAgent,
  OversightConversation,
  OversightMessage,
  OversightMessageSendResponse,
  OversightSnapshot,
} from './types'
import { oversightDraftKey } from './utils'

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return { ...actual, apiGet: vi.fn(), apiSend: vi.fn() }
})

vi.mock('@/components/AssessmentGraphPanel', () => ({
  AssessmentGraphPanel: ({ taskId, taskStatus, readOnly }: { taskId: string; taskStatus?: string; readOnly?: boolean }) => (
    <section aria-label="Attack graph" data-testid="assessment-graph-panel" data-task-status={taskStatus} data-read-only={String(Boolean(readOnly))}>Shared graph for {taskId}</section>
  ),
}))

const mockGet = apiGet as unknown as ReturnType<typeof vi.fn>
const mockSend = apiSend as unknown as ReturnType<typeof vi.fn>
const queryClients: QueryClient[] = []

const coordinator: OversightAgent = {
  role: 'coordinator',
  subject_id: 'coordinator-1',
  display_name: 'Coordinator',
  assigned_objective: 'Coordinate the recorded assessment',
  resolved_model_name: 'model-coordinator',
  runtime: { present: true, state: 'running', source: 'persisted' },
  runtime_state: 'running',
  heartbeat_at: '2026-01-01T00:00:00Z',
  current_state: { status: 'running' },
  blockers: [],
  recent_activity: [{ id: 'activity-0', summary: 'Coordination recorded', kind: 'coordinator_status', timestamp: '2026-01-01T00:00:30Z' }],
  conversation_mode: 'direct',
}

const worker: OversightAgent = {
  role: 'worker',
  subject_id: 'worker/1',
  display_name: 'Worker One',
  assigned_objective: 'Inspect the recorded target',
  resolved_model_name: 'model-worker',
  runtime: { present: true, state: 'running', source: 'persisted' },
  runtime_state: 'running',
  heartbeat_at: '2026-01-01T00:00:00Z',
  current_state: { status: 'running', completed_count: 3 },
  blockers: [{ kind: 'approval', record_id: 'approval-1', summary: 'Approval pending for scanner' }],
  recent_activity: [{
    id: 'activity-1',
    summary: 'Scan recorded',
    kind: 'tool_result',
    timestamp: '2026-01-01T00:01:00Z',
    details: { worker_id: 'worker/1', tool_execution_id: 'execution-1', exit_status: 'completed' },
  }],
  conversation_mode: 'read_only',
}

const reporter: OversightAgent = {
  role: 'reporter',
  subject_id: 'task-1',
  display_name: 'Reporter',
  assigned_objective: 'Draft from verified evidence',
  resolved_model_name: 'model-reporter',
  runtime: { present: false, state: 'not_applicable', source: 'virtual' },
  runtime_state: 'not_applicable',
  heartbeat_at: null,
  current_state: { assessment_status: 'running', virtual: true },
  blockers: [],
  recent_activity: [],
  conversation_mode: 'direct',
}

const participants = [worker, coordinator, reporter]

const snapshot: OversightSnapshot = {
  assessment: { id: 'task-1', name: 'Assessment One', status: 'running', objective: 'Verify the target safely', state_version: 7 },
  agents: participants,
  pending_approvals: [],
  snapshot_at: '2026-01-01T00:02:00Z',
}

function conversationFor(agent: OversightAgent): OversightConversation {
  return {
    id: `conversation-${agent.role}`,
    task_id: 'task-1',
    assessment_id: 'task-1',
    role: agent.role,
    subject_id: agent.subject_id,
    conversation_mode: agent.conversation_mode,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    created: false,
  }
}

let histories: Record<string, OversightMessage[]>
let messageSequence = 0

function resetHistories() {
  histories = Object.fromEntries(participants.map((agent) => [conversationFor(agent).id, []]))
  messageSequence = 0
}

function recordExchange(conversationId: string, content: string, failed = false): OversightMessageSendResponse {
  const participant = participants.find((agent) => conversationFor(agent).id === conversationId)
  if (!participant) throw new Error(`Unknown conversation ${conversationId}`)
  const conversation = conversationFor(participant)
  const createdAt = new Date(Date.UTC(2026, 0, 1, 0, 3, messageSequence)).toISOString()
  const operator: OversightMessage = {
    id: `operator-${++messageSequence}`,
    role: 'user',
    kind: 'operator_message',
    content,
    delivery_status: failed ? 'failed' : 'delivered',
    status_detail: failed ? 'model_unavailable' : null,
    provenance: {},
    record_type: 'historical_record',
    created_at: createdAt,
    updated_at: createdAt,
  }
  const assistant: OversightMessage = {
    id: `assistant-${++messageSequence}`,
    role: 'assistant',
    kind: conversation.conversation_mode === 'direct' ? 'direct_response' : 'generated_status',
    content: failed ? 'Oversight response unavailable.' : 'Fresh grounded answer',
    delivery_status: failed ? 'failed' : 'delivered',
    status_detail: failed ? 'model_unavailable' : null,
    provenance: { snapshot_at: '2026-01-01T00:02:00Z', sources: [{ record_type: 'worker_runtime', record_id: 'runtime-1' }] },
    record_type: 'historical_record',
    created_at: createdAt,
    updated_at: createdAt,
  }
  histories[conversationId] = [...(histories[conversationId] || []), operator, assistant]
  return {
    conversation,
    operator_message: operator,
    assistant_message: assistant,
    messages: [operator, assistant],
    delivery_status: assistant.delivery_status,
    delivery_state: { status: assistant.delivery_status, status_detail: assistant.status_detail },
    error: failed ? { code: 'response_unavailable', message: 'The model did not provide an oversight response.' } : null,
  }
}

function activityItems(search: string) {
  const items = [
    {
      id: 'activity-0', timestamp: '2026-01-01T00:00:30Z', kind: 'coordinator_status', agent_role: 'coordinator', agent_subject_id: 'coordinator-1',
      summary: 'Coordination recorded', details: { status: 'running' }, record_type: 'historical_record',
    },
    {
      id: 'activity-1', timestamp: '2026-01-01T00:01:00Z', kind: 'tool_result', agent_role: 'worker', agent_subject_id: 'worker/1',
      summary: 'Scan recorded',
      details: { worker_id: 'worker/1', status_code: 200, tool_execution_id: 'execution-1', exit_status: 'completed' },
      record_type: 'historical_record',
    },
    {
      id: 'activity-2', timestamp: '2026-01-01T00:02:00Z', kind: 'retest_status', agent_role: 'retester', agent_subject_id: 'retest-1',
      summary: 'Retest recorded', details: { evidence_count: 2, conclusion: 'fixed' }, record_type: 'historical_record',
    },
  ]
  const filtered = search ? items.filter((item) => `${item.summary} ${item.kind}`.toLowerCase().includes(search.toLowerCase())) : items
  return { items: filtered, total: filtered.length }
}

function defaultGet(path: string) {
  if (path === '/api/tasks/task-1/oversight') return Promise.resolve(snapshot)
  if (path === '/api/tool-executions/execution-1') {
    return Promise.resolve({
      id: 'execution-1',
      engagement_id: 'task-1',
      tool_name: 'http_request',
      record_kind: 'execution',
      exit_status: 'completed',
      exit_code: 0,
      timed_out: false,
      duration_ms: 42,
      blocked_by_scope: false,
      args_display: { method: 'GET', url: 'https://example.test/' },
      diagnostics: {},
      output_preview: 'Safe recorded response',
      artifact: null,
      traffic_ids: [],
    })
  }
  if (path.startsWith('/api/tasks/task-1/oversight/activity?')) {
    const search = new URLSearchParams(path.split('?')[1]).get('search') || ''
    return Promise.resolve(activityItems(search))
  }
  if (path.startsWith('/api/tasks/task-1/oversight/conversations?')) {
    const params = new URLSearchParams(path.split('?')[1])
    const agent = participants.find((item) => item.role === params.get('role') && item.subject_id === params.get('subject_id'))
    return agent ? Promise.resolve({ conversation: conversationFor(agent) }) : Promise.reject(new Error('Conversation not found'))
  }
  const match = path.match(/\/oversight\/conversations\/([^/?]+)$/)
  if (match) {
    const id = decodeURIComponent(match[1])
    const agent = participants.find((item) => conversationFor(item).id === id)
    if (!agent) return Promise.reject(new Error(`Unknown conversation ${id}`))
    return Promise.resolve({ conversation: conversationFor(agent), messages: histories[id] || [] })
  }
  return Promise.reject(new Error(`Unexpected GET ${path}`))
}

function defaultSend(method: string, path: string, body?: unknown) {
  if (method === 'POST' && path === '/api/tasks/task-1/oversight/conversations') {
    const participant = body as { role: string; subject_id: string }
    const agent = participants.find((item) => item.role === participant.role && item.subject_id === participant.subject_id)
    if (!agent) return Promise.reject(new Error('Wrong participant'))
    return Promise.resolve(conversationFor(agent))
  }
  const messageMatch = path.match(/\/oversight\/conversations\/([^/]+)\/messages$/)
  if (method === 'POST' && messageMatch) {
    const request = body as { content: string }
    return Promise.resolve(recordExchange(decodeURIComponent(messageMatch[1]), request.content))
  }
  if (method === 'POST' && /^\/api\/tasks\/task-1\/(start|pause|resume|stop|emergency-stop)$/.test(path)) {
    return Promise.resolve({ status: 'accepted' })
  }
  if (method === 'POST' && path === '/api/tasks/task-1/execution/readiness') {
    return Promise.resolve({
      ready: true,
      executor_type: 'task_sandbox',
      task_id: 'task-1',
      image: 'mendicant/sandbox:0.2.0a1',
      resolved_image: 'mendicant/sandbox:0.2.0a1',
      image_digest: `sha256:${'cd'.repeat(32)}`,
      network_mode: 'proxy_only',
      tools: { bash: { ready: true }, http_request: { ready: true } },
      available_tools: ['bash', 'http_request'],
      errors: [],
    })
  }
  return Promise.reject(new Error(`Unexpected ${method} ${path}`))
}

function LocationProbe() {
  const location = useLocation()
  return <><output data-testid="pathname">{location.pathname}</output><output data-testid="search">{location.search}</output></>
}

function mount(initialEntry = '/dashboard?view=operations') {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  queryClients.push(qc)
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <QueryClientProvider client={qc}>
        <ToastProvider>
          <LocationProbe />
          <OversightWorkspace taskId="task-1" />
        </ToastProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  )
}

async function openParticipant(name: string) {
  const trigger = await screen.findByRole('button', { name: `Open conversation with ${name}` })
  fireEvent.click(trigger)
  const conversation = await screen.findByRole('region', { name })
  await waitFor(() => expect(trigger.getAttribute('aria-expanded')).toBe('true'))
  return conversation
}

function openExecutionControls() {
  fireEvent.click(screen.getByText('Execution controls & readiness'))
}

beforeEach(() => {
  localStorage.clear()
  resetHistories()
  mockGet.mockReset()
  mockSend.mockReset()
  mockGet.mockImplementation(defaultGet)
  mockSend.mockImplementation(defaultSend)
})

afterEach(() => {
  cleanup()
  queryClients.splice(0).forEach((client) => client.clear())
  localStorage.clear()
})

describe('OversightWorkspace interactions', () => {
  it('opens the coordinator in a persistent central conversation and starts only through the explicit control', async () => {
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/tasks/task-1/oversight') {
        return Promise.resolve({ ...snapshot, assessment: { ...snapshot.assessment, status: 'draft' } })
      }
      return defaultGet(path)
    })
    mount()

    const start = await screen.findByRole('button', { name: 'Start assessment' })
    const central = await screen.findByRole('region', { name: 'Coordinator' })
    expect(central.getAttribute('data-testid')).toBe('central-conversation')
    expect(screen.queryByRole('dialog', { name: 'Coordinator' })).toBeNull()
    const composer = await within(central).findByLabelText('Message assistant') as HTMLTextAreaElement
    await waitFor(() => expect(composer.disabled).toBe(false))
    expect(composer.closest('footer')).toBe(central.lastElementChild)
    expect(screen.getByRole('region', { name: 'Activity timeline' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Pause assessment' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Stop assessment' })).toBeNull()
    await waitFor(() => expect(mockSend).toHaveBeenCalledWith(
      'POST',
      '/api/tasks/task-1/oversight/conversations',
      { role: 'coordinator', subject_id: 'coordinator-1' },
    ))
    await waitFor(() => expect(mockGet).toHaveBeenCalledWith(
      '/api/tasks/task-1/oversight/conversations/conversation-coordinator',
      expect.anything(),
    ))
    expect(mockSend).not.toHaveBeenCalledWith('POST', '/api/tasks/task-1/start', expect.anything())

    fireEvent.click(start)
    await waitFor(() => expect(mockSend).toHaveBeenCalledWith('POST', '/api/tasks/task-1/start', { expected_state_version: 7 }))
  })

  it('uses the first agent for the initial central conversation when no coordinator is present', async () => {
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/tasks/task-1/oversight') {
        return Promise.resolve({ ...snapshot, agents: [worker, reporter] })
      }
      return defaultGet(path)
    })
    mount()

    expect(await screen.findByRole('region', { name: 'Worker One' })).toBeTruthy()
    expect(await screen.findByLabelText('Ask about recorded status')).toBeTruthy()
    expect(screen.queryByRole('region', { name: 'Reporter' })).toBeNull()
    await waitFor(() => expect(mockSend).toHaveBeenCalledWith(
      'POST',
      '/api/tasks/task-1/oversight/conversations',
      { role: 'worker', subject_id: 'worker/1' },
    ))
    expect(mockSend).not.toHaveBeenCalledWith('POST', '/api/tasks/task-1/start', expect.anything())
  })

  it('checks execution readiness only through the explicit action and shows safe executor details', async () => {
    mount()
    await screen.findByRole('region', { name: 'Coordinator' })
    openExecutionControls()
    const check = await screen.findByRole('button', { name: 'Check execution readiness' })
    expect(mockSend).not.toHaveBeenCalledWith('POST', '/api/tasks/task-1/execution/readiness', {})
    expect(mockGet.mock.calls.some(([path]) => String(path).includes('/execution/readiness'))).toBe(false)
    expect(screen.queryByTestId('execution-readiness-report')).toBeNull()

    fireEvent.click(check)
    const report = await screen.findByTestId('execution-readiness-report')
    expect(mockSend).toHaveBeenCalledWith('POST', '/api/tasks/task-1/execution/readiness', {})
    expect(report.textContent).toContain('Executor: task_sandbox · Task: task-1')
    expect(report.textContent).toContain('mendicant/sandbox:0.2.0a1')
    expect(report.textContent).toContain(`sha256:${'cd'.repeat(32)}`)
    expect(report.textContent).toContain('Network: proxy_only')
    expect(report.textContent).toContain('Available tools: 2 / 2')
  })

  it('switches the central participant without changing pathname or requiring a drawer close', async () => {
    mount()
    await screen.findByRole('region', { name: 'Coordinator' })
    const workerConversation = await openParticipant('Worker One')

    expect(workerConversation.getAttribute('data-testid')).toBe('central-conversation')
    expect(screen.queryByRole('region', { name: 'Coordinator' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Close conversation' })).toBeNull()
    expect(screen.getByTestId('pathname').textContent).toBe('/dashboard')
    const params = new URLSearchParams(screen.getByTestId('search').textContent || '')
    expect(params.get('view')).toBe('operations')
    expect(params.get('agent')).toBe(encodeURIComponent('worker:worker/1'))
    await waitFor(() => expect(mockSend).toHaveBeenCalledWith('POST', '/api/tasks/task-1/oversight/conversations', { role: 'worker', subject_id: 'worker/1' }))
    await waitFor(() => expect(mockGet).toHaveBeenCalledWith('/api/tasks/task-1/oversight/conversations/conversation-worker', expect.anything()))
  })

  it('keeps late history responses isolated during rapid A-B-A participant switching', async () => {
    const deferred = <T,>() => {
      let resolve!: (value: T) => void
      const promise = new Promise<T>((done) => { resolve = done })
      return { promise, resolve }
    }
    const coordinatorLate = deferred<{ conversation: OversightConversation; messages: OversightMessage[] }>()
    const workerLate = deferred<{ conversation: OversightConversation; messages: OversightMessage[] }>()
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/tasks/task-1/oversight/conversations/conversation-coordinator') return coordinatorLate.promise
      if (path === '/api/tasks/task-1/oversight/conversations/conversation-worker') return workerLate.promise
      return defaultGet(path)
    })
    mount()
    await screen.findByRole('region', { name: 'Coordinator' })
    await openParticipant('Worker One')
    await openParticipant('Coordinator')

    const workerMessages = recordExchange('conversation-worker', 'LATE_WORKER_HISTORY_MUST_NOT_RENDER').messages
    await act(async () => {
      workerLate.resolve({ conversation: conversationFor(worker), messages: workerMessages })
    })
    expect(screen.queryByText('LATE_WORKER_HISTORY_MUST_NOT_RENDER')).toBeNull()

    const coordinatorMessages = recordExchange('conversation-coordinator', 'CURRENT_COORDINATOR_HISTORY').messages
    await act(async () => {
      coordinatorLate.resolve({ conversation: conversationFor(coordinator), messages: coordinatorMessages })
    })
    expect(await screen.findByText('CURRENT_COORDINATOR_HISTORY')).toBeTruthy()
    expect(screen.queryByText('LATE_WORKER_HISTORY_MUST_NOT_RENDER')).toBeNull()
  })

  it('shares the graph panel while preserving the activity rail and selected central thread', async () => {
    mount()
    expect(await screen.findByRole('region', { name: 'Coordinator' })).toBeTruthy()
    expect(await screen.findByRole('region', { name: 'Activity timeline' })).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: 'Attack graph' }))
    expect((await screen.findByTestId('assessment-graph-panel')).textContent).toContain('Shared graph for task-1')
    expect(screen.getByTestId('assessment-graph-panel').getAttribute('data-task-status')).toBe('running')
    expect(screen.getByTestId('assessment-graph-panel').getAttribute('data-read-only')).toBe('false')
    expect(screen.queryByTestId('central-conversation')).toBeNull()
    expect(screen.getByRole('region', { name: 'Activity timeline' })).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: 'Return to chat' }))
    expect(await screen.findByRole('region', { name: 'Coordinator' })).toBeTruthy()
    expect(screen.queryByTestId('assessment-graph-panel')).toBeNull()
    expect(screen.getByRole('region', { name: 'Activity timeline' })).toBeTruthy()
  })

  it('passes archived historical state to the shared graph without blocking evidence navigation', async () => {
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/tasks/task-1/oversight') {
        return Promise.resolve({
          ...snapshot,
          assessment: { ...snapshot.assessment, status: 'completed', archived_at: '2026-01-02T00:00:00Z' },
        })
      }
      return defaultGet(path)
    })
    mount()
    fireEvent.click(await screen.findByRole('button', { name: 'Attack graph' }))
    const graph = await screen.findByTestId('assessment-graph-panel')
    expect(graph.getAttribute('data-task-status')).toBe('completed')
    expect(graph.getAttribute('data-read-only')).toBe('true')
    expect(graph.textContent).toContain('Shared graph for task-1')
  })

  it.each([
    { label: 'completed', status: 'completed', archived_at: undefined },
    { label: 'stopped', status: 'stopped', archived_at: undefined },
    { label: 'failed', status: 'failed', archived_at: undefined },
    { label: 'archived status', status: 'archived', archived_at: undefined },
    { label: 'stopping', status: 'stopping', archived_at: undefined },
    { label: 'pausing', status: 'pausing', archived_at: undefined },
    { label: 'archived timestamp', status: 'running', archived_at: '2026-01-02T00:00:00Z' },
  ])('keeps $label oversight readable without lifecycle, approval, or conversation mutations', async ({ status, archived_at }) => {
    histories['conversation-worker'] = [
      {
        id: 'operator-failed', role: 'user', kind: 'operator_message', content: 'Recorded question', delivery_status: 'failed',
        provenance: {}, record_type: 'historical_record', created_at: '2026-01-01T00:00:00Z',
      },
      {
        id: 'assistant-failed', role: 'assistant', kind: 'generated_status', content: 'Recorded historical answer', delivery_status: 'failed',
        provenance: {}, record_type: 'historical_record', created_at: '2026-01-01T00:00:01Z',
      },
    ]
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/tasks/task-1/oversight') {
        return Promise.resolve({
          ...snapshot,
          assessment: { ...snapshot.assessment, status, archived_at },
          pending_approvals: [{ id: 'approval-1', tool_name: 'bash', status: 'pending', task_id: 'task-1' }],
        })
      }
      return defaultGet(path)
    })
    mount()

    expect(await screen.findByText('Historical oversight · read-only')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Check execution readiness' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Emergency stop' })).toBeNull()
    expect(screen.queryByRole('button', { name: /assessment$/ })).toBeNull()
    expect(screen.queryByRole('link', { name: 'Review exact arguments and decide' })).toBeNull()

    await openParticipant('Worker One')
    expect(await screen.findByText('Recorded historical answer')).toBeTruthy()
    expect(screen.getByTestId('conversation-historical-state').textContent).toContain('Send and retry are unavailable')
    expect(screen.queryByRole('button', { name: 'Send message' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Retry failed message' })).toBeNull()
    expect(screen.queryByLabelText('Ask about recorded status')).toBeNull()
    await waitFor(() => expect(mockGet).toHaveBeenCalledWith(
      '/api/tasks/task-1/oversight/conversations?role=worker&subject_id=worker%2F1',
      expect.anything(),
    ))
    expect(mockSend).not.toHaveBeenCalled()
  })

  it('preserves independent server threads and local drafts across coordinator, worker, and reporter switches', async () => {
    const seedHistory = (conversationId: string, content: string, kind: OversightMessage['kind']) => {
      histories[conversationId] = [{
        id: `${conversationId}-history`,
        role: 'assistant',
        kind,
        content,
        delivery_status: 'delivered',
        provenance: {},
        record_type: 'historical_record',
        created_at: '2026-01-01T00:00:00Z',
      }]
    }
    seedHistory('conversation-coordinator', 'Coordinator server history', 'direct_response')
    seedHistory('conversation-worker', 'Worker server history', 'generated_status')
    seedHistory('conversation-reporter', 'Reporter server history', 'direct_response')
    mount()

    expect(await screen.findByText('Coordinator server history')).toBeTruthy()
    const coordinatorInput = await screen.findByLabelText('Message assistant') as HTMLTextAreaElement
    await waitFor(() => expect(coordinatorInput.disabled).toBe(false))
    fireEvent.change(coordinatorInput, { target: { value: 'Coordinator-only draft' } })

    await openParticipant('Worker One')
    expect(await screen.findByText('Worker server history')).toBeTruthy()
    expect(screen.queryByText('Coordinator server history')).toBeNull()
    const workerInput = await screen.findByLabelText('Ask about recorded status') as HTMLTextAreaElement
    await waitFor(() => expect(workerInput.disabled).toBe(false))
    expect(workerInput.value).toBe('')
    fireEvent.change(workerInput, { target: { value: 'Worker-only draft' } })

    await openParticipant('Reporter')
    expect(await screen.findByText('Reporter server history')).toBeTruthy()
    expect(screen.queryByText('Worker server history')).toBeNull()
    const reporterInput = await screen.findByLabelText('Message assistant') as HTMLTextAreaElement
    await waitFor(() => expect(reporterInput.disabled).toBe(false))
    expect(reporterInput.value).toBe('')
    fireEvent.change(reporterInput, { target: { value: 'Reporter-only draft' } })

    await openParticipant('Coordinator')
    expect(await screen.findByText('Coordinator server history')).toBeTruthy()
    expect((await screen.findByLabelText('Message assistant') as HTMLTextAreaElement).value).toBe('Coordinator-only draft')
    await openParticipant('Worker One')
    expect((await screen.findByLabelText('Ask about recorded status') as HTMLTextAreaElement).value).toBe('Worker-only draft')
    await openParticipant('Reporter')
    expect((await screen.findByLabelText('Message assistant') as HTMLTextAreaElement).value).toBe('Reporter-only draft')

    expect(screen.queryByRole('button', { name: 'Close conversation' })).toBeNull()
    expect(localStorage.getItem(oversightDraftKey('task-1', 'coordinator', 'coordinator-1'))).toBe('Coordinator-only draft')
    expect(localStorage.getItem(oversightDraftKey('task-1', 'worker', 'worker/1'))).toBe('Worker-only draft')
    expect(localStorage.getItem(oversightDraftKey('task-1', 'reporter', 'task-1'))).toBe('Reporter-only draft')
    for (const agent of participants) {
      expect(mockSend).toHaveBeenCalledWith('POST', '/api/tasks/task-1/oversight/conversations', { role: agent.role, subject_id: agent.subject_id })
      expect(mockGet).toHaveBeenCalledWith(`/api/tasks/task-1/oversight/conversations/conversation-${agent.role}`, expect.anything())
    }
  })

  it('renders provenance labels and processing, delivered, and failed delivery states', async () => {
    histories['conversation-worker'] = [
      {
        id: 'operator-old', role: 'user', kind: 'operator_message', content: 'What was recorded?', delivery_status: 'delivered',
        provenance: {}, record_type: 'historical_record', created_at: '2026-01-01T00:00:00Z',
      },
      {
        id: 'assistant-old', role: 'assistant', kind: 'generated_status', content: '**Recorded** heartbeat only.', delivery_status: 'delivered',
        provenance: { snapshot_at: '2026-01-01T00:02:00Z', sources: [{ record_type: 'worker_step', record_id: 'step-9', fields: ['summary'] }] },
        record_type: 'historical_record', created_at: '2026-01-01T00:00:01Z',
      },
      {
        id: 'operator-processing', role: 'user', kind: 'operator_message', content: 'Pending request', delivery_status: 'processing',
        provenance: {}, record_type: 'historical_record', created_at: '2026-01-01T00:00:02Z',
      },
      {
        id: 'assistant-failed', role: 'assistant', kind: 'generated_status', content: 'Oversight response unavailable.', delivery_status: 'failed', status_detail: 'model_unavailable',
        provenance: { snapshot_at: '2026-01-01T00:02:00Z', sources: [] }, record_type: 'historical_record', created_at: '2026-01-01T00:00:03Z',
      },
    ]
    mount('/dashboard?agent=worker%3Aworker%252F1&view=operations')

    expect((await screen.findAllByText('Generated status explanation')).length).toBeGreaterThan(0)
    expect(screen.getAllByText('Delivered').length).toBeGreaterThan(0)
    expect(screen.getAllByText('Processing').length).toBeGreaterThan(0)
    expect(screen.getAllByText('Failed').length).toBeGreaterThan(0)
    const provenanceSummary = screen.getByText('Provenance and sources (1)')
    fireEvent.click(provenanceSummary)
    const provenance = provenanceSummary.closest('details') as HTMLElement
    expect(within(provenance).getByText('Grounding snapshot')).toBeTruthy()
    expect(within(provenance).getByText('Source 1')).toBeTruthy()
    expect(within(provenance).getByText('Record type')).toBeTruthy()
    expect(within(provenance).getByText('worker_step')).toBeTruthy()
    expect(within(provenance).getByText('Fields')).toBeTruthy()
    expect(within(provenance).getByText('summary')).toBeTruthy()
  })

  it('stores a sent message, exposes processing, and merges partial results before refetching', async () => {
    let finishSend: ((response: OversightMessageSendResponse) => void) | undefined
    mockSend.mockImplementation((method: string, path: string, body?: unknown) => {
      if (path.endsWith('/messages')) {
        return new Promise((resolve) => { finishSend = resolve })
      }
      return defaultSend(method, path, body)
    })
    mount('/dashboard?agent=worker%3Aworker%252F1')
    const input = await screen.findByLabelText('Ask about recorded status')
    fireEvent.change(input, { target: { value: 'Current blockers?' } })
    await waitFor(() => expect((screen.getByRole('button', { name: 'Send message' }) as HTMLButtonElement).disabled).toBe(false))
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    expect(await screen.findByText(/Processing message and waiting/)).toBeTruthy()
    expect(mockSend).toHaveBeenCalledWith('POST', '/api/tasks/task-1/oversight/conversations/conversation-worker/messages', { content: 'Current blockers?', expected_mode: 'read_only' })
    const response = recordExchange('conversation-worker', 'Current blockers?')
    finishSend?.(response)

    expect(await screen.findByText('Fresh grounded answer')).toBeTruthy()
    expect(screen.getAllByText('Delivered').length).toBeGreaterThan(0)
    await waitFor(() => expect(mockGet.mock.calls.filter(([path]) => String(path).endsWith('/conversations/conversation-worker')).length).toBeGreaterThanOrEqual(2))
    expect(localStorage.getItem(oversightDraftKey('task-1', 'worker', 'worker/1'))).toBeNull()
  })

  it('routes sanitized approval records to the informed workflow without blind approval controls', async () => {
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/tasks/task-1/oversight') {
        return Promise.resolve({
          ...snapshot,
          pending_approvals: [{
            id: 'approval-1', tool_name: 'bash', status: 'pending', category: 'exploit',
            summary_of_risk: 'Approval required for bash. Review exact arguments in Approval records before deciding.',
            task_id: 'task-1', engagement_id: 'task-1',
          }],
        })
      }
      return defaultGet(path)
    })
    mount()
    fireEvent.click(await screen.findByText('Pending approvals'))
    const review = screen.getByRole('link', { name: 'Review exact arguments and decide' })
    expect(review.getAttribute('href')).toBe('/approvals?task_id=task-1&approval=approval-1')
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Confirm exploit approval' })).toBeNull()
    expect(mockSend.mock.calls.some(([, path]) => String(path).includes('/approve'))).toBe(false)
  })

  it('filters the right activity rail between all assessment activity and the selected agent', async () => {
    mount()
    const timeline = await screen.findByRole('region', { name: 'Activity timeline' })
    const scope = screen.getByLabelText('Activity scope') as HTMLSelectElement
    expect(scope.value).toBe('selected')
    expect(await within(timeline).findByText('Coordination recorded')).toBeTruthy()
    expect(within(timeline).queryByText('Scan recorded')).toBeNull()
    expect(within(timeline).queryByText('Retest recorded')).toBeNull()

    fireEvent.change(scope, { target: { value: 'all' } })
    expect(await within(timeline).findByText('Scan recorded')).toBeTruthy()
    expect(within(timeline).getByText('Coordination recorded')).toBeTruthy()
    expect(within(timeline).getByText('Retest recorded')).toBeTruthy()

    fireEvent.change(scope, { target: { value: 'selected' } })
    expect(within(timeline).queryByText('Scan recorded')).toBeNull()
    expect(within(timeline).getByText('Coordination recorded')).toBeTruthy()
    await openParticipant('Worker One')
    expect(scope.value).toBe('selected')
    expect(await within(timeline).findByText('Scan recorded')).toBeTruthy()
    expect(within(timeline).queryByText('Coordination recorded')).toBeNull()
    expect(within(timeline).queryByText('Retest recorded')).toBeNull()
  })

  it('opens the same inline inspector from rail and compact conversation activity without navigation', async () => {
    mount('/dashboard?agent=worker%3Aworker%252F1&view=operations')
    const timeline = await screen.findByRole('region', { name: 'Activity timeline' })
    const originalPathname = screen.getByTestId('pathname').textContent
    const originalSearch = screen.getByTestId('search').textContent
    fireEvent.click(await within(timeline).findByRole('button', { name: 'Inspect activity: Scan recorded' }))

    const railInspector = await screen.findByTestId('activity-inspector')
    expect(screen.getByRole('complementary', { name: 'Activity panel' }).contains(railInspector)).toBe(true)
    expect(screen.getByRole('region', { name: 'Worker One' })).toBeTruthy()
    expect(within(railInspector).getByText('Scan recorded')).toBeTruthy()
    expect(await within(railInspector).findByTestId('activity-execution-detail')).toBeTruthy()
    expect(within(railInspector).getByText('Safe recorded response')).toBeTruthy()
    expect(within(railInspector).getByText(/https:\/\/example\.test\//)).toBeTruthy()
    expect(screen.getByTestId('pathname').textContent).toBe(originalPathname)
    expect(screen.getByTestId('search').textContent).toBe(originalSearch)

    fireEvent.click(within(railInspector).getByRole('button', { name: 'Close inspector' }))
    fireEvent.click(screen.getByRole('button', { name: 'Inspect live activity: Scan recorded' }))
    const compactInspector = await screen.findByTestId('activity-inspector')
    expect(screen.getByRole('complementary', { name: 'Activity panel' }).contains(compactInspector)).toBe(true)
    expect(within(compactInspector).getByText('Scan recorded')).toBeTruthy()
    expect(await within(compactInspector).findByTestId('activity-execution-detail')).toBeTruthy()
    expect(screen.getByTestId('pathname').textContent).toBe(originalPathname)
    expect(screen.getByTestId('search').textContent).toBe(originalSearch)
    expect(mockGet.mock.calls.filter(([path]) => path === '/api/tool-executions/execution-1').length).toBeGreaterThan(0)
  })

  it('collapses, expands, and keyboard-resizes the rail with persisted state', async () => {
    const first = mount()
    await screen.findByRole('region', { name: 'Activity timeline' })
    const resizer = screen.getByRole('separator', { name: 'Resize activity panel' })
    expect(resizer.getAttribute('aria-valuenow')).toBe('360')
    fireEvent.keyDown(resizer, { key: 'ArrowLeft' })
    await waitFor(() => expect(resizer.getAttribute('aria-valuenow')).toBe('376'))
    await waitFor(() => expect(localStorage.getItem('mendicant:live:activity-width')).toBe('376'))

    fireEvent.click(screen.getByRole('button', { name: 'Collapse activity panel' }))
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Activity timeline' })).toBeNull())
    await waitFor(() => expect(localStorage.getItem('mendicant:live:activity-open')).toBe('false'))
    first.unmount()
    mount()
    expect(await screen.findByRole('region', { name: 'Coordinator' })).toBeTruthy()
    expect(screen.queryByRole('region', { name: 'Activity timeline' })).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Expand activity panel' }))
    expect(await screen.findByRole('region', { name: 'Activity timeline' })).toBeTruthy()
    const restoredResizer = screen.getByRole('separator', { name: 'Resize activity panel' })
    expect(restoredResizer.getAttribute('aria-valuenow')).toBe('376')
    await waitFor(() => expect(localStorage.getItem('mendicant:live:activity-open')).toBe('true'))
    fireEvent.keyDown(restoredResizer, { key: 'ArrowRight' })
    await waitFor(() => expect(restoredResizer.getAttribute('aria-valuenow')).toBe('360'))
    await waitFor(() => expect(localStorage.getItem('mendicant:live:activity-width')).toBe('360'))
  })

  it('searches the activity rail and opens safe labeled inspector fields rather than raw JSON', async () => {
    mount()
    const timeline = await screen.findByRole('region', { name: 'Activity timeline' })
    fireEvent.change(screen.getByLabelText('Activity scope'), { target: { value: 'all' } })
    expect(await within(timeline).findByText('Scan recorded')).toBeTruthy()
    fireEvent.change(screen.getByLabelText('Search activity'), { target: { value: 'retest' } })

    await waitFor(() => expect(mockGet.mock.calls.some(([path]) => String(path).includes('/activity?search=retest&limit=200'))).toBe(true))
    expect(await within(timeline).findByText('Retest recorded')).toBeTruthy()
    expect(within(timeline).queryByText('Scan recorded')).toBeNull()
    fireEvent.click(within(timeline).getByRole('button', { name: 'Inspect activity: Retest recorded' }))
    const inspector = await screen.findByTestId('activity-inspector')
    expect(within(inspector).getByText('Evidence count')).toBeTruthy()
    expect(within(inspector).getByText('2')).toBeTruthy()
    expect(within(inspector).getByText('Conclusion')).toBeTruthy()
    expect(within(inspector).queryByText(/\{"evidence_count"/)).toBeNull()
  })

  it('records worker directives with exact incarnation and queued delivery semantics', async () => {
    const directiveWorker: OversightAgent = {
      ...worker,
      conversation_mode: 'directive',
      incarnation_id: 'incarnation-123',
    }
    const directiveConversation: OversightConversation = {
      ...conversationFor(directiveWorker),
      participant_incarnation_id: 'incarnation-123',
    }
    const sentMessages: OversightMessage[] = []
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/tasks/task-1/oversight') {
        return Promise.resolve({ ...snapshot, agents: [directiveWorker, reporter] })
      }
      if (path.endsWith('/oversight/conversations/conversation-worker')) {
        return Promise.resolve({ conversation: directiveConversation, messages: [...sentMessages] })
      }
      return defaultGet(path)
    })
    mockSend.mockImplementation((method: string, path: string, body?: unknown) => {
      if (method === 'POST' && path === '/api/tasks/task-1/oversight/conversations') {
        return Promise.resolve(directiveConversation)
      }
      if (method === 'POST' && path.endsWith('/conversation-worker/messages')) {
        const operator: OversightMessage = {
          id: 1,
          role: 'user',
          kind: 'operator_message',
          content: (body as { content: string }).content,
          delivery_status: 'queued',
          provenance: {},
          created_at: '2026-01-01T00:03:00Z',
        }
        sentMessages.push(operator)
        return Promise.resolve({
          conversation: directiveConversation,
          messages: [operator],
          operator_message: operator,
          assistant_message: null,
          delivery_status: 'queued',
          directive: { id: 'directive-1', state: 'queued', target_incarnation_id: 'incarnation-123' },
        })
      }
      return defaultSend(method, path, body)
    })
    mount()
    await openParticipant('Worker One')
    expect(screen.getAllByText('Worker directive').length).toBeGreaterThan(0)
    expect(screen.getAllByText(/Incarnation incarnation-123/).length).toBeGreaterThan(0)
    const input = await screen.findByLabelText('Message worker')
    fireEvent.change(input, { target: { value: 'Use the saved evidence first' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send directive' }))
    await waitFor(() => {
      const article = screen.getByText('Use the saved evidence first').closest('article')
      expect(article?.textContent).toContain('Queued')
    })
    expect(screen.queryByText('Fresh grounded answer')).toBeNull()
    expect(mockSend).toHaveBeenCalledWith(
      'POST',
      '/api/tasks/task-1/oversight/conversations/conversation-worker/messages',
      { content: 'Use the saved evidence first', expected_mode: 'directive' },
    )
  })

  it('uses refreshed participant routing instead of the cached conversation mode', async () => {
    let refreshedMode: 'read_only' | 'directive' = 'read_only'
    mockGet.mockImplementation((path: string) => {
      if (path.endsWith('/oversight/conversations/conversation-worker')) {
        return Promise.resolve({
          conversation: { ...conversationFor(worker), conversation_mode: refreshedMode },
          messages: [],
        })
      }
      return defaultGet(path)
    })
    mount()

    await openParticipant('Worker One')
    expect(await screen.findByText('Read-only status')).toBeTruthy()

    refreshedMode = 'directive'
    await openParticipant('Reporter')
    await screen.findByRole('region', { name: 'Reporter' })
    await openParticipant('Worker One')
    expect(await screen.findByText('Worker directive')).toBeTruthy()
    expect(await screen.findByLabelText('Message worker')).toBeTruthy()
    expect(screen.queryByLabelText('Ask about recorded status')).toBeNull()
  })

  it('loads older history into chronological order without losing the latest page', async () => {
    const messages: OversightMessage[] = [1, 2, 3, 4].map((id) => ({
      id,
      role: 'user',
      kind: 'operator_message',
      content: `Message ${id}`,
      delivery_status: 'delivered',
      provenance: {},
      created_at: `2026-01-01T00:00:0${id}Z`,
    }))
    mockGet.mockImplementation((path: string) => {
      if (path.includes('/oversight/conversations/conversation-worker?before_id=3&limit=50')) {
        return Promise.resolve({ conversation: conversationFor(worker), messages: messages.slice(0, 2), has_more: false, next_before_id: null })
      }
      if (path.endsWith('/oversight/conversations/conversation-worker')) {
        return Promise.resolve({ conversation: conversationFor(worker), messages: messages.slice(2), has_more: true, next_before_id: 3 })
      }
      return defaultGet(path)
    })
    mount('/dashboard?agent=worker%3Aworker%252F1')
    expect(await screen.findByText('Message 3')).toBeTruthy()
    expect(screen.queryByText('Message 1')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Load older messages' }))
    expect(await screen.findByText('Message 1')).toBeTruthy()
    expect(screen.getByText('Message 4')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Load older messages' })).toBeNull()
    const rendered = screen.getAllByText(/Message [1-4]/).map((element) => element.textContent)
    expect(rendered).toEqual(['Message 1', 'Message 2', 'Message 3', 'Message 4'])
  })

  it('navigates from a recorded activity inspector to the matching central participant', async () => {
    mount()
    const timeline = await screen.findByRole('region', { name: 'Activity timeline' })
    fireEvent.change(screen.getByLabelText('Activity scope'), { target: { value: 'all' } })
    fireEvent.click(await within(timeline).findByRole('button', { name: 'Inspect activity: Scan recorded' }))
    const inspector = await screen.findByTestId('activity-inspector')
    fireEvent.click(within(inspector).getByRole('button', { name: 'Open participant conversation' }))
    expect(await screen.findByRole('region', { name: 'Worker One' })).toBeTruthy()
    expect(screen.queryByTestId('activity-inspector')).toBeNull()
    expect(screen.getByTestId('pathname').textContent).toBe('/dashboard')
  })

  it('requires confirmation before stop and sends the current state version', async () => {
    mount()
    await screen.findByRole('region', { name: 'Coordinator' })
    openExecutionControls()
    const stop = await screen.findByRole('button', { name: 'Stop assessment' })
    fireEvent.click(stop)
    expect(screen.getByRole('dialog', { name: 'Confirm assessment stop' })).toBeTruthy()
    expect(mockSend.mock.calls.some(([, path]) => String(path).endsWith('/stop'))).toBe(false)

    fireEvent.click(screen.getByRole('button', { name: 'Confirm stop' }))
    await waitFor(() => expect(mockSend).toHaveBeenCalledWith('POST', '/api/tasks/task-1/stop', { expected_state_version: 7 }))
  })
})
