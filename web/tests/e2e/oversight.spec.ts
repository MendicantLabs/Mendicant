import { expect, test, type Locator, type Page } from '@playwright/test'
import { loginViaUi, seed } from './helpers'

interface OversightSeed {
  assessment_a_id: string
  assessment_b_id: string
  worker_a_id: string
  worker_a_secondary_id: string
  worker_b_id: string
  worker_a_incarnation_id: string
  intent_a_id: string
  finding_a_id: string
  retest_a_id: string
  retest_session_id: string
  approval_a_id: string
}

async function selectAssessment(page: Page, assessmentId: string): Promise<Locator> {
  const selector = page.getByTestId('global-assessment-selector')
  await selector.selectOption(assessmentId)
  await expect(selector).toHaveValue(assessmentId)
  const workspace = page.getByTestId('oversight-workspace')
  await expect(workspace).toBeVisible()
  return workspace
}

async function centralConversation(page: Page, participantName: string): Promise<Locator> {
  const conversation = page.getByTestId('central-conversation')
  await expect(conversation).toBeVisible()
  await expect(conversation).toHaveAttribute('role', 'region')
  await expect(conversation.getByRole('heading', { name: participantName, exact: true })).toBeVisible()
  await expect(page.getByRole('dialog', { name: participantName, exact: true })).toHaveCount(0)
  return conversation
}

async function openConversation(page: Page, participantName: string): Promise<Locator> {
  await page.getByRole('button', { name: `Open conversation with ${participantName}`, exact: true }).click()
  return centralConversation(page, participantName)
}

test('default Live overview opens the coordinator centrally while readiness and Start remain explicit', async ({ page }) => {
  const ids = await seed<OversightSeed>('oversight')
  await loginViaUi(page)
  const conversationRequests: string[] = []
  let readinessRequests = 0
  let startRequests = 0
  page.on('request', (request) => {
    const path = new URL(request.url()).pathname
    if (path.startsWith(`/api/tasks/${ids.assessment_a_id}/oversight/conversations`)) {
      conversationRequests.push(`${request.method()} ${path}`)
    }
    if (request.method() === 'POST' && path === `/api/tasks/${ids.assessment_a_id}/execution/readiness`) readinessRequests += 1
    if (request.method() === 'POST' && path === `/api/tasks/${ids.assessment_a_id}/start`) startRequests += 1
  })

  let workspace = await selectAssessment(page, ids.assessment_a_id)
  const conversation = await centralConversation(page, 'Coordinator')
  await expect(conversation.getByLabel('Message assistant')).toBeEnabled()
  await expect(workspace.getByRole('button', { name: 'Start assessment', exact: true })).toBeVisible()
  await expect(workspace.getByRole('button', { name: 'Chat', exact: true })).toHaveCount(0)
  await expect(workspace.getByRole('tab', { name: 'Chat', exact: true })).toHaveCount(0)
  await expect(workspace.getByRole('region', { name: 'Activity timeline', exact: true })).toBeVisible()
  await expect.poll(() => conversationRequests.some((entry) => entry === `POST /api/tasks/${ids.assessment_a_id}/oversight/conversations`)).toBe(true)
  await expect.poll(() => conversationRequests.some((entry) => entry.startsWith(`GET /api/tasks/${ids.assessment_a_id}/oversight/conversations/`))).toBe(true)
  expect(startRequests).toBe(0)

  await page.goto(`/tasks/${ids.assessment_a_id}?tab=overview`)
  workspace = page.getByTestId('oversight-workspace')
  await expect(workspace).toBeVisible()
  await centralConversation(page, 'Coordinator')
  const secondary = workspace.getByTestId('live-secondary-panels')
  await expect(secondary).not.toHaveAttribute('open', '')
  await secondary.locator('summary').click()
  await expect(secondary).toHaveAttribute('open', '')
  await expect(secondary.getByTestId('live-service-health')).toBeVisible()
  await expect(secondary.getByTestId('worker-scaling-card')).toBeVisible()
  await expect(secondary.getByText('Tokens & cost', { exact: true })).toBeVisible()
  await expect(secondary.getByText('Sandbox:', { exact: true })).toBeVisible()

  await expect(workspace.getByTestId('execution-readiness-report')).toHaveCount(0)
  expect(readinessRequests).toBe(0)
  await workspace.getByText('Execution controls & readiness', { exact: true }).click()
  await workspace.getByTestId('execution-readiness-button').click()
  const report = workspace.getByTestId('execution-readiness-report')
  await expect(report).toBeVisible()
  await expect(report).toContainText(`Executor: local_process · Task: ${ids.assessment_a_id}`)
  await expect(report).toContainText('Image: not applicable')
  await expect(report).toContainText('Digest: not resolved')
  await expect(report).toContainText('Available tools:')
  expect(readinessRequests).toBe(1)
  expect(startRequests).toBe(0)
})

