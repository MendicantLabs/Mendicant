import { humanLabel } from './utils'

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function PrimitiveValue({ value }: { value: unknown }) {
  if (value === null || value === undefined || value === '') {
    return <span className="text-muted-foreground">Not recorded</span>
  }
  if (typeof value === 'boolean') return <>{value ? 'Yes' : 'No'}</>
  if (typeof value === 'string' || typeof value === 'number') {
    return <span className="whitespace-pre-wrap break-words">{String(value)}</span>
  }
  return <span className="whitespace-pre-wrap break-words">{String(value)}</span>
}

export function LabeledFields({ value, level = 0 }: { value: unknown; level?: number }) {
  if (Array.isArray(value)) {
    if (value.length === 0) return <span className="text-xs text-muted-foreground">None recorded</span>
    return (
      <div className="space-y-2">
        {value.map((entry, index) => (
          <div key={index} className={isRecord(entry) || Array.isArray(entry) ? 'border-l border-border pl-3' : ''}>
            {(isRecord(entry) || Array.isArray(entry)) ? (
              <>
                <p className="mb-1 font-mono text-[10px] uppercase tracking-wider text-muted-foreground">Item {index + 1}</p>
                <LabeledFields value={entry} level={level + 1} />
              </>
            ) : <PrimitiveValue value={entry} />}
          </div>
        ))}
      </div>
    )
  }

  if (isRecord(value)) {
    const entries = Object.entries(value).filter(([, entry]) => entry !== undefined)
    if (entries.length === 0) return <span className="text-xs text-muted-foreground">No fields recorded</span>
    return (
      <dl className={level === 0 ? 'grid gap-x-4 gap-y-3 sm:grid-cols-2' : 'space-y-2'}>
        {entries.map(([key, entry]) => (
          <div key={key} className={isRecord(entry) || Array.isArray(entry) ? 'sm:col-span-2' : 'min-w-0'}>
            <dt className="font-mono text-[10px] font-medium uppercase tracking-wider text-muted-foreground">{humanLabel(key)}</dt>
            <dd className="mt-1 text-xs leading-relaxed text-foreground">
              {isRecord(entry) || Array.isArray(entry)
                ? <LabeledFields value={entry} level={level + 1} />
                : <PrimitiveValue value={entry} />}
            </dd>
          </div>
        ))}
      </dl>
    )
  }

  return <PrimitiveValue value={value} />
}
