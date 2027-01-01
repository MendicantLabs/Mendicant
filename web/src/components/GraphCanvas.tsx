import { useEffect, useId, useMemo, useRef, useState } from 'react'
import { Background, Controls, MiniMap, Position, ReactFlow, type NodeProps } from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { apiGet, apiSend } from '@/api/client'
import type { GraphEdgeData, GraphNodeData } from '@/api/types'
import { filterGraphNodes, layoutDagre, nodeAccentClass } from '@/lib/graph'
import { fmtTime } from '@/lib/format'
import { Button } from '@/components/ui/button'
import { Input, Select } from '@/components/ui/controls'
import { ErrorBanner, JsonBlock, LoadingBlock, StatusPill } from '@/components/ui/common'
import { useToast } from './Toaster'

interface IntentAssetLink {
  id: string
  node_type: string
  value: string
  in_scope?: boolean
  membership_source?: string
}

interface IntentEvidenceLink {
  id: string
  tool_name: string
  source?: string | null
  acquired_at?: string | null
  created_at?: string | null
  sha256?: string | null
  artifact_id?: string | null
  traffic_interaction_id?: number | null
  contains_sensitive?: boolean
  download_url: string
  artifact_download_url?: string | null
}

interface IntentDetail {
  instruction: string
  status: string
  worker_id?: string | null
  attempts?: number
  max_attempts?: number
  correlation_id?: string | null
  error?: string | null
  completed_summary?: string | null
  created_at?: string | null
  started_at?: string | null
  finished_at?: string | null
  assets?: IntentAssetLink[]
  evidence?: IntentEvidenceLink[]
  findings?: { id: string; title: string; status: string; severity?: string; created_at?: string | null }[]
  facts?: { id: string; statement: string; summary?: string | null; provenance: string; created_at?: string | null; retracted_at?: string | null }[]
  steps?: { id: number; kind: string; tool_name?: string | null; summary?: string | null; outcome?: string; artifact_id?: string | null; worker_id?: string | null; created_at?: string | null }[]
  worker?: { worker_id: string; status: string; last_heartbeat_at?: string | null } | null
}

function CustomGraphNode({ data }: NodeProps) {
  const d = (data || {}) as Record<string, unknown>
  const label = String(d.label || '')
  const nodeType = String(d.nodeType || '')
  const status = String(d.status || '')
  return (
    <div className="w-[230px] rounded-md border-2 bg-card p-2 text-card-foreground shadow-sm" data-testid={`graph-node-card-${String(d.id || '')}`}>
      <div className="flex items-center justify-between gap-2 text-[10px] font-semibold uppercase tracking-wide opacity-80">
        <span>{nodeType}</span>
        <span className="font-mono normal-case">{status}</span>
      </div>
      <p className="mt-1 line-clamp-2 break-words text-xs font-medium">{label}</p>
    </div>
  )
}

const nodeTypes = { customNode: CustomGraphNode }
const PRESET_HANDLES = [
  { id: 'target', type: 'target' as const, position: Position.Left, x: 0, y: 36, width: 4, height: 4 },
  { id: 'source', type: 'source' as const, position: Position.Right, x: 226, y: 36, width: 4, height: 4 },
]

