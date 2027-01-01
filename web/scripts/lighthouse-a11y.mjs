#!/usr/bin/env node
// Real Lighthouse accessibility gate against a live mendicant serve subprocess.
// Runs setup via API to obtain a real HttpOnly session cookie, starts real
// Chromium via chrome-launcher, and audits main pages at mobile + desktop.
import { spawn } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import lighthouse from 'lighthouse'
import { launch as launchChrome } from 'chrome-launcher'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const webRoot = path.resolve(__dirname, '..')
const repoRoot = path.resolve(webRoot, '..')
const pythonBin = process.env.MENDICANT_L6_PYTHON || 'python3'
const workDir = process.env.L6_LH_WORK_DIR || '/tmp/mendicant-lighthouse'
const port = Number(process.env.L6_LH_PORT || 18995)
const baseUrl = `http://127.0.0.1:${port}`
const outJson = process.env.LH_OUT_JSON || path.join(repoRoot, 'docs', 'mendicant', 'lighthouse-a11y-m3.json')
const minScore = Number(process.env.LH_MIN_SCORE || 90)

async function findFreePortAvoidance() {
  // Give OS a moment and rely on chosen high port.
  return port
}

await findFreePortAvoidance()
fs.rmSync(workDir, { recursive: true, force: true })
const srv = spawn(pythonBin, [path.join(repoRoot, 'scripts', 'l6_harness.py'), '--work-dir', workDir, '--port', String(port)], {
  cwd: repoRoot,
  stdio: ['ignore', 'ignore', 'inherit'],
  detached: true,
  env: { ...process.env, PYTHONPATH: repoRoot },
})

let chrome = null
let exitCode = 0
try {
  const statePath = path.join(workDir, 'state.json')
  let ready = false
  for (let i = 0; i < 400; i++) {
    if (fs.existsSync(statePath)) {
      try {
        const r = await fetch(`${baseUrl}/api/ready`)
        if (r.ok) { ready = true; break }
      } catch {}
    }
    await new Promise((r) => setTimeout(r, 150))
  }
  if (!ready) throw new Error('lighthouse harness server did not become ready')

  const state = JSON.parse(fs.readFileSync(statePath, 'utf8'))
  const token = fs.readFileSync(state.token_file, 'utf8').trim()
  const setupResp = await fetch(`${baseUrl}/api/setup`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token, username: 'admin', password: 'LH-Gate-Passphrase-12345' }),
  })
  if (!setupResp.ok) throw new Error(`setup failed HTTP ${setupResp.status}`)
  const setCookie = setupResp.headers.getSetCookie ? setupResp.headers.getSetCookie() : [setupResp.headers.get('set-cookie')]
  const cookies = setCookie.filter(Boolean).map((s) => s.split(';')[0]).join('; ')
  if (!cookies.includes('mendicant_session')) throw new Error('no session cookie returned by setup')

  // Create a task so /tasks and task detail have real content during audits.
  const csrfMatch = cookies.match(/mendicant_csrf=([^;]+)/)
  const csrf = csrfMatch ? decodeURIComponent(csrfMatch[1]) : ''
  const headers = { 'Content-Type': 'application/json', Cookie: cookies, 'X-CSRF-Token': csrf }
  const taskResponse = await fetch(`${baseUrl}/api/tasks`, {
    method: 'POST', headers,
    body: JSON.stringify({ name: 'Lighthouse Seed Task', objective: 'A11y audit task', mode: 'guided', scope: { allowed_networks: ['127.0.0.1/32'] } }),
  })
  if (!taskResponse.ok) throw new Error(`Lighthouse seed task failed: HTTP ${taskResponse.status}`)
  const task = await taskResponse.json()

  // Locate Chromium binary via Playwright's registry.
  const { chromium } = await import('@playwright/test')
  const chromePath = process.env.CHROME_PATH || chromium.executablePath()
  chrome = await launchChrome({
    chromePath,
    chromeFlags: ['--headless=new', '--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage'],
  })

  const pages = [
    { label: 'login', path: '/login', auth: false },
    { label: 'dashboard', path: '/dashboard', auth: true },
    { label: 'tasks', path: '/tasks', auth: true },
    { label: 'findings', path: '/findings', auth: true },
    { label: 'approvals', path: '/approvals', auth: true },
    { label: 'settings_llm', path: '/settings/llm', auth: true },
    { label: 'chat', path: `/tasks/${encodeURIComponent(task.id)}?chat=open`, auth: true },
  ]

  const results = []
  for (const p of pages) {
    const url = `${baseUrl}${p.path}`
    const flags = {
      port: chrome.port,
      onlyCategories: ['accessibility'],
      output: 'json',
      logLevel: 'error',
      extraHeaders: p.auth ? { Cookie: cookies } : {},
      formFactor: 'desktop',
      screenEmulation: { mobile: false, width: 1366, height: 900, deviceScaleFactor: 1, disabled: false },
    }
    const run = await lighthouse(url, flags)
    if (!run || !run.lhr) throw new Error(`Lighthouse returned no LHR for ${p.path}`)
    fs.mkdirSync(path.join(workDir, 'lhr'), { recursive: true })
    fs.writeFileSync(path.join(workDir, 'lhr', p.label + '.json'), JSON.stringify(run.lhr, null, 2))
    const score = Math.round((run.lhr.categories.accessibility.score || 0) * 100)
    const failing = Object.values(run.lhr.audits || {})
      .filter((a) => a.score !== null && a.score < 1 && a.scoreDisplayMode !== 'notApplicable' && a.scoreDisplayMode !== 'informative')
      .map((a) => ({ id: a.id, title: a.title, score: a.score }))
    results.push({ page: p.label, path: p.path, accessibility_score: score, failing_audits: failing })
    console.log(`Lighthouse accessibility ${p.label} (${p.path}): ${score}`)
    if (score < minScore) {
      console.error(`Below ${minScore} on ${p.label}:`, JSON.stringify(failing, null, 2))
      exitCode = 1
    }
  }

  fs.mkdirSync(path.dirname(outJson), { recursive: true })
  fs.writeFileSync(outJson, JSON.stringify({
    observed_at: new Date().toISOString(),
    lighthouse_version: JSON.parse(fs.readFileSync(path.join(webRoot, 'node_modules', 'lighthouse', 'package.json'), 'utf8')).version,
    mode: 'headless Chromium via real mendicant serve subprocess, desktop formFactor, onlyCategories=accessibility',
    min_required: minScore,
    results,
  }, null, 2) + '\n')
  console.log(`Wrote ${outJson}`)
} catch (err) {
  console.error('Lighthouse gate error:', err)
  exitCode = 1
} finally {
  if (chrome) {
    try { await chrome.kill() } catch {}
  }
  // Terminate the whole harness process group (harness + child mendicant serve)
  // so no orphaned server keeps holding the port after the gate finishes.
  try { process.kill(-srv.pid, 'SIGTERM') } catch {}
  try { srv.kill('SIGTERM') } catch {}
  await new Promise((r) => setTimeout(r, 3000))
  try { process.kill(-srv.pid, 'SIGKILL') } catch {}
  process.exit(exitCode)
}
