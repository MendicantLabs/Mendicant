import { cn } from '@/lib/utils'

export function Brand({ name = 'Mendicant', compact = false }: { name?: string; compact?: boolean }) {
  return (
    <div className="flex min-w-0 items-center gap-2.5">
      <svg aria-hidden="true" className="h-[1.35em] w-[1.72em] shrink-0 text-primary" viewBox="0 0 38 30" fill="currentColor">
        <path d="M0 27 10 3h7L7 27zM10.5 27l10-24h7l-10 24zM21 27 31 3h2l5 24h-7.5l-1.8-9.7-4 9.7z" />
      </svg>
      <span className={cn('truncate font-semibold tracking-[-0.045em]', compact && 'sr-only')}>{name}</span>
    </div>
  )
}
