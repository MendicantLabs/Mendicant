#!/usr/bin/env node
// CI check: committed src/api/schema.d.ts must match openapi.json generation.
import { execFileSync } from 'node:child_process'
import { mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = fileURLToPath(new URL('..', import.meta.url))
const tmp = mkdtempSync(join(tmpdir(), 'mendicant-openapi-ts-'))
try {
  const out = join(tmp, 'schema.d.ts')
  const bin = join(root, 'node_modules', '.bin', 'openapi-typescript')
  execFileSync(bin, [join(root, '..', 'openapi.json'), '-o', out], { cwd: root, stdio: 'pipe' })
  const expected = readFileSync(join(root, 'src', 'api', 'schema.d.ts'), 'utf8')
  const actual = readFileSync(out, 'utf8')
  if (expected !== actual) {
    console.error('openapi-typescript schema is out of sync with openapi.json. Run `npm run codegen`.')
    process.exit(1)
  }
  console.log('openapi-typescript schema in sync with openapi.json')
} finally {
  rmSync(tmp, { recursive: true, force: true })
}
