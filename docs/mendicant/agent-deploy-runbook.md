# Mendicant M6 Agent Deploy and Release Verification Runbook

This runbook is for an external Linux host with Docker Engine and Compose v2. It verifies a Mendicant M6 package on that host and reports observed results separately from earlier milestone records. Use `Mendicant/` inside the fresh unpack directory as the project root.

## Non-negotiable rules

1. Do not edit product source, Dockerfiles, manifests, or tests to make a gate pass. If a gate fails, capture redacted logs and report the failure on the unmodified package.
2. Zero skipped tests are allowed in every automated tier. Never set environment flags to skip browser, Docker, proxy, or PTY checks. A tier that cannot run is **NOT RUN**, never passed.
3. Keep host exposure on loopback. Only `app` may publish a loopback port. Never change Compose to publish `proxy` or `sandbox-manager`.
4. Never enable `--dev-local-executor` in Compose or production. Only the isolated loopback L6 and Lighthouse harnesses pass it to their own temporary fixture server.
5. Do not set `MENDICANT_PROXY_SSL_INSECURE=1` outside the isolated L4 test environment file. Never print or upload `.env`, `setup_token.txt`, cookies, CSRF tokens, API keys, `MENDICANT_SECRET_KEY`, `MENDICANT_INTERNAL_TOKEN`, or `MENDICANT_SANDBOX_TOKEN`.
6. Do not touch unrelated Docker workloads. L4 uses its own random Compose project and cleans its own labeled resources. Run on a local Linux filesystem such as ext4, xfs, btrfs, or tmpfs, not a network or FUSE share.
7. Use Python 3.12 or newer. All automated checks use deterministic fixtures, loopback lab servers, or mock model endpoints and require no real LLM API key.

## Package contract

Packages follow `Mendicant-M<X>-R<Y>.zip`. For M6 the expected package is `Mendicant-M6-R1.zip` and `package` in `RELEASE_INFO.json` is `Mendicant-M6-R1`.

The prebuilt archive contains `RELEASE_INFO.json`, `REVIEW_BUILD_INFO.json`, source, compiled `web/dist`, Python `dist/` wheel and sdist, `provenance.json`, `sbom-*.cdx.json`, and `SHA256SUMS.txt`.

### Integrity and mode checks

Run these from `Mendicant/` without changing files:

```sh
python3 - <<'PY'
import json
from pathlib import Path
info = json.loads(Path('RELEASE_INFO.json').read_text())
prov = json.loads(Path('dist/provenance.json').read_text())
assert info['package'].startswith('Mendicant-M'), info
assert info['filename'] == info['package'] + '.zip', info
assert len(info['commit_sha']) == 40, info
assert prov['git_commit'] == info['commit_sha'], (prov['git_commit'], info['commit_sha'])
assert prov['tree_dirty_at_build'] is False, prov
print('package:', info['package'], 'commit_sha:', info['commit_sha'])
PY
(cd dist && sha256sum -c SHA256SUMS.txt)
test -x install.sh && test -x backup.sh && test -x restore.sh && test -x scripts/ci_local.sh
test -x docker/entrypoint.sandbox.sh
sh -n scripts/ci_local.sh
bash -n install.sh && bash -n backup.sh && bash -n restore.sh
```

`dist/SHA256SUMS.txt` produced by the local build script lists the wheel and sdist. The GitHub release workflow additionally appends SBOM checksums. `sha256sum -c` verifies every entry present in that file; check separately that `sbom-python.cdx.json` and `sbom-web.cdx.json` exist and are valid JSON. Preserve `0755` on the shell entrypoints. Do not hand-edit `RELEASE_INFO.json` or `dist/` after verification.

## Host environment

Check before building:

```sh
docker info
docker compose version
python3 --version
node --version
npm --version
df -h .
```

Create an isolated Python environment and install locked dependencies:

```sh
python3 -m venv .venv-m6
.venv-m6/bin/python -m pip install --require-hashes -r requirements-dev.lock
.venv-m6/bin/python -m pip install --no-deps -e .
.venv-m6/bin/python -m pip install "mitmproxy>=12,<13"
(cd web && npm ci)
(cd web && npx playwright install --with-deps chromium firefox webkit)
```

## Gates

### 1. Focused compatibility and migration checks

```sh
.venv-m6/bin/python -m pytest -q -ra \
  tests/test_alembic_m0_schema.py \
  tests/test_assessment_concurrency_and_scoping.py \
  tests/test_worker_directives.py \
  tests/test_oversight_workspace.py \
  tests/test_execution_readiness_m4.py \
  tests/test_execution_http_m4.py \
  tests/test_execution_provenance_m4.py \
  tests/test_api_graphs_m1.py \
  tests/test_graphs_m1.py \
  tests/test_openapi_snapshot.py \
  tests/test_docker_compose_static_m2.py \
  tests/test_l4_harness_static_m2.py

.venv-m6/bin/python scripts/export_openapi.py --check
(cd web && npm run check:openapi)
```

