import dagre from 'dagre'
import type { GraphEdgeData, GraphNodeData } from '@/api/types'

interface LayoutNode {
  id: string
  position: { x: number; y: number }
  data: GraphNodeData & { label: string }
  type: string
}

interface LayoutEdge {
  id: string
  source: string
  target: string
  label: string
}

export function computeLineageIds(nodeId: string | null, edges: { src: string; dst: string }[]): Set<string> {
  const keep = new Set<string>()
  if (!nodeId) return keep
  keep.add(nodeId)
  let frontier = [nodeId]
  // Ancestors (reverse reachability)
  for (let iter = 0; iter < 32 && frontier.length; iter++) {
    const next: string[] = []
    for (const e of edges) {
      if (frontier.includes(e.dst) && !keep.has(e.src)) {
        keep.add(e.src)
        next.push(e.src)
      }
    }
    frontier = next
  }
  // Descendants (forward reachability)
  frontier = [nodeId]
  for (let iter = 0; iter < 32 && frontier.length; iter++) {
    const next: string[] = []
    for (const e of edges) {
      if (frontier.includes(e.src) && !keep.has(e.dst)) {
        keep.add(e.dst)
        next.push(e.dst)
      }
    }
    frontier = next
  }
  return keep
}

export function filterGraphNodes(
  nodes: GraphNodeData[],
  edges: GraphEdgeData[],
  opts: { search?: string; relations?: string[]; lineageNodeId?: string | null; nodeTypes?: string[] },
): { nodes: GraphNodeData[]; edges: GraphEdgeData[] } {
  const idSet = new Set(nodes.map((n) => n.id))
  const lineage = computeLineageIds(opts.lineageNodeId || null, edges)
  const filtered = nodes.filter((n) => {
    if (opts.nodeTypes && opts.nodeTypes.length > 0 && !opts.nodeTypes.includes(n.type)) return false
    if (opts.search && !`${n.label} ${n.id}`.toLowerCase().includes(opts.search.toLowerCase())) return false
    if (opts.lineageNodeId && !lineage.has(n.id)) return false
    return true
  })
  const fIds = new Set(filtered.map((n) => n.id))
  const filteredEdges = edges.filter((e) => {
    if (opts.relations && opts.relations.length > 0 && !opts.relations.includes(e.relation)) return false
    if (!fIds.has(e.src) || !fIds.has(e.dst)) return false
    return idSet.has(e.src) && idSet.has(e.dst)
  })
  return { nodes: filtered, edges: filteredEdges }
}

function layoutLayeredIterative(nodes: GraphNodeData[], edges: GraphEdgeData[], rankdir: 'LR' | 'TB' = 'LR') {
  const w = 230
  const h = 72
  const nodeIds = new Set(nodes.map((n) => n.id))
  const indeg = new Map<string, number>()
  const adj = new Map<string, string[]>()
  for (const n of nodes) { indeg.set(n.id, 0); adj.set(n.id, []) }
  for (const e of edges) {
    if (!nodeIds.has(e.src) || !nodeIds.has(e.dst)) continue
    indeg.set(e.dst, (indeg.get(e.dst) || 0) + 1)
    adj.get(e.src)!.push(e.dst)
  }
  const layer = new Map<string, number>()
  const queue: string[] = []
  for (const [id, d] of indeg.entries()) if (d === 0) { layer.set(id, 0); queue.push(id) }
  let qi = 0
  while (qi < queue.length) {
    const cur = queue[qi++]
    for (const nxt of adj.get(cur) || []) {
      layer.set(nxt, Math.max(layer.get(nxt) ?? 0, (layer.get(cur) ?? 0) + 1))
      const nd = (indeg.get(nxt) || 1) - 1
      indeg.set(nxt, nd)
      if (nd === 0) queue.push(nxt)
    }
  }
  // Any nodes in cycles get placed by count order on layer 0+.
  let fallbackLayer = 0
  for (const n of nodes) {
    if (!layer.has(n.id)) layer.set(n.id, fallbackLayer++)
  }
  const buckets = new Map<number, string[]>()
  for (const n of nodes) {
    const l = layer.get(n.id) || 0
    const arr = buckets.get(l) || []
    arr.push(n.id)
    buckets.set(l, arr)
  }
  const posMap = new Map<string, { x: number; y: number }>()
  for (const [l, ids] of Array.from(buckets.entries()).sort((a, b) => a[0] - b[0])) {
    ids.forEach((id, idx) => {
      const x = rankdir === 'LR' ? l * (w + 70) + 20 : idx * (w + 30) + 20
      const y = rankdir === 'LR' ? idx * (h + 26) + 20 : l * (h + 70) + 20
      posMap.set(id, { x, y })
    })
  }
  const laid: LayoutNode[] = nodes.map((n) => ({
    id: n.id,
    type: n.type || 'default',
    position: posMap.get(n.id) || { x: 0, y: 0 },
    data: { ...n, label: n.label || n.id },
  }))
  const validEdges: GraphEdgeData[] = []
  const outEdges: LayoutEdge[] = []
  for (const e of edges) {
    if (nodeIds.has(e.src) && nodeIds.has(e.dst)) {
      validEdges.push(e)
      outEdges.push({ id: `e-${e.src}-${e.dst}-${outEdges.length}`, source: e.src, target: e.dst, label: e.relation })
    }
  }
  return { nodes: laid, edges: outEdges }
}

