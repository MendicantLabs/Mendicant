import { render, screen, fireEvent, cleanup } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { AssessmentProvider, ASSESSMENT_SELECTION_STORAGE_KEY, useAssessment } from './AssessmentContext'

function Probe() {
  const { selection, setSelection, mode, selectedTaskId, contextKey } = useAssessment()
  return (
    <div>
      <output data-testid="sel">{selection}</output>
      <output data-testid="mode">{mode}</output>
      <output data-testid="tid">{selectedTaskId || 'none'}</output>
      <output data-testid="key">{contextKey}</output>
      <button type="button" onClick={() => setSelection('11111111-2222-3333-4444-555555555555')}>Pick A</button>
      <button type="button" onClick={() => setSelection('standalone')}>Pick Standalone</button>
      <button type="button" onClick={() => setSelection('all')}>Pick All</button>
    </div>
  )
}

describe('AssessmentProvider selection context', () => {
  beforeEach(() => localStorage.clear())
  afterEach(() => cleanup())

  it('defaults to All assessments aggregate mode without auto execution state', () => {
    render(<AssessmentProvider><Probe /></AssessmentProvider>)
    expect(screen.getByTestId('sel').textContent).toBe('all')
    expect(screen.getByTestId('mode').textContent).toBe('all')
    expect(screen.getByTestId('tid').textContent).toBe('none')
  })

  it('persists selected assessment and standalone context across simulated refresh', () => {
    const first = render(<AssessmentProvider><Probe /></AssessmentProvider>)
    fireEvent.click(screen.getByText('Pick A'))
    expect(screen.getByTestId('mode').textContent).toBe('assessment')
    expect(screen.getByTestId('tid').textContent).toBe('11111111-2222-3333-4444-555555555555')
    expect(localStorage.getItem(ASSESSMENT_SELECTION_STORAGE_KEY)).toBe('11111111-2222-3333-4444-555555555555')
    first.unmount()

    // Simulated refresh: fresh provider reads persisted selection on initial render.
    render(<AssessmentProvider><Probe /></AssessmentProvider>)
    expect(screen.getByTestId('sel').textContent).toBe('11111111-2222-3333-4444-555555555555')
    expect(screen.getByTestId('key').textContent).toBe('11111111-2222-3333-4444-555555555555')
    fireEvent.click(screen.getByText('Pick Standalone'))
    expect(screen.getByTestId('mode').textContent).toBe('standalone')
  })
})