test('central participant switching preserves worker and assistant threads without starting execution', async ({ page }) => {
  const ids = await seed<OversightSeed>('oversight')
  await loginViaUi(page)
  let startRequests = 0
  page.on('request', (request) => {
    if (request.method() === 'POST' && new URL(request.url()).pathname === `/api/tasks/${ids.assessment_a_id}/start`) startRequests += 1
  })
  await selectAssessment(page, ids.assessment_a_id)

  const pathname = new URL(page.url()).pathname
  let conversation = await openConversation(page, ids.worker_a_id)
  await expect(conversation.getByText('Worker directive', { exact: true })).toBeVisible()
  await expect(conversation.getByText(`Incarnation ${ids.worker_a_incarnation_id}`, { exact: true })).toBeVisible()
  expect(new URL(page.url()).pathname).toBe(pathname)

  const question = 'Remember this draft-only worker guidance'
  await conversation.getByLabel('Message worker').fill(question)
  await conversation.getByRole('button', { name: 'Send directive', exact: true }).click()

  const operator = conversation.getByRole('article', { name: 'Operator message', exact: true }).filter({ hasText: question })
  await expect(operator.getByText('Recorded', { exact: true })).toBeVisible()
  await expect(conversation.getByRole('article', { name: 'Generated status explanation', exact: true })).toHaveCount(0)

  await page.reload()
  await expect(page.getByTestId('global-assessment-selector')).toHaveValue(ids.assessment_a_id)
  conversation = await centralConversation(page, ids.worker_a_id)
  await expect(conversation.getByText(question, { exact: true })).toBeVisible()
  await expect(operator.getByText('Recorded', { exact: true })).toBeVisible()

  const secondaryDraft = 'Unsent draft for the second worker only'
  conversation = await openConversation(page, ids.worker_a_secondary_id)
  await expect(conversation.getByText(question, { exact: true })).toHaveCount(0)
  await expect(conversation.getByLabel('Message worker')).toHaveValue('')
  await conversation.getByLabel('Message worker').fill(secondaryDraft)

  conversation = await openConversation(page, 'Reporter')
  await expect(conversation.getByText('Direct assistant', { exact: true })).toBeVisible()
  await expect(conversation.getByText(question, { exact: true })).toHaveCount(0)
  await expect(conversation.getByLabel('Message assistant')).toHaveValue('')
  await conversation.getByLabel('Message assistant').fill('Summarize this recorded assessment for the report.')
  await conversation.getByRole('button', { name: 'Send message', exact: true }).click()
  const direct = conversation.getByRole('article', { name: 'Direct assistant response', exact: true })
  await expect(direct).toBeVisible({ timeout: 30_000 })
  await expect(direct).toContainText('Mock assistant reply: scope gate active and session healthy.')
  await expect(direct.getByText('Delivered', { exact: true })).toBeVisible()

  conversation = await openConversation(page, ids.worker_a_secondary_id)
  await expect(conversation.getByLabel('Message worker')).toHaveValue(secondaryDraft)
  await expect(conversation.getByText('Mock assistant reply: scope gate active and session healthy.', { exact: true })).toHaveCount(0)
  conversation = await openConversation(page, ids.worker_a_id)
  await expect(conversation.getByText(question, { exact: true })).toBeVisible()
  expect(startRequests).toBe(0)
})

