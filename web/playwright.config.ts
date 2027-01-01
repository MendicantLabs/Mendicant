import { defineConfig } from '@playwright/test'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const repoRoot = path.resolve(__dirname, '..')
const workDir = process.env.L6_WORK_DIR || '/tmp/mendicant-l6'
const port = Number(process.env.L6_PORT || 18987)
const baseURL = `http://127.0.0.1:${port}`
const pythonBin = process.env.MENDICANT_L6_PYTHON || 'python3'

export default defineConfig({
  testDir: './tests/e2e',
  workers: 1,
  timeout: 90_000,
  expect: { timeout: 15_000 },
  fullyParallel: false,
  retries: 0,
  reporter: [
    ['list'],
    ['json', { outputFile: path.join(workDir, 'playwright-results.json') }],
  ],
  use: {
    baseURL,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    video: 'off',
  },
  projects: [
    {
      name: 'setup',
      testMatch: /auth-setup\.spec\.ts/,
      use: { browserName: 'chromium', viewport: { width: 1366, height: 900 } },
    },
    {
      name: 'chromium',
      dependencies: ['setup'],
      testIgnore: [/auth-setup\.spec\.ts/],
      use: { browserName: 'chromium', viewport: { width: 1366, height: 900 } },
    },
    {
      name: 'firefox-smoke',
      dependencies: ['setup'],
      testMatch: /smoke\.spec\.ts/,
      use: { browserName: 'firefox', viewport: { width: 1280, height: 800 } },
    },
    {
      name: 'webkit-smoke',
      dependencies: ['setup'],
      testMatch: /smoke\.spec\.ts/,
      use: { browserName: 'webkit', viewport: { width: 1280, height: 800 } },
    },
  ],
  webServer: {
    command: `"${pythonBin}" scripts/l6_harness.py --work-dir "${workDir}" --port ${port}`,
    url: `${baseURL}/api/ready`,
    cwd: repoRoot,
    reuseExistingServer: false,
    timeout: 120_000,
    env: {
      ...process.env,
      PYTHONPATH: repoRoot,
      L6_WORK_DIR: workDir,
    },
  },
})