function IntentEvidenceDetails({ taskId, intentId }: { taskId: string; intentId: string }) {
  const detailQ = useQuery({
    queryKey: ['assessment-intent', taskId, intentId],
    queryFn: ({ signal }) => apiGet<IntentDetail>(`/api/intents/${encodeURIComponent(intentId)}`, signal),
  })
  const detail = detailQ.data

  if (detailQ.isLoading && !detail) return <LoadingBlock rows={2} />
  if (detailQ.isError && !detail) return <ErrorBanner error={detailQ.error} onRetry={() => void detailQ.refetch()} />
  if (!detail) return null

  const encodedTask = encodeURIComponent(taskId)
  const workerId = detail.worker?.worker_id || detail.worker_id
  return (
    <div className="space-y-3" data-testid="intent-evidence-detail">
      {detailQ.isError ? <ErrorBanner error={detailQ.error} onRetry={() => void detailQ.refetch()} /> : null}
      <div className="space-y-1 text-xs">
        <div className="flex flex-wrap items-center gap-2"><StatusPill status={detail.status} /><span className="text-muted-foreground">Attempts {detail.attempts ?? 0}/{detail.max_attempts ?? 1}</span></div>
        <p className="whitespace-pre-wrap break-words">{detail.instruction}</p>
        <dl className="grid grid-cols-[auto_1fr] gap-x-2 gap-y-1 text-muted-foreground">
          <dt>Created</dt><dd>{fmtTime(detail.created_at)}</dd>
          <dt>Started</dt><dd>{fmtTime(detail.started_at)}</dd>
          <dt>Finished</dt><dd>{fmtTime(detail.finished_at)}</dd>
          {detail.correlation_id ? <><dt>Correlation</dt><dd className="break-all font-mono">{detail.correlation_id}</dd></> : null}
        </dl>
        {detail.error ? <p className="rounded border border-red-600 bg-red-50 p-2 text-red-950 dark:bg-red-950 dark:text-red-50">{detail.error}</p> : null}
        {detail.completed_summary ? <p>{detail.completed_summary}</p> : null}
      </div>

      <div className="flex flex-wrap gap-2 text-xs">
        <Link className="underline" to={`/tasks/${encodedTask}?tab=traces&intent_id=${encodeURIComponent(intentId)}`}>Open assessment traces</Link>
        {workerId ? <Link className="underline" to={`/tasks/${encodedTask}?tab=agents&agent=${encodeURIComponent(`worker:${workerId}`)}`}>Open worker activity</Link> : null}
      </div>

      <section>
        <h4 className="text-xs font-semibold">Linked assets ({detail.assets?.length || 0})</h4>
        {detail.assets?.length ? (
          <ul className="mt-1 space-y-1 text-xs">
            {detail.assets.map((asset) => (
              <li key={asset.id}>
                <Link className="break-words underline" to={`/assets?asset=${encodeURIComponent(asset.id)}`}>{asset.node_type}: {asset.value}</Link>
                <span className="text-muted-foreground"> · {asset.in_scope === false ? 'out of scope' : 'in scope'}</span>
              </li>
            ))}
          </ul>
        ) : <p className="mt-1 text-xs text-muted-foreground">No assessment-linked assets.</p>}
      </section>

      <section>
        <h4 className="text-xs font-semibold">Findings ({detail.findings?.length || 0})</h4>
        {detail.findings?.length ? (
          <ul className="mt-1 space-y-1 text-xs">
            {detail.findings.map((finding) => (
              <li key={finding.id} className="flex flex-wrap items-center gap-2">
                <Link className="break-words underline" to={`/tasks/${encodedTask}?tab=findings&expand=${encodeURIComponent(finding.id)}`}>{finding.title}</Link>
                <StatusPill status={finding.status} />
                {finding.severity ? <span className="text-muted-foreground">{finding.severity}</span> : null}
              </li>
            ))}
          </ul>
        ) : <p className="mt-1 text-xs text-muted-foreground">No findings linked to this intent.</p>}
      </section>

      <section>
        <h4 className="text-xs font-semibold">Evidence ({detail.evidence?.length || 0})</h4>
        {detail.evidence?.length ? (
          <ul className="mt-1 space-y-2 text-xs">
            {detail.evidence.map((evidence) => (
              <li key={evidence.id} className="rounded border border-border p-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <a className="font-medium underline" href={evidence.download_url}>Open {evidence.tool_name} evidence</a>
                  {evidence.contains_sensitive ? <span className="text-amber-700 dark:text-amber-300">Sensitive content</span> : null}
                </div>
                <p className="mt-1 text-muted-foreground">Source {evidence.source || 'not recorded'} · Acquired {fmtTime(evidence.acquired_at || evidence.created_at)}</p>
                <p className="mt-1 break-all font-mono text-[10px]">sha256 {evidence.sha256 || 'not recorded'}</p>
                <div className="mt-1 flex flex-wrap gap-2">
                  {evidence.artifact_download_url ? <a className="underline" href={evidence.artifact_download_url}>Download artifact</a> : null}
                  {evidence.traffic_interaction_id ? <Link className="underline" to={`/traffic?interaction=${evidence.traffic_interaction_id}`}>Open HTTP traffic</Link> : null}
                </div>
              </li>
            ))}
          </ul>
        ) : <p className="mt-1 text-xs text-muted-foreground">No evidence linked to this intent.</p>}
      </section>

      <section>
        <h4 className="text-xs font-semibold">Derived facts ({detail.facts?.length || 0})</h4>
        {detail.facts?.length ? (
          <ul className="mt-1 space-y-2 text-xs">
            {detail.facts.map((fact) => (
              <li key={fact.id} className="rounded border border-border p-2">
                <p className="break-words">{fact.summary || fact.statement}</p>
                <p className="mt-1 text-muted-foreground">{fact.provenance.replaceAll('_', ' ')} · {fmtTime(fact.created_at)}{fact.retracted_at ? ` · Retracted ${fmtTime(fact.retracted_at)}` : ''}</p>
              </li>
            ))}
          </ul>
        ) : <p className="mt-1 text-xs text-muted-foreground">No facts derived from this intent.</p>}
      </section>

      <section>
        <h4 className="text-xs font-semibold">Agent activity ({detail.steps?.length || 0})</h4>
        {detail.steps?.length ? (
          <ol className="mt-1 space-y-2 text-xs">
            {detail.steps.map((step) => (
              <li key={step.id} className="rounded border border-border p-2">
                <div className="flex flex-wrap items-center gap-2"><span className="font-medium">{step.kind}</span>{step.outcome ? <StatusPill status={step.outcome} /> : null}</div>
                <p className="mt-1 break-words">{step.summary || step.tool_name || 'Recorded step'}</p>
                <p className="mt-1 text-muted-foreground">{step.worker_id || 'Unassigned'} · {fmtTime(step.created_at)}</p>
                {step.artifact_id ? <a className="mt-1 inline-block underline" href={`/api/artifacts/${encodeURIComponent(step.artifact_id)}/raw`}>Open step artifact</a> : null}
              </li>
            ))}
          </ol>
        ) : <p className="mt-1 text-xs text-muted-foreground">No worker steps recorded.</p>}
      </section>
    </div>
  )
}

