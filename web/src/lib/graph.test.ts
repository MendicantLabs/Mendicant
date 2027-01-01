import { describe, expect, it } from 'vitest'
import { isValidCidrOrIp } from '@/components/TaskWizard'
import { buildCurlCommand } from './format'
import { computeLineageIds, filterGraphNodes, layoutDagre } from './graph'
import type { GraphEdgeData, GraphNodeData } from '@/api/types'

describe('graph lineage, layout and scope helpers', () => {
  it('validates IPv4/IPv6 CIDRs and rejects invalid prefixes', () => {
    expect(isValidCidrOrIp('10.0.0.0/24')).toBe(true)
    expect(isValidCidrOrIp('192.168.1.5')).toBe(true)
    expect(isValidCidrOrIp('10.0.0.0/33')).toBe(false)
    expect(isValidCidrOrIp('10.0.0.0/0')).toBe(true)
    expect(isValidCidrOrIp('300.1.1.1/24')).toBe(false)
  })

  it('computes ancestors and descendants only for lineage filter', () => {
    const edges = [
      { src: 'root', dst: 'mid' },
      { src: 'mid', dst: 'target' },
      { src: 'target', dst: 'leaf' },
      { src: 'unrelated', dst: 'other' },
    ]
    const ids = computeLineageIds('target', edges)
    expect(Array.from(ids).sort()).toEqual(['leaf', 'mid', 'root', 'target'])

    const nodes: GraphNodeData[] = ['root', 'mid', 'target', 'leaf', 'unrelated'].map((id) => ({
      id, type: 'intent', label: id,
    }))
    const filtered = filterGraphNodes(nodes, edges as GraphEdgeData[], { lineageNodeId: 'target' })
    expect(filtered.nodes.length).toBe(4)
    expect(filtered.nodes.some((n) => n.id === 'unrelated')).toBe(false)
  })

  it('lays out 2000 nodes with dagre under 200ms main-thread budget', () => {
    const nodes: GraphNodeData[] = Array.from({ length: 2000 }, (_, i) => ({
      id: `n-${i}`, type: 'intent', label: `Node ${i}`, status: 'queued',
    }))
    const edges: GraphEdgeData[] = Array.from({ length: 1999 }, (_, i) => ({
      src: `n-${i}`, dst: `n-${i + 1}`, relation: 'spawns',
    }))
    const t0 = performance.now()
    const out = layoutDagre(nodes, edges)
    const elapsed = performance.now() - t0
    expect(out.nodes.length).toBe(2000)
    expect(elapsed).toBeLessThan(200)
    console.log(`dagre 2000-node layout observed: ${elapsed.toFixed(1)} ms`)
  })

  it('builds cURL command with sanitized headers and explicit non-default port', () => {
    const cmd = buildCurlCommand({ method: 'POST', scheme: 'http', host: '127.0.0.1', port: 8080, path: '/x', req_headers: { 'X-Test': 'a\r\nb' }, body: 'k=v' })
    expect(cmd).toContain('curl -i -X POST "http://127.0.0.1:8080/x"')
    expect(cmd).not.toContain('\r')
    expect(cmd).toContain('"X-Test: a  b"')
  })
})
