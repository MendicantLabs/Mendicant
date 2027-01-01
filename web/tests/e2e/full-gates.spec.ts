import { expect, test } from '@playwright/test'
import { loginViaUi, readState, readWorkJson, seed, writeWorkJson } from './helpers'

test.describe.configure({ mode: 'serial' })

test.beforeEach(async ({ page }) => {
  await loginViaUi(page)
})

test('4-step create wizard with CIDR validation, schedule, mode cards and network badges -> Task detail', async ({ page }) => {
  await page.goto('/tasks/new')
  await expect(page.getByTestId('task-wizard')).toBeVisible()

  await page.getByLabel('Name').fill('L6 Wizard Assessment')
  await page.getByLabel('Objective').fill('Authorized local perimeter test from L6 wizard')
  await page.getByRole('button', { name: 'Next' }).click()

  await page.getByLabel('Allowed networks').fill('10.0.0.0/33')
  await page.getByRole('button', { name: 'Add', exact: true }).first().click()
  await expect(page.getByRole('alert')).toContainText('Invalid CIDR')

  await page.getByLabel('Allowed networks').fill('127.0.0.1')
  await page.getByLabel('Allowed networks').press('Enter')
  await expect(page.locator('li').filter({ hasText: '127.0.0.1' }).first()).toBeVisible()

  // Invalid schedule first, then corrected future window so later retests are in window.
  const fmtLocal = (d: Date) => {
    const pad = (n: number) => String(n).padStart(2, '0')
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`
  }
  const badStart = new Date(Date.now() + 24 * 3600 * 1000)
  const badEnd = new Date(Date.now() + 12 * 3600 * 1000)
  const goodStart = new Date(Date.now() - 1 * 3600 * 1000)
  const goodEnd = new Date(Date.now() + 48 * 3600 * 1000)
  await page.getByLabel('Window start (local time)').fill(fmtLocal(badStart))
  await page.getByLabel('Window end (local time)').fill(fmtLocal(badEnd))
  await page.getByRole('button', { name: 'Next' }).click()
  await expect(page.getByRole('alert')).toContainText('End time must be after start time')

  await page.getByLabel('Window start (local time)').fill(fmtLocal(goodStart))
  await page.getByLabel('Window end (local time)').fill(fmtLocal(goodEnd))
  await page.getByRole('button', { name: 'Next' }).click()

  await expect(page.getByLabel('Planner profile')).toBeVisible()
  await page.getByRole('button', { name: 'Next' }).click()

  await expect(page.getByText('Scope enforcement: Policy gate')).toBeVisible()
  await expect(page.getByText('Scope enforcement: Network + proxy')).toBeVisible()
  await expect(page.getByRole('radio', { name: /Guided/ })).toBeChecked()

  await page.getByRole('button', { name: 'Create task', exact: true }).click()
  await expect(page).toHaveURL(/\/tasks\/[0-9a-f-]{36}$/)
  await expect(page.getByTestId('task-detail-page')).toBeVisible()
  await expect(page.getByTestId('task-start-button')).toBeVisible()

  const taskId = page.url().split('/').pop()!
  writeWorkJson('wizard_task.json', { taskId })
})

test('graph nodes, evidence provenance, lineage filter, 2050-node pagination banner and <200ms longtask', async ({ page, context }) => {
  const { taskId } = readWorkJson<{ taskId: string }>('wizard_task.json', { taskId: '' })
  expect(taskId).not.toBe('')
  const graph = seed<{ intent_id: string; fact_id: string; finding_id: string; evidence_id: string }>('graph_small', { taskId })
  const big = seed<{ big_task_id: string }>('graph_big')

  await context.addInitScript(() => {
    ;(window as unknown as { __lt: number[] }).__lt = []
    try {
      new PerformanceObserver((list) => {
        const w = window as unknown as { __lt: number[] }
        for (const e of list.getEntries()) w.__lt.push(e.duration)
      }).observe({ entryTypes: ['longtask'] })
    } catch {
      // Ignore unsupported entry type.
    }
  })

  await page.goto(`/tasks/${taskId}?tab=graph`)
  await expect(page.getByTestId('react-flow-pane')).toBeVisible()
  await expect.poll(() => page.locator('.react-flow__node').count()).toBeGreaterThan(5)

  const beforeCount = Number(await page.getByTestId('graph-canvas-wrap').getAttribute('data-node-count'))
  await page.getByTestId(`graph-node-card-${graph.intent_id}`).click()
  const inspector = page.getByRole('complementary', { name: 'Node inspector' })
  await expect(inspector).toBeVisible()
  await expect(page.getByTestId('node-evidence-drawer')).toBeVisible()
  await expect(inspector.getByTestId('intent-evidence-detail')).toBeVisible()
  await expect(inspector).toContainText('Graph intent step 0 for lineage test')
  await expect(inspector.getByRole('heading', { name: 'Findings (1)' })).toBeVisible()
  await expect(inspector.getByRole('link', { name: 'L6 graph candidate finding' })).toHaveAttribute('href', `/tasks/${taskId}?tab=findings&expand=${graph.finding_id}`)
  await expect(inspector.getByRole('heading', { name: 'Evidence (1)' })).toBeVisible()
  await expect(inspector).toContainText('Source local deterministic fixture')
  await expect(inspector).toContainText(`sha256 ${'5'.repeat(64)}`)
  await expect(inspector.getByRole('link', { name: 'Open http_request evidence' })).toHaveAttribute('href', `/api/evidence/${graph.evidence_id}/raw`)
  await expect(inspector.getByRole('heading', { name: 'Derived facts (1)' })).toBeVisible()
  await expect(inspector).toContainText('L6 graph fact provenance fixture')
  await expect(inspector).toContainText('agent reported')
  await expect(inspector.getByRole('link', { name: 'Open assessment traces' })).toHaveAttribute('href', `/tasks/${taskId}?tab=traces&intent_id=${graph.intent_id}`)

  await page.getByRole('button', { name: 'Focus lineage' }).click()
  await expect.poll(async () => Number(await page.getByTestId('graph-canvas-wrap').getAttribute('data-node-count'))).toBeLessThan(beforeCount)
  await page.getByRole('button', { name: 'Clear lineage filter' }).click()
  await inspector.getByRole('button', { name: 'Close' }).click()
  await page.getByTestId(`graph-node-card-${graph.fact_id}`).click()
  await expect(page.getByTestId('fact-provenance')).toContainText('agent reported')
  await expect(page.getByTestId('fact-provenance')).toContainText(graph.intent_id)

  // SPA navigation (no full reload) so longtask observer measures graph render only.
  await page.goto('/dashboard')

  // Use direct evaluate function form for SPA navigation (reliable cross Playwright versions).
  await page.goto('/dashboard')
  await page.evaluate((bid: string) => {
    const w = window as unknown as { __lt: number[] }
    w.__lt = []
    history.pushState({}, '', `/tasks/${bid}?tab=graph`)
    window.dispatchEvent(new PopStateEvent('popstate'))
  }, big.big_task_id)

  await expect(page.getByTestId('graph-pagination-banner')).toBeVisible({ timeout: 30_000 })
  await expect.poll(async () => Number(await page.getByTestId('graph-canvas-wrap').getAttribute('data-node-count')), { timeout: 30_000 }).toBe(2000)

  const observed = await page.evaluate(() => ({
    longtasks: (window as unknown as { __lt: number[] }).__lt,
    wrapMax: Number((document.querySelector('[data-testid="graph-canvas-wrap"]') as HTMLElement | null)?.dataset.maxLongtaskMs || 0),
  }))
  const maxLong = observed.longtasks.length ? Math.max(...observed.longtasks) : 0
  console.log(`L6 observed >2000-node graph longtasks: count=${observed.longtasks.length} max=${maxLong.toFixed(1)}ms wrapMax=${observed.wrapMax}ms`)
  expect(maxLong).toBeLessThan(200)
  expect(observed.wrapMax).toBeLessThan(200)
})

test('live activity feed updates via SSE within 1s of backend event injection via locator text', async ({ page }) => {
  await page.goto('/dashboard')
  const feed = page.getByTestId('activity-feed')
  await expect(feed).toBeVisible()

  const createdId = await page.evaluate(async () => {
    const csrf = document.cookie.split(';').map((c) => c.trim()).find((c) => c.startsWith('mendicant_csrf='))?.split('=')[1] || ''
    const r = await fetch('/api/tasks', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': decodeURIComponent(csrf) },
      body: JSON.stringify({ name: `L6 SSE Marker ${Date.now()}`, mode: 'guided', scope: { allowed_networks: ['127.0.0.1/32'] } }),
    })
    const j = await r.json() as { id: string }
    return j.id
  })

  await expect(feed.getByText(createdId, { exact: false }).first()).toBeVisible({ timeout: 1000 })
})

test('SSE Last-Event-ID exact 20-event replay and history gap emits resync', async ({ page }) => {
  const seeded = seed<{ min_id: number; max_id: number }>('insert_marker_events', { value: 30 })
  const startCursor = seeded.max_id - 30

  const replayIds = await page.evaluate(async (cursor: number) => {
    const ctrl = new AbortController()
    const resp = await fetch(`/api/events?last_event_id=${cursor}`, { headers: { 'Last-Event-ID': String(cursor) }, signal: ctrl.signal })
    const reader = resp.body!.getReader()
    const dec = new TextDecoder()
    let buf = ''
    const ids: number[] = []
    while (ids.length < 20) {
      const { value, done } = await reader.read()
      if (done) break
      buf += dec.decode(value, { stream: true })
      let idx: number
      while ((idx = buf.indexOf('\n\n')) >= 0) {
        const block = buf.slice(0, idx)
        buf = buf.slice(idx + 2)
        if (block.startsWith(':')) continue
        const idLine = block.split('\n').find((l) => l.startsWith('id:'))
        if (idLine) ids.push(Number(idLine.slice(3).trim()))
      }
    }
    ctrl.abort()
    return ids.slice(0, 20)
  }, startCursor)

  expect(replayIds.length).toBe(20)
  for (let i = 0; i < 20; i++) expect(replayIds[i]).toBe(startCursor + 1 + i)

  const pruned = seed<{ min_id: number; max_id: number }>('prune_events', { value: 5 })
  expect(pruned.min_id).toBeGreaterThan(5)
  const staleCursor = pruned.min_id - 3
  expect(staleCursor).toBeGreaterThan(0)
  expect(staleCursor).toBeLessThan(pruned.min_id - 1)
  const resyncReason = await page.evaluate(async (cur: number) => {
    return await new Promise<string>((resolve, reject) => {
      const es = new EventSource(`/api/events?last_event_id=${cur}`)
      const timer = window.setTimeout(() => { es.close(); reject(new Error('no resync within 8s')) }, 8000)
      es.addEventListener('resync', (ev) => {
        const d = JSON.parse((ev as MessageEvent).data || '{}') as { reason?: string }
        window.clearTimeout(timer)
        es.close()
        resolve(String(d.reason || ''))
      })
    })
  }, staleCursor)
  expect(resyncReason).toBe('history_gap')
})

test('Approval card A key approves low-risk and exploit A opens modal confirm with command preview', async ({ page }) => {
  const ids = seed<{ low_id: string; exp_id: string }>('approvals')
  await page.goto('/approvals')

  const lowCard = page.getByTestId(`approval-card-${ids.low_id}`)
  await expect(lowCard).toBeVisible()
  await lowCard.focus()
  await page.keyboard.press('a')
  await expect(lowCard).toHaveCount(0, { timeout: 15_000 })
  await expect(page.getByTestId('last-decision-banner')).toContainText('approved')

  const expCard = page.getByTestId(`approval-card-${ids.exp_id}`)
  await expect(expCard).toBeVisible()
  await expCard.focus()
  await page.keyboard.press('a')
  await expect(page.getByTestId('exploit-command-preview')).toContainText('EXPLOIT_CMD_PREVIEW_123')
  await expect(expCard).toHaveCount(1)
  await page.getByTestId('confirm-exploit-approve').click()
  await expect(expCard).toHaveCount(0, { timeout: 15_000 })
  await expect(page.getByTestId('last-decision-banner')).toContainText('approved')
})

test('Markdown XSS payloads neutralized in Chat, Findings and HTML report export', async ({ page }) => {
  const { taskId } = readWorkJson<{ taskId: string }>('wizard_task.json', { taskId: '' })
  await page.goto(`/tasks/${encodeURIComponent(taskId)}?chat=open`)
  await page.getByLabel('Chat session scope').selectOption('assessment')
  await page.getByRole('button', { name: /New chat/ }).first().click()
  await expect(page.getByLabel('Chat message')).toBeEnabled({ timeout: 15_000 })
  await page.getByLabel('Chat message').fill('Please repeat the xss sample payload')
  await page.getByTestId('chat-send-button').click()

  await expect(page.getByTestId('chat-messages').getByText('Safe closing paragraph').first()).toBeVisible({ timeout: 30_000 })
  const chatXss = await page.evaluate(() => ({
    xss: (window as unknown as { __xss?: number }).__xss,
    jsHrefs: document.querySelectorAll('a[href^="javascript:"]').length,
    imgOnerror: document.querySelectorAll('img[onerror]').length,
  }))
  expect(chatXss.xss).toBeUndefined()
  expect(chatXss.jsHrefs).toBe(0)
  expect(chatXss.imgOnerror).toBe(0)

  const f = seed<{ finding_id: string }>('xss_finding', { taskId })
  await page.goto('/findings')
  const row = page.getByTestId(`finding-row-${f.finding_id}`)
  await row.locator('button[aria-expanded]').first().click()
  await expect(page.getByTestId(`finding-detail-${f.finding_id}`)).toBeVisible()
  const findXss = await page.evaluate(() => ({
    xss: (window as unknown as { __xss?: number }).__xss,
    jsHrefs: document.querySelectorAll('a[href^="javascript:"]').length,
    imgOnerror: document.querySelectorAll('img[onerror]').length,
  }))
  expect(findXss.xss).toBeUndefined()
  expect(findXss.jsHrefs).toBe(0)
  expect(findXss.imgOnerror).toBe(0)

  const htmlReport = await page.evaluate(async (fid: string) => {
    const csrf = decodeURIComponent(document.cookie.split(';').map((c) => c.trim()).find((c) => c.startsWith('mendicant_csrf='))?.split('=')[1] || '')
    const r = await fetch('/api/reports/generate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
      body: JSON.stringify({ format: 'html', scope: { type: 'selected', finding_ids: [fid] } }),
    })
    const j = await r.json() as { download_url: string }
    const dl = await fetch(j.download_url)
    return await dl.text()
  }, f.finding_id)
  expect(htmlReport).not.toContain('<img src=x onerror')
  expect(htmlReport).toContain('&lt;img src=x')
  expect(htmlReport).toContain('Content-Security-Policy')

  const reportPage = await page.context().newPage()
  await reportPage.setContent(htmlReport)
  const repXss = await reportPage.evaluate(() => (window as unknown as { __xss?: number }).__xss)
  expect(repXss).toBeUndefined()
  await reportPage.close()
})

test('Retest modal runs one-click retest and shows verdict timeline entry', async ({ page }) => {
  const { taskId } = readWorkJson<{ taskId: string }>('wizard_task.json', { taskId: '' })
  const state = readState()
  const f = seed<{ finding_id: string }>('retest_finding', { taskId })

  await page.goto('/findings')
  await page.getByLabel('Search findings').fill('L6 UI IDOR retest finding')
  const btn = page.getByTestId(`retest-button-${f.finding_id}`)
  await expect(btn).toBeVisible()
  await btn.click()

  await page.getByLabel('Context / fix version notes').fill('L6 GUI retest verification run')
  await page.getByTestId('start-retest-submit').click()
  await expect(page.getByText('Retest started').first()).toBeVisible({ timeout: 15_000 })

  // Expand finding detail to observe the retest timeline entry after completion.
  const row = page.getByTestId(`finding-row-${f.finding_id}`)
  await row.locator('button[aria-expanded]').first().click()
  const timeline = page.getByTestId(`retest-timeline-${f.finding_id}`)
  await expect(timeline).toContainText('Still reproducible', { timeout: 45_000 })
  expect(state.lab_base_url.length).toBeGreaterThan(0)
})

test('Mobile 390x844 approval flow completes without horizontal overflow', async ({ page }) => {
  const { low_id } = seed<{ low_id: string }>('one_low_approval')
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/approvals')

  const checkNoOverflow = async () => {
    const ok = await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)
    expect(ok).toBe(true)
  }
  await expect(page.getByTestId(`approval-card-${low_id}`)).toBeVisible()
  await checkNoOverflow()

  const card = page.getByTestId(`approval-card-${low_id}`)
  await card.getByRole('button', { name: 'Approve', exact: true }).click()
  await expect(card).toHaveCount(0, { timeout: 15_000 })
  await expect(page.getByTestId('last-decision-banner')).toContainText('approved')
  await checkNoOverflow()

  await page.getByRole('button', { name: 'Open navigation menu' }).click()
  await expect(page.getByRole('navigation', { name: 'Main navigation' })).toBeVisible()
  await checkNoOverflow()
})
