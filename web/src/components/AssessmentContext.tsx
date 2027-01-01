import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from 'react'

export const ASSESSMENT_SELECTION_STORAGE_KEY = 'mendicant_selected_assessment'

type AssessmentSelectionMode = 'all' | 'standalone' | 'assessment'

interface AssessmentContextValue {
  selection: string
  setSelection: (next: string) => void
  mode: AssessmentSelectionMode
  selectedTaskId: string | null
  contextKey: string
}

const AssessmentContext = createContext<AssessmentContextValue | null>(null)

function initialSelection(): string {
  try {
    const saved = localStorage.getItem(ASSESSMENT_SELECTION_STORAGE_KEY)
    if (saved && saved.trim()) return saved
  } catch {
    // Storage unavailable (private mode): fall back to aggregate view.
  }
  return 'all'
}

export function AssessmentProvider({ children }: { children: ReactNode }) {
  const [selection, setSelectionState] = useState<string>(initialSelection)

  useEffect(() => {
    try {
      localStorage.setItem(ASSESSMENT_SELECTION_STORAGE_KEY, selection)
    } catch {
      // Non-fatal: selection still applies for this session.
    }
  }, [selection])

  const value = useMemo<AssessmentContextValue>(() => {
    const mode: AssessmentSelectionMode = selection === 'all' ? 'all' : selection === 'standalone' ? 'standalone' : 'assessment'
    return {
      selection,
      setSelection: (next: string) => setSelectionState(next || 'all'),
      mode,
      selectedTaskId: mode === 'assessment' ? selection : null,
      contextKey: selection,
    }
  }, [selection])

  return <AssessmentContext.Provider value={value}>{children}</AssessmentContext.Provider>
}

export function useAssessment(): AssessmentContextValue {
  const ctx = useContext(AssessmentContext)
  if (!ctx) throw new Error('useAssessment must be used inside AssessmentProvider')
  return ctx
}
