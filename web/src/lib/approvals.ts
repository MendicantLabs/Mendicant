import type { ApprovalItem } from '@/api/types'

export function isLowRiskApproval(a: ApprovalItem): boolean {
  const cat = (a.category || '').toLowerCase()
  const sc = (a.safety_class || '').toLowerCase()
  if (cat === 'exploit' || cat === 'exploitation' || sc === 'high_impact' || sc === 'exploit') return false
  if (a.tool_name.toLowerCase().includes('exploit')) return false
  return true
}

export function approvalCommandPreview(a: ApprovalItem): string {
  const cmd = a.args.command
  if (typeof cmd === 'string' && cmd) return cmd
  if (typeof a.args.url === 'string') return `${String(a.args.method || 'GET').toUpperCase()} ${a.args.url}`
  return JSON.stringify(a.args, null, 2)
}

interface FieldDiff {
  field: string
  before: string
  after: string
}

export function computeArgDiff(original: Record<string, unknown>, edited: Record<string, unknown>): FieldDiff[] {
  const keys = new Set([...Object.keys(original), ...Object.keys(edited)])
  const out: FieldDiff[] = []
  for (const k of Array.from(keys).sort()) {
    const b = JSON.stringify(original[k])
    const a = JSON.stringify(edited[k])
    if (b !== a) out.push({ field: k, before: b ?? 'undefined', after: a ?? 'undefined' })
  }
  return out
}

interface SchemaField {
  name: string
  type: string
  required: boolean
  enumValues?: string[]
  description?: string
}

export function fieldsFromSchema(approval: ApprovalItem): SchemaField[] {
  const schema = approval.metadata?.input_schema as { properties?: Record<string, Record<string, unknown>>; required?: string[] } | undefined
  const props = schema?.properties
  const req = new Set(schema?.required || [])
  if (props && Object.keys(props).length > 0) {
    return Object.entries(props).map(([name, spec]) => ({
      name,
      type: String(spec.type || 'string'),
      required: req.has(name),
      enumValues: Array.isArray(spec.enum) ? spec.enum.map(String) : undefined,
      description: spec.description ? String(spec.description) : undefined,
    }))
  }
  return Object.entries(approval.args || {}).map(([name, value]) => ({
    name,
    type: typeof value === 'number' ? 'number' : typeof value === 'boolean' ? 'boolean' : 'string',
    required: false,
  }))
}