test('running workers queue directives for the displayed incarnation', async ({ page }) => {
  const ids = await seed<OversightSeed>('oversight')
  await seed('oversight_running', { taskId: ids.assessment_a_id })
  await loginViaUi(page)
  await selectAssessment(page, ids.assessment_a_id)

  const conversation = await openConversation(page, ids.worker_a_id)
  await expect(conversation.getByText(`Incarnation ${ids.worker_a_incarnation_id}`, { exact: true })).toBeVisible()
  const guidance = 'Prioritize the existing authorized fixture evidence'
  await conversation.getByLabel('Message worker').fill(guidance)
  await conversation.getByRole('button', { name: 'Send directive', exact: true }).click()

  const operator = conversation.getByRole('article', { name: 'Operator message', exact: true }).filter({ hasText: guidance })
  await expect(operator.getByText('Queued', { exact: true })).toBeVisible()
  await expect(conversation.getByRole('article', { name: 'Worker directive response', exact: true })).toHaveCount(0)
  await conversation.getByText('Channel behavior and provenance', { exact: true }).click()
  await expect(conversation.getByText(/queued is not consumed or answered/)).toBeVisible()
})

test('older oversight history loads once without losing the latest page', async ({ page }) => {
  const ids = await seed<OversightSeed>('oversight')
  await loginViaUi(page)
  await selectAssessment(page, ids.assessment_a_id)

  const conversation = await openConversation(page, ids.worker_a_id)
  const records = conversation.getByRole('article', { name: 'Historical record', exact: true })
  await expect(records).toHaveCount(50)
  await expect(conversation.getByText('L6 bounded history message 54', { exact: true })).toBeVisible()
  await expect(conversation.getByText('L6 bounded history message 00', { exact: true })).toHaveCount(0)

  await conversation.getByRole('button', { name: 'Load older messages', exact: true }).click()
  await expect(records).toHaveCount(55)
  await expect(conversation.getByText('L6 bounded history message 00', { exact: true })).toBeVisible()
  await expect(conversation.getByText('L6 bounded history message 54', { exact: true })).toBeVisible()
  await expect(conversation.getByRole('button', { name: 'Load older messages', exact: true })).toHaveCount(0)
})

test('retest oversight and its original transcript remain read-only and linked', async ({ page }) => {
  const ids = await seed<OversightSeed>('oversight')
  await loginViaUi(page)
  await selectAssessment(page, ids.assessment_a_id)

  const participantName = 'Retest: L6 Oversight recorded finding'
  const conversation = await openConversation(page, participantName)
  await expect(conversation.getByText('Read-only status', { exact: true })).toBeVisible()
  await conversation.getByLabel('Ask about recorded status').fill('What conclusion was recorded?')
  await conversation.getByRole('button', { name: 'Send message', exact: true }).click()
  await expect(conversation.getByRole('article', { name: 'Generated status explanation', exact: true })).toContainText('Mock assistant reply', { timeout: 30_000 })

  await conversation.getByRole('link', { name: 'Open original read-only retest transcript', exact: true }).click()
  await expect(page).toHaveURL(new RegExp(`/tasks/${ids.assessment_a_id}\\?chat=open&session=${ids.retest_session_id}`))
  await expect(page.getByText('L6 original retest result remains readable', { exact: true })).toBeVisible()
  await expect(page.getByText(/This participant transcript is read-only/)).toBeVisible()
  await expect(page.getByTestId('chat-send-button')).toHaveCount(0)

  await page.getByRole('link', { name: 'Open oversight participant conversation', exact: true }).click()
  await centralConversation(page, participantName)
  expect(new URL(page.url()).searchParams.get('agent')).toBe(`retester:${ids.retest_a_id}`)
})

