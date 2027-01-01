import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ApprovalItem } from '@/api/types'
import { ApprovalCard } from './ApprovalCard'

function renderCard(approval: ApprovalItem) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <ApprovalCard approval={approval} />
    </QueryClientProvider>,
  )
}

describe('ApprovalCard keyboard and confirmation contract', () => {
  let fetchMock: ReturnType<typeof vi.fn>

  beforeEach(() => {
    fetchMock = vi.fn(async (url: string | URL | Request) => {
      const body = typeof url === 'string' && url.includes('/approve')
        ? { status: 'approved' }
        : { status: 'rejected' }
      return new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } })
    })
    vi.stubGlobal('fetch', fetchMock)
    document.cookie = 'mendicant_csrf=testcsrf; path=/'
  })

  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
  })

  it('approves a low-risk approval on focused A key without a modal', async () => {
    const a: ApprovalItem = {
      id: 'ap-low-1', tool_name: 'http_request', args: { url: 'http://127.0.0.1/healthz' },
      category: 'active_recon', safety_class: 'active_recon', status: 'pending', summary_of_risk: 'GET health check',
    }
    renderCard(a)
    const card = screen.getByTestId('approval-card-ap-low-1')
    card.focus()
    fireEvent.keyDown(card, { key: 'a' })
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1))
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(url).toBe('/api/approvals/ap-low-1/approve')
    expect(init.method).toBe('POST')
    expect(screen.queryByRole('dialog')).toBeNull()
    await screen.findAllByText('approved')
  })

  it('requires explicit modal confirm with command preview for exploit approvals', async () => {
    const a: ApprovalItem = {
      id: 'ap-exp-1', tool_name: 'bash', args: { command: 'nuclei -u http://127.0.0.1 -id CVE-TEST' },
      category: 'exploit', safety_class: 'high_impact', status: 'pending', summary_of_risk: 'Exploit probe',
    }
    renderCard(a)
    const card = screen.getByTestId('approval-card-ap-exp-1')
    card.focus()
    fireEvent.keyDown(card, { key: 'a' })
    expect(fetchMock).not.toHaveBeenCalled()
    const dlg = await screen.findByRole('dialog')
    expect(dlg.textContent).toContain('nuclei -u http://127.0.0.1 -id CVE-TEST')
    fireEvent.click(screen.getByTestId('confirm-exploit-approve'))
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1))
  })

  it('disables A shortcut while typing inside an input field', async () => {
    const a: ApprovalItem = {
      id: 'ap-inp-1', tool_name: 'http_request', args: { url: 'http://127.0.0.1/' },
      category: 'active_recon', safety_class: 'active_recon', status: 'pending',
    }
    renderCard(a)
    const input = screen.getByLabelText('url') as HTMLInputElement
    input.focus()
    fireEvent.keyDown(input, { key: 'a' })
    expect(fetchMock).not.toHaveBeenCalled()
  })
})
