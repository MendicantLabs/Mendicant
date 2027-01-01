import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { act, cleanup, render, screen } from '@testing-library/react'
import { MendicantEventsProvider } from './useMendicantEvents'

type SourceListener = (event: MessageEvent<string>) => void

class MockEventSource {
  static instances: MockEventSource[] = []
  listeners = new Map<string, Set<SourceListener>>()
  onopen: (() => void) | null = null
  onerror: (() => void) | null = null
  close = vi.fn()

  constructor(public url: string) {
    MockEventSource.instances.push(this)
  }

  addEventListener(kind: string, listener: EventListener) {
    const listeners = this.listeners.get(kind) || new Set<SourceListener>()
    listeners.add(listener as SourceListener)
    this.listeners.set(kind, listeners)
  }

  emit(kind: string, payload: Record<string, unknown>) {
    const event = { type: kind, data: JSON.stringify(payload) } as MessageEvent<string>
    this.listeners.get(kind)?.forEach((listener) => listener(event))
  }
}

const clients: QueryClient[] = []

function CachedGraphQueries({ exploration, assets, intent }: { exploration: () => Promise<unknown>; assets: () => Promise<unknown>; intent: () => Promise<unknown> }) {
  const explorationQ = useQuery({ queryKey: ['assessment-graph', 'task-1', 'exploration'], queryFn: exploration, staleTime: 10_000 })
  const assetsQ = useQuery({ queryKey: ['assessment-graph', 'task-1', 'assets'], queryFn: assets, staleTime: 10_000 })
  const intentQ = useQuery({ queryKey: ['assessment-intent', 'task-1', 'intent-1'], queryFn: intent, staleTime: 10_000 })
  return <output data-testid="query-states">{[explorationQ.dataUpdatedAt, assetsQ.dataUpdatedAt, intentQ.dataUpdatedAt].join(',')}</output>
}

function mount(client: QueryClient, children: React.ReactNode) {
  return render(<QueryClientProvider client={client}><MendicantEventsProvider>{children}</MendicantEventsProvider></QueryClientProvider>)
}

beforeEach(() => {
  vi.useFakeTimers()
  MockEventSource.instances = []
  vi.stubGlobal('EventSource', MockEventSource)
})

afterEach(() => {
  cleanup()
  clients.splice(0).forEach((client) => client.clear())
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

describe('MendicantEventsProvider graph invalidation', () => {
  it('debounces exploration, asset, and intent refreshes without a mounted graph panel', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 10_000 } } })
    clients.push(client)
    const exploration = vi.fn().mockResolvedValue({ nodes: [], edges: [] })
    const assets = vi.fn().mockResolvedValue({ nodes: [], edges: [] })
    const intent = vi.fn().mockResolvedValue({ id: 'intent-1' })
    mount(client, <CachedGraphQueries exploration={exploration} assets={assets} intent={intent} />)

    await act(async () => { await vi.runAllTimersAsync() })
    expect(exploration).toHaveBeenCalledTimes(1)
    expect(assets).toHaveBeenCalledTimes(1)
    expect(intent).toHaveBeenCalledTimes(1)
    expect(screen.getByTestId('query-states').textContent).not.toBe('0,0,0')
    const source = MockEventSource.instances[0]

    act(() => {
      source.emit('fact.recorded', { id: 1, kind: 'fact.recorded', engagement_id: 'task-1' })
      source.emit('finding.updated', { id: 2, kind: 'finding.updated', engagement_id: 'task-1' })
      source.emit('intent.requeued_as_new', { id: 3, kind: 'intent.requeued_as_new', engagement_id: 'task-2' })
    })
    await act(async () => { await vi.advanceTimersByTimeAsync(299) })
    expect(exploration).toHaveBeenCalledTimes(1)
    expect(assets).toHaveBeenCalledTimes(1)
    expect(intent).toHaveBeenCalledTimes(1)

    await act(async () => { await vi.advanceTimersByTimeAsync(1) })
    expect(exploration).toHaveBeenCalledTimes(2)
    expect(assets).toHaveBeenCalledTimes(2)
    expect(intent).toHaveBeenCalledTimes(2)
  })

  it('invalidates only matching inactive graph and intent cache entries', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { staleTime: 10_000 } } })
    clients.push(client)
    const taskOneKeys = [
      ['assessment-graph', 'task-1', 'exploration'],
      ['assessment-graph', 'task-1', 'assets'],
      ['assessment-intent', 'task-1', 'intent-1'],
    ] as const
    const taskTwoKey = ['assessment-graph', 'task-2', 'exploration'] as const
    for (const key of [...taskOneKeys, taskTwoKey]) client.setQueryData(key, { cached: true })
    mount(client, <div>No graph panel or query observers</div>)
    const source = MockEventSource.instances[0]

    act(() => {
      source.emit('asset.updated', { id: 5, kind: 'asset.updated', engagement_id: 'task-1' })
    })
    await act(async () => { await vi.advanceTimersByTimeAsync(300) })

    for (const key of taskOneKeys) expect(client.getQueryState(key)?.isInvalidated).toBe(true)
    expect(client.getQueryState(taskTwoKey)?.isInvalidated).toBe(false)
  })

  it('cancels a pending graph refresh on provider cleanup', async () => {
    const client = new QueryClient()
    clients.push(client)
    const invalidate = vi.spyOn(client, 'invalidateQueries')
    const view = mount(client, <div>No graph panel</div>)
    const source = MockEventSource.instances[0]

    act(() => {
      source.emit('goal.created', { id: 4, kind: 'goal.created', payload: { task_id: 'task-1' } })
    })
    view.unmount()
    await act(async () => { await vi.advanceTimersByTimeAsync(1000) })

    expect(source.close).toHaveBeenCalledTimes(1)
    expect(invalidate.mock.calls.filter(([options]) => {
      const key = options?.queryKey as unknown[] | undefined
      return key?.[0] === 'assessment-graph' || key?.[0] === 'assessment-intent'
    })).toHaveLength(0)
  })

  it('subscribes to every emitted oversight directive event', () => {
    const client = new QueryClient()
    clients.push(client)
    mount(client, <div />)
    const listeners = MockEventSource.instances[0].listeners

    for (const kind of [
      'oversight.directive_recorded', 'oversight.directive_consumed', 'oversight.directive_answered',
      'oversight.directive_expired', 'oversight.directive_failed', 'oversight.directives_expired',
    ]) {
      expect(listeners.has(kind), kind).toBe(true)
    }
  })
})