test('unsent drafts remain scoped to their agent and assessment', async ({ page }) => {
  const ids = await seed<OversightSeed>('oversight')
  await loginViaUi(page)
  await selectAssessment(page, ids.assessment_a_id)

  const alphaDraft = 'Draft belonging only to assessment A alpha'
  const betaDraft = 'Draft belonging only to assessment A beta'
  const otherAssessmentDraft = 'Draft belonging only to assessment B'

  let conversation = await openConversation(page, ids.worker_a_id)
  await conversation.getByLabel('Message worker').fill(alphaDraft)

  conversation = await openConversation(page, ids.worker_a_secondary_id)
  await expect(conversation.getByLabel('Message worker')).toHaveValue('')
  await conversation.getByLabel('Message worker').fill(betaDraft)

  await selectAssessment(page, ids.assessment_b_id)
  await expect(page.getByRole('article', { name: `${ids.worker_b_id}, Worker`, exact: true })).toBeVisible()
  conversation = await openConversation(page, ids.worker_b_id)
  await expect(conversation.getByLabel('Message worker')).toHaveValue('')
  await expect(conversation.getByText(betaDraft, { exact: true })).toHaveCount(0)
  await conversation.getByLabel('Message worker').fill(otherAssessmentDraft)

  await selectAssessment(page, ids.assessment_a_id)
  conversation = await openConversation(page, ids.worker_a_id)
  await expect(conversation.getByLabel('Message worker')).toHaveValue(alphaDraft)
  await expect(conversation.getByText(otherAssessmentDraft, { exact: true })).toHaveCount(0)

  conversation = await openConversation(page, ids.worker_a_secondary_id)
  await expect(conversation.getByLabel('Message worker')).toHaveValue(betaDraft)

  await selectAssessment(page, ids.assessment_b_id)
  conversation = await openConversation(page, ids.worker_b_id)
  await expect(conversation.getByLabel('Message worker')).toHaveValue(otherAssessmentDraft)
  await expect(conversation.getByText(alphaDraft, { exact: true })).toHaveCount(0)
})

