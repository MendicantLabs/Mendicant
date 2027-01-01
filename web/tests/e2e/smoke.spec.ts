import { expect, test } from '@playwright/test'
import { loginViaUi } from './helpers'

test('main flows smoke: login -> dashboard -> tasks -> findings -> approvals', async ({ page, browserName }) => {
  const errors: string[] = []
  page.on('pageerror', (err) => errors.push(String(err)))

  await loginViaUi(page)
  for (const path of ['/tasks', '/findings', '/approvals', '/settings/llm']) {
    await page.goto(path)
    await expect(page.locator('h1').first()).toBeVisible({ timeout: 20_000 })
    const noOverflow = await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)
    expect(noOverflow, `${browserName} horizontal overflow on ${path}`).toBe(true)
  }
  expect(errors).toEqual([])
})