export function GraphCanvas({
  taskId,
  nodes,
  edges,
  truncated = false,
  heightClass = 'h-[480px]',
  readOnly = false,
  allowRequeue = false,
}: {
  taskId?: string
  nodes: GraphNodeData[]
  edges: GraphEdgeData[]
  truncated?: boolean
  heightClass?: string
  readOnly?: boolean
  allowRequeue?: boolean
}) {
  const [search, setSearch] = useState('')
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [lineageId, setLineageId] = useState<string | null>(null)
  const [layoutTick, setLayoutTick] = useState(0)
  const [positions, setPositions] = useState<Record<string, { x: number; y: number }>>({})
  const [maxLongtask, setMaxLongtask] = useState(0)
  const [selectedRelations, setSelectedRelations] = useState<string[]>([])
  const observerRef = useRef<PerformanceObserver | null>(null)
  const searchId = useId()
  const parentJumpId = useId()
  const childJumpId = useId()
  const qc = useQueryClient()
  const { pushToast } = useToast()
  const requeueMut = useMutation({
    mutationFn: (intentId: string) => apiSend('POST', `/api/intents/${encodeURIComponent(intentId)}/requeue-as-new`, {}),
    onSuccess: async (_result, intentId) => {
      pushToast({ title: 'Intent re-queued as new', tone: 'success' })
      if (taskId) {
        await Promise.all([
          qc.invalidateQueries({ queryKey: ['assessment-graph', taskId] }),
          qc.invalidateQueries({ queryKey: ['assessment-intent', taskId, intentId] }),
        ])
      }
    },
    onError: (error) => pushToast({ title: 'Re-queue failed', description: String(error), tone: 'error' }),
  })

  useEffect(() => {
    try {
      const obs = new PerformanceObserver((list) => {
        for (const entry of list.getEntries()) {
          if (entry.duration > 0) setMaxLongtask((prev) => Math.max(prev, Math.round(entry.duration)))
        }
      })
      obs.observe({ entryTypes: ['longtask'] })
      observerRef.current = obs
      return () => obs.disconnect()
    } catch {
      return undefined
    }
  }, [])

  const relations = useMemo(() => Array.from(new Set(edges.map((e) => e.relation))).sort(), [edges])
  const hasFilters = Boolean(search || lineageId || selectedRelations.length)
  const clearFilters = () => {
    setSearch('')
    setLineageId(null)
    setSelectedRelations([])
  }

  const laid = useMemo(() => {
    void layoutTick
    const filtered = filterGraphNodes(nodes, edges, {
      search,
      lineageNodeId: lineageId,
      relations: selectedRelations.length > 0 ? selectedRelations : undefined,
    })
    return layoutDagre(filtered.nodes, filtered.edges, 'LR')
  }, [nodes, edges, search, lineageId, layoutTick, selectedRelations])

  const rfNodes = useMemo(
    () =>
      laid.nodes.map((n) => ({
        id: n.id,
        type: 'customNode',
        position: positions[n.id] || n.position,
        measured: { width: 230, height: 72 },
        handles: PRESET_HANDLES,
        data: {
          label: n.data.label,
          id: n.id,
          nodeType: n.type,
          status: n.data.status || '',
          severity: n.data.data?.severity,
        },
        className: nodeAccentClass(n.type, n.data.data),
      })),
    [laid, positions],
  )

  const selectedNode = nodes.find((n) => n.id === selectedId) || null
  const neighbors = useMemo(() => {
    if (!selectedId) return { parents: [] as string[], children: [] as string[] }
    return {
      parents: edges.filter((e) => e.dst === selectedId).map((e) => e.src),
      children: edges.filter((e) => e.src === selectedId).map((e) => e.dst),
    }
  }, [selectedId, edges])
  const selectedData = selectedNode?.data || {}
  const requeueEligible = selectedNode?.type === 'intent' && ['failed', 'interrupted'].includes(selectedNode.status || '')

  return (
    <div
      className="space-y-2"
      data-testid="graph-canvas-wrap"
      data-node-count={rfNodes.length}
      data-max-longtask-ms={maxLongtask}
    >
      <div className="flex flex-wrap items-end gap-3 rounded-md border border-border bg-card p-3">
        <div className="min-w-48 flex-1 space-y-1">
          <label htmlFor={searchId} className="block text-xs font-medium">Search node by label</label>
          <Input id={searchId} value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search graph nodes" />
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="outline" size="sm" onClick={() => { setPositions({}); setLayoutTick((n) => n + 1) }}>Dagre layered layout</Button>
          {hasFilters ? <Button variant="secondary" size="sm" onClick={clearFilters}>{lineageId && !search && selectedRelations.length === 0 ? 'Clear lineage filter' : 'Clear filters'}</Button> : null}
        </div>
        {relations.length > 0 ? (
          <fieldset className="flex flex-wrap items-center gap-2 text-xs">
            <legend className="sr-only">Relation filters</legend>
            <span className="font-medium">Relations:</span>
            {relations.map((rel) => (
              <label key={rel} className="inline-flex items-center gap-1 rounded border border-border px-2 py-1">
                <input
                  type="checkbox"
                  checked={selectedRelations.length === 0 || selectedRelations.includes(rel)}
                  onChange={(e) => {
                    setSelectedRelations((prev) => {
                      const current = prev.length === 0 ? relations : prev
                      const next = e.target.checked ? Array.from(new Set([...current, rel])) : current.filter((r) => r !== rel)
                      return next.length === relations.length ? [] : next
                    })
                  }}
                />
                {rel}
              </label>
            ))}
          </fieldset>
        ) : null}
      </div>

      {truncated ? (
        <div role="status" data-testid="graph-pagination-banner" className="rounded-md border border-blue-600 bg-blue-50 p-3 text-sm text-blue-950 dark:bg-blue-950 dark:text-blue-50">
          Showing {nodes.length.toLocaleString()} nodes (server page cap 2,000). Search and Focus lineage filter only this loaded page; omitted nodes cannot be retrieved from these controls.
        </div>
      ) : null}

      <div className={`flex flex-col gap-3 md:flex-row ${heightClass}`}>
        <div className="min-h-[320px] flex-1 rounded-md border border-border" data-testid="react-flow-pane">
          {rfNodes.length === 0 ? (
            <div className="flex h-full flex-col items-center justify-center gap-3 p-6 text-center text-sm text-muted-foreground" data-testid={nodes.length === 0 ? 'graph-empty' : 'graph-filtered-empty'}>
              <p>{nodes.length === 0 ? 'No graph evidence recorded yet. Goals, intents, facts, findings, and assets will appear here as they are recorded.' : 'No graph nodes match the current filters.'}</p>
              {nodes.length > 0 && hasFilters ? <Button variant="outline" size="sm" onClick={clearFilters}>Clear filters</Button> : null}
            </div>
          ) : (
            <ReactFlow
              nodes={rfNodes}
              edges={laid.edges}
              nodeTypes={nodeTypes}
              fitView
              minZoom={0.05}
              onlyRenderVisibleElements
              proOptions={{ hideAttribution: true }}
              onNodeClick={(_, node) => setSelectedId(node.id)}
              onNodeDragStop={(_, node) => setPositions((prev) => ({ ...prev, [node.id]: node.position }))}
            >
              <Background />
              <Controls />
              {rfNodes.length <= 500 ? <MiniMap /> : null}
            </ReactFlow>
          )}
        </div>

        {selectedNode ? (
          <aside className="w-full space-y-3 overflow-y-auto rounded-md border border-border bg-card p-4 md:w-96" aria-label="Node inspector">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold">Inspector</h3>
              <Button variant="ghost" size="sm" onClick={() => setSelectedId(null)} aria-label="Close node inspector">Close</Button>
            </div>
            <div>
              <p className="text-xs uppercase text-muted-foreground">{selectedNode.type} · {selectedNode.status || '-'}</p>
              <p className="mt-1 break-words text-sm font-medium">{selectedNode.label}</p>
              {selectedData.created_at ? <p className="mt-1 text-xs text-muted-foreground">Recorded {fmtTime(String(selectedData.created_at))}</p> : null}
            </div>
            <div className="flex flex-wrap gap-2">
              <Button size="sm" variant="secondary" onClick={() => setLineageId(selectedNode.id)}>Focus lineage</Button>
              {requeueEligible && taskId && allowRequeue && !readOnly ? (
                <Button size="sm" variant="outline" disabled={requeueMut.isPending} onClick={() => requeueMut.mutate(selectedNode.id)}>
                  {requeueMut.isPending ? 'Re-queueing…' : 'Re-queue'}
                </Button>
              ) : null}
            </div>
            {requeueEligible && taskId && (!allowRequeue || readOnly) ? (
              <p className="text-xs text-muted-foreground" data-testid="requeue-readonly-note">Re-queue is unavailable in this lifecycle or read-only view. Existing evidence remains readable.</p>
            ) : null}
            {neighbors.parents.length > 0 ? (
              <div className="space-y-1">
                <label htmlFor={parentJumpId} className="text-xs font-medium">Parent nodes ({neighbors.parents.length})</label>
                <Select id={parentJumpId} value="" onChange={(e) => { if (e.target.value) setSelectedId(e.target.value) }}>
                  <option value="">Jump to parent...</option>
                  {neighbors.parents.map((pid) => <option key={pid} value={pid}>{nodes.find((n) => n.id === pid)?.label || pid}</option>)}
                </Select>
              </div>
            ) : null}
            {neighbors.children.length > 0 ? (
              <div className="space-y-1">
                <label htmlFor={childJumpId} className="text-xs font-medium">Child nodes ({neighbors.children.length})</label>
                <Select id={childJumpId} value="" onChange={(e) => { if (e.target.value) setSelectedId(e.target.value) }}>
                  <option value="">Jump to child...</option>
                  {neighbors.children.map((cid) => <option key={cid} value={cid}>{nodes.find((n) => n.id === cid)?.label || cid}</option>)}
                </Select>
              </div>
            ) : null}

            {selectedNode.type === 'fact' ? (
              <dl className="grid grid-cols-[auto_1fr] gap-x-2 gap-y-1 rounded border border-border p-2 text-xs" data-testid="fact-provenance">
                <dt className="font-medium">Provenance</dt><dd>{String(selectedData.provenance || 'not recorded').replaceAll('_', ' ')}</dd>
                <dt className="font-medium">Source intent</dt><dd className="break-all font-mono">{String(selectedData.source_intent_id || 'not recorded')}</dd>
                <dt className="font-medium">Created</dt><dd>{fmtTime(typeof selectedData.created_at === 'string' ? selectedData.created_at : null)}</dd>
                <dt className="font-medium">Updated</dt><dd>{fmtTime(typeof selectedData.updated_at === 'string' ? selectedData.updated_at : null)}</dd>
                {selectedData.retracted_at ? <><dt className="font-medium">Retracted</dt><dd>{fmtTime(String(selectedData.retracted_at))} by {String(selectedData.retracted_by || 'unknown')}</dd></> : null}
              </dl>
            ) : null}
            {selectedNode.type === 'finding' ? (
              <dl className="grid grid-cols-[auto_1fr] gap-x-2 gap-y-1 rounded border border-border p-2 text-xs" data-testid="finding-provenance">
                <dt className="font-medium">Severity</dt><dd>{String(selectedData.severity || 'not recorded')}</dd>
                <dt className="font-medium">Verified</dt><dd>{fmtTime(typeof selectedData.verified_at === 'string' ? selectedData.verified_at : null)}</dd>
                <dt className="font-medium">Retracted</dt><dd>{fmtTime(typeof selectedData.retracted_at === 'string' ? selectedData.retracted_at : null)}</dd>
              </dl>
            ) : null}
            {selectedNode.type === 'intent' && taskId ? <IntentEvidenceDetails taskId={taskId} intentId={selectedNode.id} /> : null}
            <details className="rounded border border-border p-2" data-testid="node-evidence-drawer">
              <summary className="cursor-pointer text-xs font-medium">Raw node diagnostics</summary>
              <div className="mt-2"><JsonBlock value={selectedData} /></div>
            </details>
          </aside>
        ) : null}
      </div>
    </div>
  )
}