export function layoutDagre(nodes: GraphNodeData[], edges: GraphEdgeData[], rankdir: 'LR' | 'TB' = 'LR'): {
  nodes: LayoutNode[]
  edges: LayoutEdge[]
} {
  // dagre rank uses recursive DFS and stack-overflows on long chains (> ~1500 nodes).
  if (nodes.length > 800) return layoutLayeredIterative(nodes, edges, rankdir)
  try {
    const g = new dagre.graphlib.Graph()
    g.setGraph({ rankdir, nodesep: 36, ranksep: 90, marginx: 20, marginy: 20 })
    g.setDefaultEdgeLabel(() => ({}))
    const w = 230
    const h = 72
    for (const n of nodes) g.setNode(n.id, { width: w, height: h })
    const validEdges: GraphEdgeData[] = []
    for (const e of edges) {
      if (g.hasNode(e.src) && g.hasNode(e.dst)) {
        g.setEdge(e.src, e.dst)
        validEdges.push(e)
      }
    }
    dagre.layout(g)
    const laid: LayoutNode[] = nodes.map((n) => {
      const pos = g.node(n.id)
      return {
        id: n.id,
        type: n.type || 'default',
        position: { x: (pos?.x ?? 0) - w / 2, y: (pos?.y ?? 0) - h / 2 },
        data: { ...n, label: n.label || n.id },
      }
    })
    return {
      nodes: laid,
      edges: validEdges.map((e, idx) => ({
        id: `e-${e.src}-${e.dst}-${idx}`,
        source: e.src,
        target: e.dst,
        label: e.relation,
      })),
    }
  } catch {
    return layoutLayeredIterative(nodes, edges, rankdir)
  }
}

export function nodeAccentClass(type: string, data?: Record<string, unknown>): string {
  if (type === 'goal') return '!border-indigo-500 !bg-indigo-50 !text-slate-900 dark:!bg-indigo-950 dark:!text-slate-100'
  if (type === 'intent') return '!border-blue-500 !bg-blue-50 !text-slate-900 dark:!bg-blue-950 dark:!text-slate-100'
  if (type === 'fact') return '!border-teal-500 !bg-teal-50 !text-slate-900 dark:!bg-teal-950 dark:!text-slate-100'
  if (type === 'finding') {
    const sev = String(data?.severity || '').toLowerCase()
    if (sev === 'critical' || sev === 'high') return '!border-red-600 !bg-red-50 !text-slate-900 dark:!bg-red-950 dark:!text-slate-100'
    return '!border-orange-500 !bg-orange-50 !text-slate-900 dark:!bg-orange-950 dark:!text-slate-100'
  }
  return '!border-slate-400 !bg-card !text-card-foreground'
}
