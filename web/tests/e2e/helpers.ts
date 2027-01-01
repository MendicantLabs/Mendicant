import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { expect, type Page } from '@playwright/test'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
export const repoRoot = path.resolve(__dirname, '..', '..', '..')
export const workDir = process.env.L6_WORK_DIR || '/tmp/mendicant-l6'

export interface HarnessState {
  base_url: string
  db_file: string
  token_file: string
  work_dir: string
  lab_base_url: string
  mock_base_url: string
}

export function readState(): HarnessState {
  return JSON.parse(fs.readFileSync(path.join(workDir, 'state.json'), 'utf8')) as HarnessState
}

export function readUiCreds(): { username: string; password: string } {
  return JSON.parse(fs.readFileSync(path.join(workDir, 'ui_state.json'), 'utf8')) as { username: string; password: string }
}

export function writeUiCreds(creds: { username: string; password: string }) {
  fs.writeFileSync(path.join(workDir, 'ui_state.json'), JSON.stringify(creds), { mode: 0o600 })
}

export function readWorkJson<T>(name: string, fallback: T): T {
  const p = path.join(workDir, name)
  if (!fs.existsSync(p)) return fallback
  return JSON.parse(fs.readFileSync(p, 'utf8')) as T
}

export function writeWorkJson(name: string, value: unknown) {
  fs.writeFileSync(path.join(workDir, name), JSON.stringify(value, null, 2), { mode: 0o600 })
}

export function seed<T = Record<string, unknown>>(action: string, extra: { taskId?: string; value?: string | number } = {}): T {
  const py = process.env.MENDICANT_L6_PYTHON || 'python3'
  const args = [path.join(repoRoot, 'scripts', 'l6_seed.py'), '--work-dir', workDir, '--action', action]
  if (extra.taskId) args.push('--task-id', extra.taskId)
  if (extra.value !== undefined) args.push('--value', String(extra.value))
  const stdout = execFileSync(py, args, {
    cwd: repoRoot,
    env: { ...process.env, PYTHONPATH: repoRoot },
    encoding: 'utf8',
  })
  const lines = stdout.trim().split('\n')
  return JSON.parse(lines[lines.length - 1]) as T
}

export async function loginViaUi(page: Page) {
  const creds = readUiCreds()
  await page.goto('/login')
  await page.getByLabel('Username').fill(creds.username)
  await page.locator('#login-password').fill(creds.password)
  await page.getByTestId('login-submit').click()
  await expect(page).toHaveURL(/\/dashboard/, { timeout: 20_000 })
  await expect(page.getByTestId('dashboard-page')).toBeVisible()
}
