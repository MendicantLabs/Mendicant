import { describe, expect, it } from 'vitest'

import { assessmentChatPath, cn } from './utils'

describe('cn', () => {
  it('merges conflicting Tailwind classes with the last value winning', () => {
    expect(cn('px-2 py-1', 'px-4')).toBe('py-1 px-4')
    expect(cn('bg-card text-card-foreground', 'bg-primary text-primary-foreground')).toBe(
      'bg-primary text-primary-foreground',
    )
  })

  it('handles conditional, falsy, and array class inputs', () => {
    const isActive = true
    const isHidden = false
    expect(cn('rounded-md', isActive && 'ring-2', isHidden && 'hidden', undefined, null, [
      'font-medium',
    ])).toBe('rounded-md ring-2 font-medium')
  })
})

describe('assessmentChatPath', () => {
  it('keeps assessment and standalone session IDs in their workspace links', () => {
    expect(assessmentChatPath('task-1', 'session-a')).toBe('/tasks/task-1?chat=open&session=session-a')
    expect(assessmentChatPath(null, 'standalone session')).toBe('/tasks?session=standalone%20session')
  })
})
