import fs from 'node:fs'
import { expect, test } from '@playwright/test'
import { readState, writeUiCreds } from './helpers'

test.describe.configure({ mode: 'serial' })

test('first-run setup with token -> login flow -> LLM profile Test connection green', async ({ page }) => {
  const state = readState()
  const token = fs.readFileSync(state.token_file, 'utf8').trim()
  const password = 'L6-Owner-Pass-Str0ng!9921'

  await page.goto('/')
  await expect(page).toHaveURL(/\/setup/, { timeout: 20_000 })
  await expect(page.getByRole('heading', { name: 'Mendicant first-run setup' })).toBeVisible()

  await page.getByLabel('Setup token').fill(token)
  await page.getByLabel('Admin username').fill('admin')
  await page.locator('#setup-password').fill(password)
  await page.getByTestId('setup-submit').click()

  await expect(page).toHaveURL(/\/dashboard/, { timeout: 20_000 })
  await expect(page.getByTestId('dashboard-page')).toBeVisible()

  // Logout then re-login through /login form.
  await page.getByRole('button', { name: 'Log out' }).click()
  await expect(page).toHaveURL(/\/login/, { timeout: 20_000 })
  await page.getByLabel('Username').fill('admin')
  await page.locator('#login-password').fill(password)
  await page.getByTestId('login-submit').click()
  await expect(page).toHaveURL(/\/dashboard/, { timeout: 20_000 })

  writeUiCreds({ username: 'admin', password })

  // Add mock OpenAI profile and verify Test connection green inside modal.
  await page.goto('/settings/llm')
  await expect(page.getByTestId('llm-settings-page')).toBeVisible()
  await page.getByTestId('add-llm-profile').click()
  await page.locator('#prof-name').fill('L6 Mock OpenAI')
  await page.locator('#prof-base').fill(state.mock_base_url)
  await page.locator('#prof-model').fill('model-l6-mock')

  await page.getByTestId('modal-test-connection').click()
  const result = page.getByTestId('profile-test-result')
  await expect(result).toBeVisible({ timeout: 30_000 })
  await expect(result).toContainText('Connected in')
  await expect(result).toContainText('Tool calling verified (native)')

  await page.getByTestId('save-llm-profile').click()
  const card = page.locator('[data-testid^="llm-profile-card-"]').filter({ hasText: 'L6 Mock OpenAI' })
  await expect(card).toBeVisible()
  await card.getByRole('button', { name: 'Set default' }).click()
})