test('activity inspection, rail controls, safe stop cancellation, and mobile layout work together', async ({ page }) => {
  const ids = await seed<OversightSeed>('oversight')
  await seed('oversight_running', { taskId: ids.assessment_a_id })
  await loginViaUi(page)
  const workspace = await selectAssessment(page, ids.assessment_a_id)

  const roster = workspace.getByRole('region', { name: 'Conversation participants', exact: true })
  await expect(roster.getByRole('article')).toHaveCount(5)
  await expect(roster.getByRole('article', { name: `${ids.worker_a_id}, Worker`, exact: true })).toContainText(`Recorded worker assignment ${ids.intent_a_id}`)
  await expect(roster.getByRole('article', { name: `${ids.worker_a_secondary_id}, Worker`, exact: true })).toBeVisible()
  await expect(roster.getByRole('article', { name: 'Retest: L6 Oversight recorded finding, Retester', exact: true })).toBeVisible()
  await expect(roster.getByRole('article', { name: 'Reporter, Report writer', exact: true })).toBeVisible()
  await expect(roster.getByRole('article', { name: 'Coordinator, Coordinator', exact: true })).toBeVisible()

  await workspace.getByText('Pending approvals', { exact: true }).click()
  const informedReview = workspace.getByRole('link', { name: 'Review exact arguments and decide', exact: true })
  await expect(informedReview).toHaveAttribute('href', `/approvals?task_id=${ids.assessment_a_id}&approval=${ids.approval_a_id}`)
  await expect(workspace.getByRole('button', { name: 'Approve', exact: true })).toHaveCount(0)
  await expect(workspace.getByText('Review the exact command or request before confirming.', { exact: true })).toHaveCount(0)
  await informedReview.click()
  await expect(page.getByTestId(`approval-card-${ids.approval_a_id}`)).toBeVisible()
  await expect(page.getByTestId(`approval-card-${ids.approval_a_id}`)).toHaveCount(1)
  await page.goBack()
  await expect(workspace).toBeVisible()

  const timeline = workspace.getByRole('region', { name: 'Activity timeline', exact: true })
  const scope = timeline.getByLabel('Activity scope')
  await expect(scope).toHaveValue('selected')
  await scope.selectOption('all')
  const needle = 'Recorded oversight timeline needle'
  await expect(timeline.getByText(needle, { exact: true })).toBeVisible()
  await expect(timeline.getByText('Recorded tool call step 2 using bash', { exact: true })).toBeVisible()
  await expect(workspace.getByText(/L6_RAW_ARGUMENT_MUST_NOT_RENDER/)).toHaveCount(0)
  await expect(timeline.getByText('Oversight timeline needle: authorization checkpoint recorded', { exact: true })).toHaveCount(0)
  await expect(timeline.getByText('Recorded other assessment checkpoint', { exact: true })).toHaveCount(0)
  await timeline.getByLabel('Search activity').fill('oversight_timeline_needle')
  await expect(timeline.getByRole('list', { name: 'Recorded oversight activity' }).getByRole('listitem')).toHaveCount(1)

  await timeline.getByRole('button', { name: `Inspect activity: ${needle}`, exact: true }).click()
  let inspector = workspace.getByTestId('activity-inspector')
  await expect(inspector).toBeVisible()
  await expect(inspector.getByRole('heading', { name: 'Activity inspector', exact: true })).toBeVisible()
  await expect(inspector.getByRole('heading', { name: 'Recorded details', exact: true })).toBeVisible()
  await expect(inspector.getByText('Worker id', { exact: true })).toBeVisible()
  await expect(inspector.getByText(ids.worker_a_id, { exact: true })).toBeVisible()
  await expect(inspector.getByText('Duration ms', { exact: true })).toBeVisible()
  await inspector.getByRole('button', { name: 'Open participant conversation', exact: true }).click()
  const conversation = await centralConversation(page, ids.worker_a_id)
  await expect(inspector).toHaveCount(0)
  expect(new URL(page.url()).searchParams.get('agent')).toBe(encodeURIComponent(`worker:${ids.worker_a_id}`))

  await expect(scope).toHaveValue('selected')
  await expect(timeline.getByText(ids.worker_a_secondary_id, { exact: false })).toHaveCount(0)
  await timeline.getByRole('button', { name: 'Inspect activity: Recorded tool call step 2 using bash', exact: true }).click()
  inspector = workspace.getByTestId('activity-inspector')
  await expect(inspector.getByText('Tool name', { exact: true })).toBeVisible()
  await expect(inspector.getByText('bash', { exact: true })).toBeVisible()
  await expect(inspector.getByText('Duration ms', { exact: true })).toBeVisible()
  await expect(inspector.getByTestId('activity-execution-detail')).toHaveCount(0)
  await expect(workspace.getByText(/L6_RAW_ARGUMENT_MUST_NOT_RENDER/)).toHaveCount(0)
  await inspector.getByRole('button', { name: 'Close inspector', exact: true }).click()

  const compactActivity = conversation.getByLabel(`Live activity in conversation with ${ids.worker_a_id}`, { exact: true })
  await expect(compactActivity).toBeVisible()
  await compactActivity.getByRole('button', { name: 'Inspect live activity: Recorded tool call step 2 using bash', exact: true }).click()
  inspector = workspace.getByTestId('activity-inspector')
  await expect(inspector).toContainText('Recorded tool call step 2 using bash')
  await inspector.getByRole('button', { name: 'Close inspector', exact: true }).click()
  await expect(timeline).toBeVisible()
  await scope.selectOption('all')
  await expect(timeline.getByText(ids.worker_a_secondary_id, { exact: false }).first()).toBeVisible()

  const resize = workspace.getByRole('separator', { name: 'Resize activity panel', exact: true })
  await expect(resize).toHaveAttribute('aria-valuenow', '360')
  await resize.focus()
  await resize.press('ArrowLeft')
  await expect(resize).toHaveAttribute('aria-valuenow', '376')
  await resize.press('ArrowRight')
  await expect(resize).toHaveAttribute('aria-valuenow', '360')
  await resize.scrollIntoViewIfNeeded()
  const resizeBox = await resize.boundingBox()
  expect(resizeBox).not.toBeNull()
  if (resizeBox) {
    const startX = resizeBox.x + resizeBox.width / 2
    const startY = resizeBox.y + Math.min(40, resizeBox.height / 2)
    await page.mouse.move(startX, startY)
    await page.mouse.down()
    await page.mouse.move(startX - 40, startY, { steps: 4 })
    await page.mouse.up()
    await expect(resize).toHaveAttribute('aria-valuenow', '400')
  }

  await timeline.getByRole('button', { name: 'Collapse activity panel', exact: true }).click()
  await expect(timeline).toHaveCount(0)
  await workspace.getByRole('button', { name: 'Expand activity panel', exact: true }).click()
  await expect(timeline).toBeVisible()
  await expect(resize).toHaveAttribute('aria-valuenow', '400')

  let controlRequests = 0
  page.on('request', (request) => {
    if (request.method() === 'POST' && /\/api\/tasks\/[^/]+\/(stop|emergency-stop)$/.test(new URL(request.url()).pathname)) controlRequests += 1
  })
  await workspace.getByText('Execution controls & readiness', { exact: true }).click()
  await workspace.getByRole('group', { name: 'Assessment execution controls' }).getByRole('button', { name: 'Stop assessment', exact: true }).click()
  const confirmation = page.getByRole('dialog', { name: 'Confirm assessment stop', exact: true })
  await expect(confirmation).toBeVisible()
  await confirmation.getByRole('button', { name: 'Cancel', exact: true }).click()
  await expect(confirmation).toHaveCount(0)
  expect(controlRequests).toBe(0)
  await expect(roster.getByRole('article', { name: `${ids.worker_a_id}, Worker`, exact: true })).toBeVisible()

  await page.setViewportSize({ width: 390, height: 844 })
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  await centralConversation(page, ids.worker_a_id)
  const mobileCentralBox = await conversation.boundingBox()
  const mobileActivityBox = await workspace.getByRole('complementary', { name: 'Activity panel', exact: true }).boundingBox()
  const mobileRosterBox = await roster.boundingBox()
  expect(mobileCentralBox).not.toBeNull()
  expect(mobileActivityBox).not.toBeNull()
  expect(mobileRosterBox).not.toBeNull()
  expect(mobileCentralBox!.y).toBeLessThan(mobileActivityBox!.y)
  expect(mobileActivityBox!.y).toBeLessThan(mobileRosterBox!.y)
  await expect(conversation.getByLabel('Message worker')).toBeVisible()
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  await timeline.getByRole('button', { name: 'Collapse activity panel', exact: true }).click()
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
})