Pass criteria: zero failures, zero errors, and zero skips. OpenAPI and generated TypeScript checks report in-sync, not merely regenerated without comparison. Also run a clean `alembic upgrade head` and `alembic check` from a non-repository working directory using a temporary `MENDICANT_DB` path.

### 2. Zero-skip fast tier

```sh
MENDICANT_PYTHON="$PWD/.venv-m6/bin/python" sh scripts/ci_local.sh
```

Pass criteria: final banner `ci_local fast tier: ALL GATES PASSED`. This includes foreign-CWD Alembic/drift/integrity, OpenAPI snapshot, ruff, full non-Docker pytest with JUnit zero-skip enforcement, `npm ci`, lint, typecheck, Vitest, build, and production npm audit. Fast tier deliberately excludes L4, L6, and Lighthouse. Report its actual pytest and Vitest counts from the current run, not counts from older runbooks.

### 3. L4 real-Docker containment and tool readiness

The current L4 suite contains **12 tests** and zero skips are allowed. Earlier external `10 passed` results on M2 or M4 commits do not close L4 for M6.

```sh
PYTHONPATH="$PWD" .venv-m6/bin/python -m pytest tests_l4/ -q -ra --junitxml=/tmp/m6-l4.xml
```

Verify the JUnit XML has 12 test cases and no failures, errors, or skips. The two new tests in `tests_l4/test_l4_05_tool_readiness.py` check:

- Manifest executables exist and are on PATH as non-root UID `10001` under a read-only root filesystem in both `bridge_egress` and `proxy_only` sandboxes.
- Isolated Censys package metadata reports version 2.3.0 without requiring Censys credentials for the version check.
- Raw ICMP socket creation succeeds in `bridge_egress` with `NET_RAW` and fails in `proxy_only` without `NET_RAW`, without sending any packet to a target.
- Explicit live readiness and `list_tool_defs` agree: raw tools are not offered in `proxy_only`, Censys is not offered without credentials, and readiness responses contain no Compose secret values.

Then run the combined Docker tier if you want the script's JUnit and environment wrapper:

```sh
MENDICANT_PYTHON="$PWD/.venv-m6/bin/python" sh scripts/ci_local.sh --with-docker
```

Also run the live deployment smoke script from the package on the Docker host and record its JSON result separately from L4. Do not enable production `--dev-local-executor` for that smoke.

### 4. L6 browser matrix and Lighthouse

After `(cd web && npm run build)` and browser installation:

```sh
export L6_WORK_DIR="$(mktemp -d /tmp/m6-l6.XXXXXX)"
(cd web && L6_PORT=18987 MENDICANT_L6_PYTHON="$PWD/../.venv-m6/bin/python" npx playwright test)
python3 - "$L6_WORK_DIR/playwright-results.json" <<'PY'
import json, sys
stats = json.load(open(sys.argv[1], encoding='utf-8'))['stats']
assert int(stats['expected']) > 0, stats
assert int(stats['unexpected']) == 0, stats
assert int(stats['skipped']) == 0, stats
assert int(stats['flaky']) == 0, stats
print('L6 stats ok:', stats)
PY
```

The JSON file is written to `"$L6_WORK_DIR/playwright-results.json"` and the check above reads it directly. The suite includes setup, full Chromium gate tests, Live oversight tests, Chromium smoke, Firefox smoke, and WebKit smoke. Do not substitute Chromium-only results for the cross-browser matrix.

Run Lighthouse with the repository script and require score `>= 90` on every checked page:

```sh
MENDICANT_L6_PYTHON="$PWD/.venv-m6/bin/python" \
LH_OUT_JSON=/tmp/m6-lighthouse-a11y.json \
L6_LH_PORT=18995 \
node web/scripts/lighthouse-a11y.mjs
```

For the combined release tier on a fully equipped Docker host, `MENDICANT_PYTHON="$PWD/.venv-m6/bin/python" sh scripts/ci_local.sh --full` runs fast tier, L4, L6, and Lighthouse together.

### 5. Beta validation and release archive

Run after committing, on a clean tree, with `MENDICANT_PYTHON` pointing to your environment:

```sh
.venv-m6/bin/python scripts/validate_beta.py
```

Do not use `scripts/release/release.py` merely as a check command. It is a gated tag-and-build script, creates a tag before building, and runs only `validate_beta.py` for beta validation. The M6 compatibility summary and package `RELEASE_INFO.json` record the complete observed local gates and explicitly unexecuted external gates.

## Required operator report

Report back:

1. Exact archive filename, SHA-256, `package`, and `commit_sha`, plus confirmation that `provenance.json` and `dist/SHA256SUMS.txt` match.
2. Docker Engine and Compose versions, host architecture, and resolved running app/sandbox/proxy image IDs and digests. Distinguish local image tags from immutable digests.
3. Actual observed results and runtimes for focused tests, `ci_local.sh` fast tier, L4 12-test suite, L6 JSON stats, Lighthouse scores, beta validation, and deployment smoke.
4. Alembic current/head revision, `alembic check` result, and confirmation that legacy main-agent chat, retest transcripts, drafts, and graph data survived upgrade.
5. Every tier not run and the precise blocker. Never convert NOT RUN or unobserved external results into a pass.
