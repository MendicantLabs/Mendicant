import { useMemo, useState } from 'react'
import { Network, Table2, Upload } from 'lucide-react'
import { useAssessment } from '@/components/AssessmentContext'
import { useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { apiGet, apiSend, type Page } from '@/api/client'
import type { AssetItem, FindingItem } from '@/api/types'
import { useToast } from '@/components/Toaster'
import { GraphCanvas } from '@/components/GraphCanvas'
import { ImportAssetsModal } from '@/components/ImportAssetsModal'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input, Select } from '@/components/ui/controls'
import { EmptyState, ErrorBanner, JsonBlock, LoadingBlock, PageHeader } from '@/components/ui/common'

function AssetsPageInner() {
  const [searchParams, setSearchParams] = useSearchParams()
  const qc = useQueryClient()
  const { pushToast } = useToast()
  const [view, setView] = useState<'table' | 'graph'>('table')
  const [company, setCompany] = useState('')
  const [nodeType, setNodeType] = useState('')
  const [inScope, setInScope] = useState('')
  const [q, setQ] = useState('')
  const [importOpen, setImportOpen] = useState(false)
  const [coverageTaskId, setCoverageTaskId] = useState('')
  const [selectedAssetId, setSelectedAssetId] = useState<string | null>(searchParams.get('asset'))
  const { selection, mode } = useAssessment()
  const taskParam = mode === 'all' ? '' : selection

  const qs = new URLSearchParams({ limit: '200' })
  if (company) qs.set('company', company)
  if (nodeType) qs.set('node_type', nodeType)
  if (q) qs.set('q', q)
  if (inScope === 'true') qs.set('in_scope', 'true')
  if (inScope === 'false') qs.set('in_scope', 'false')
  if (taskParam) qs.set('task_id', taskParam)

  const assetsQ = useQuery({
    queryKey: ['assets', taskParam || 'all', company, nodeType, q, inScope],
    queryFn: () => apiGet<Page<AssetItem>>(`/api/assets?${qs.toString()}`),
  })
  const allAssetsQ = useQuery({ queryKey: ['assets', 'all-meta'], queryFn: () => apiGet<Page<AssetItem>>('/api/assets?limit=200') })

  const companies = useMemo(() => Array.from(new Set((allAssetsQ.data?.items || []).map((a) => a.company).filter((c): c is string => Boolean(c)))), [allAssetsQ.data])
  const nodeTypes = useMemo(() => Array.from(new Set((allAssetsQ.data?.items || []).map((a) => a.node_type))).sort(), [allAssetsQ.data])
  const selectedAsset = (allAssetsQ.data?.items || assetsQ.data?.items || []).find((a) => a.id === selectedAssetId) || null

  const scopeAssets = (assetsQ.data?.items || []).filter((a) => !inScope || (inScope === 'true' ? a.in_scope !== false : a.in_scope === false))

  const graphData = useMemo(() => {
    const list = scopeAssets
    const valueToId = new Map(list.map((a) => [a.value, a.id]))
    const edges: { src: string; dst: string; relation: string }[] = []
    for (const a of list) {
      const clean = a.value.replace(/^https?:\/\//, '').split('/')[0]
      const parts = clean.split('.')
      if (parts.length > 2) {
        const parentDomain = parts.slice(-2).join('.')
        const pid = valueToId.get(parentDomain)
        if (pid && pid !== a.id) edges.push({ src: pid, dst: a.id, relation: 'has_subdomain' })
      } else if (clean.includes(':')) {
        const host = clean.split(':')[0]
        const pid = valueToId.get(host)
        if (pid && pid !== a.id) edges.push({ src: pid, dst: a.id, relation: 'exposes_service' })
      }
    }
    const nodes = list.map((a) => ({
      id: a.id,
      type: a.node_type || 'asset',
      label: a.value,
      status: a.in_scope === false ? 'out_of_scope' : 'in_scope',
      data: { value: a.value, state: a.in_scope === false ? 'out_of_scope' : 'untested' },
    }))
    return { nodes, edges }
  }, [scopeAssets])

  const toggleScopeMut = useMutation({
    mutationFn: (a: AssetItem) => {
      const next = !(a.in_scope !== false)
      if (taskParam && taskParam !== 'standalone') {
        return apiSend('PATCH', `/api/tasks/${encodeURIComponent(taskParam)}/assets/${encodeURIComponent(a.id)}`, { in_scope: next })
      }
      return apiSend('PATCH', `/api/assets/${encodeURIComponent(a.id)}`, { in_scope: next })
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['assets'] })
      pushToast({ title: taskParam && taskParam !== 'standalone' ? 'Assessment scope flag updated (audited, per-assessment only)' : 'Asset scope flag updated (audited)', tone: 'success' })
    },
    onError: (err) => pushToast({ title: 'Scope update failed', description: err instanceof Error ? err.message : String(err), tone: 'error' }),
  })

  const assetFindingsQ = useQuery({
    queryKey: ['findings', 'for-asset', selectedAsset?.id],
    queryFn: () => apiGet<Page<FindingItem>>(`/api/findings?asset_id=${encodeURIComponent(selectedAsset!.id)}&limit=50`),
    enabled: Boolean(selectedAsset),
  })

  const openAsset = (id: string) => {
    setSelectedAssetId(id)
    const next = new URLSearchParams(searchParams)
    next.set('asset', id)
    setSearchParams(next, { replace: true })
  }

  return (
    <div className="space-y-4" data-testid="assets-page">
      <PageHeader
        title="Assets"
        subtitle={taskParam ? (taskParam === 'standalone' ? 'Unassigned assets with no assessment membership' : 'Assets and scope for this assessment.') : 'Review assets and scope across assessments.'}
        actions={<Button onClick={() => setImportOpen(true)} data-testid="import-assets-button" className="gap-2"><Upload size={16} />Import assets</Button>}
      />

      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex gap-1 rounded-lg border bg-card p-1" role="group" aria-label="Asset view switcher">
          <Button size="sm" variant="ghost" className={view === 'table' ? 'h-8 gap-2 bg-accent' : 'h-8 gap-2 text-muted-foreground'} aria-pressed={view === 'table'} onClick={() => setView('table')}><Table2 size={15} />Table</Button>
          <Button size="sm" variant="ghost" className={view === 'graph' ? 'h-8 gap-2 bg-accent' : 'h-8 gap-2 text-muted-foreground'} aria-pressed={view === 'graph'} onClick={() => setView('graph')}><Network size={15} />Asset graph</Button>
        </div>
        <label className="flex items-center gap-2 text-xs">
          <span className="text-muted-foreground">Highlight coverage</span>
          <Input aria-label="Coverage highlight task ID" className="h-8 w-52 text-xs" placeholder="Task ID (optional)" value={coverageTaskId} onChange={(e) => setCoverageTaskId(e.target.value)} />
        </label>
      </div>

      <div className="grid grid-cols-2 gap-3 rounded-lg border bg-card p-4 lg:grid-cols-4 [&>label]:min-w-0 [&>label]:text-muted-foreground">
        <label className="text-xs">Company
          <Select aria-label="Company filter" className="mt-1.5 h-9 text-[13px]" value={company} onChange={(e) => setCompany(e.target.value)}>
            <option value="">All companies</option>
            {companies.map((c) => <option key={c} value={c}>{c}</option>)}
          </Select>
        </label>
        <label className="text-xs">Node type
          <Select aria-label="Node type filter" className="mt-1.5 h-9 text-[13px]" value={nodeType} onChange={(e) => setNodeType(e.target.value)}>
            <option value="">All node types</option>
            {nodeTypes.map((t) => <option key={t} value={t}>{t}</option>)}
          </Select>
        </label>
        <label className="text-xs">Scope
          <Select aria-label="Scope filter" className="mt-1.5 h-9 text-[13px]" value={inScope} onChange={(e) => setInScope(e.target.value)}>
            <option value="">All</option>
            <option value="true">In scope</option>
            <option value="false">Out of scope</option>
          </Select>
        </label>
        <label className="text-xs">Search value
          <Input aria-label="Search asset value" className="mt-1.5 h-9 text-[13px]" value={q} onChange={(e) => setQ(e.target.value)} placeholder="Filter value..." />
        </label>
      </div>

      {assetsQ.isLoading ? <LoadingBlock /> : null}
      {assetsQ.error ? <ErrorBanner error={assetsQ.error} onRetry={() => void assetsQ.refetch()} /> : null}
      {assetsQ.data && scopeAssets.length === 0 ? <EmptyState title="No assets match filters" description="Import nmap XML to populate assets or widen the filters." actionLabel="Import assets" onAction={() => setImportOpen(true)} /> : null}

      {view === 'table' && scopeAssets.length > 0 ? (
        <div className="max-h-[65dvh] overflow-auto rounded-lg border bg-card">
          <table className="record-table">
            <thead><tr><th>Type</th><th>Value</th><th>Company</th><th>In scope</th></tr></thead>
            <tbody>
              {scopeAssets.map((a) => (
                <tr key={a.id} onClick={() => openAsset(a.id)} className="cursor-pointer border-b border-border last:border-0 hover:bg-accent/40" data-testid={`asset-row-${a.id}`}>
                  <td data-label="Type"><Badge variant="outline">{a.node_type}</Badge></td>
                  <td data-label="Value" data-wide className="order-[-2] font-mono text-xs"><button type="button" onClick={(e) => { e.stopPropagation(); openAsset(a.id) }}>{a.value}</button></td>
                  <td data-label="Company" data-wide className="text-xs">{a.company || '-'}</td>
                  <td data-label="Scope" className="order-[-1] text-xs" onClick={(e) => e.stopPropagation()}>
                    <label className="inline-flex items-center gap-2 whitespace-nowrap">
                      <input type="checkbox" checked={a.in_scope !== false} onChange={() => toggleScopeMut.mutate(a)} className="h-4 w-4" />
                      <span>{a.in_scope !== false ? 'In scope' : 'Out of scope'}</span>
                    </label>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}

      {view === 'graph' && graphData.nodes.length > 0 ? (
        <GraphCanvas nodes={graphData.nodes} edges={graphData.edges} />
      ) : null}

      {selectedAsset ? (
        <div className="space-y-3 rounded-lg border bg-card p-5 [overflow-wrap:anywhere]" data-testid="asset-drawer">
          <div className="flex items-center justify-between">
            <h2 className="text-base font-semibold">{selectedAsset.value}</h2>
            <Button size="sm" variant="ghost" onClick={() => { setSelectedAssetId(null); const n = new URLSearchParams(searchParams); n.delete('asset'); setSearchParams(n, { replace: true }) }}>Close</Button>
          </div>
          <p className="text-xs text-muted-foreground">Canonical value: {selectedAsset.value} · node_type: {selectedAsset.node_type} · company: {selectedAsset.company || '-'}</p>
          <label className="inline-flex items-center gap-2 text-xs">
            <input type="checkbox" checked={selectedAsset.in_scope !== false} onChange={() => toggleScopeMut.mutate(selectedAsset)} className="h-4 w-4" />
            In scope (audited toggle)
          </label>
          <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4 text-xs">
            <div className="rounded border border-border p-2"><p className="font-semibold">Tested by (intents)</p><p className="text-muted-foreground">Source intent: {String((selectedAsset.metadata || {}).source_intent_id || 'see task intents')}</p></div>
            <div className="rounded border border-border p-2"><p className="font-semibold">Facts</p><p className="text-muted-foreground">Open task facts from asset graph links</p></div>
            <div className="rounded border border-border p-2"><p className="font-semibold">Findings</p><p>{(assetFindingsQ.data?.items || []).length} linked findings</p></div>
            <div className="rounded border border-border p-2"><p className="font-semibold">Traffic</p><p className="text-muted-foreground">Filter Traffic by host {selectedAsset.value.slice(0, 24)}</p></div>
          </div>
          <JsonBlock value={selectedAsset.metadata || {}} />
        </div>
      ) : null}

      {coverageTaskId ? <p className="sr-only">Highlight coverage task {coverageTaskId}</p> : null}
      <ImportAssetsModal open={importOpen} onClose={() => setImportOpen(false)} defaultTaskId={taskParam && taskParam !== 'standalone' ? taskParam : undefined} />
    </div>
  )
}

export function AssetsPage() {
  const { contextKey } = useAssessment()
  return <AssetsPageInner key={contextKey} />
}