test('assessment detail reuses the central conversation and graph while preserving legacy chat deep links', async ({ page }) => {
  const ids = await seed<OversightSeed>('oversight')
  await loginViaUi(page)
  await page.goto(`/tasks/${ids.assessment_a_id}?tab=agents`)

  const workspace = page.getByTestId('oversight-workspace')
  await expect(workspace).toBeVisible()
  await centralConversation(page, 'Coordinator')
  await workspace.getByRole('button', { name: 'Attack graph', exact: true }).click()
  await expect(page.getByTestId('assessment-graph-panel')).toBeVisible()
  await expect(page.getByTestId('central-conversation')).toHaveCount(0)
  await expect(workspace.getByRole('region', { name: 'Activity timeline', exact: true })).toBeVisible()

  await openConversation(page, ids.worker_a_id)
  await expect(page.getByTestId('assessment-graph-panel')).toHaveCount(0)
  expect(new URL(page.url()).searchParams.get('tab')).toBe('agents')
  expect(new URL(page.url()).searchParams.get('agent')).toContain('worker')

  await workspace.getByRole('button', { name: 'Attack graph', exact: true }).click()
  await expect(page.getByTestId('assessment-graph-panel')).toBeVisible()
  await workspace.getByRole('button', { name: 'Return to chat', exact: true }).click()
  await centralConversation(page, ids.worker_a_id)
  await expect(page.getByTestId('assessment-graph-panel')).toHaveCount(0)

  await page.goto(`/tasks/${ids.assessment_a_id}?tab=graph`)
  await expect(page.getByTestId('assessment-graph-panel')).toBeVisible()
  await expect(page.locator('#assessment-chat')).toHaveCount(0)

  // General chat lives in Live. Legacy links still open the compatibility drawer
  // and return keyboard focus to a visible task control when closed.
  await page.goto(`/tasks/${ids.assessment_a_id}?chat=open`)
  await expect(page.locator('#assessment-chat')).toBeVisible()
  await page.getByLabel('Close assessment chat').click()
  await expect(page.locator('#assessment-chat')).toBeHidden()
  await expect.poll(() => page.evaluate(() => document.activeElement?.tagName)).not.toBe('BODY')
})


test('execution inspector renders redacted retrieval, source outcome, and safe output without downloads', async ({ page }) => {
  const ids = await seed<OversightSeed>('oversight')
  await page.route(`**/api/tasks/${ids.assessment_a_id}/oversight/activity**`, async (route) => {
    await route.fulfill({
      json: {
        items: [{
          id: 'activity_event:fixture-retrieval',
          timestamp: '2026-01-01T00:01:00Z',
          kind: 'read_artifact',
          agent_role: 'worker',
          agent_subject_id: ids.worker_a_id,
          summary: 'Recorded artifact retrieval fixture',
          details: {
            retrieval_status: 'success',
            exit_status: 'success',
            source_exit_status: 'error',
            tool_execution_id: 'fixture-execution-m6',
            tool_name: 'read_artifact',
          },
          record_type: 'historical_record',
        }],
        total: 1,
      },
    })
  })
  await page.route('**/api/tool-executions/fixture-execution-m6', async (route) => {
    await route.fulfill({
      json: {
        id: 'fixture-execution-m6',
        engagement_id: ids.assessment_a_id,
        tool_name: 'read_artifact',
        record_kind: 'retrieval',
        exit_status: 'success',
        retrieval_status: 'success',
        exit_code: 0,
        timed_out: false,
        duration_ms: 8,
        blocked_by_scope: false,
        args: { artifact_id: 'artifact-safe', token: '[REDACTED]' },
        diagnostics: { error: 'Recorded source diagnostic [REDACTED]' },
        output_preview: 'Safe fixture output preview [REDACTED]',
        artifact: {
          artifact_id: 'artifact-safe',
          sha256: 'fixture-sha',
          size_bytes: 32,
          download_url: '/api/artifacts/artifact-safe/raw',
        },
        output_download_url: '/api/artifacts/artifact-safe/raw',
        source_tool_execution_id: 'fixture-source-m6',
        source_exit_status: 'error',
        source_exit_code: 2,
        source_timed_out: false,
        source_blocked_by_scope: false,
        traffic_ids: ['traffic-safe-1'],
      },
    })
  })

  await loginViaUi(page)
  await page.goto(`/tasks/${ids.assessment_a_id}?tab=overview`)
  const workspace = page.getByTestId('oversight-workspace')
  const timeline = workspace.getByRole('region', { name: 'Activity timeline', exact: true })
  await timeline.getByLabel('Activity scope').selectOption('all')
  await expect(timeline.getByTestId('retrieval-outcome-badge')).toContainText('success')
  await expect(timeline.getByTestId('source-outcome-badge')).toContainText('error')
  await timeline.getByRole('button', { name: 'Inspect activity: Recorded artifact retrieval fixture', exact: true }).click()

  const inspector = workspace.getByTestId('activity-inspector')
  const execution = inspector.getByTestId('activity-execution-detail')
  await expect(execution).toBeVisible()
  await expect(inspector.getByTestId('retrieval-outcome-badge')).toContainText('Retrieval')
  await expect(inspector.getByTestId('source-outcome-badge')).toContainText('Source')
  await expect(execution).toContainText('Safe fixture output preview [REDACTED]')
  await expect(execution).toContainText('Recorded source diagnostic [REDACTED]')
  await expect(execution).toContainText('artifact-safe')
  await expect(inspector.getByRole('link', { name: 'Download artifact', exact: true })).toHaveCount(0)
  await expect(execution.getByRole('link', { name: 'Open traffic interaction traffic-safe-1', exact: true })).toHaveAttribute(
    'href',
    `/tasks/${ids.assessment_a_id}?tab=traffic&interaction=traffic-safe-1`,
  )
})
