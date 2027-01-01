# Mendicant

**Mendicant is a provider-agnostic, multi-agent security research
platform** with persistent graph-based memory, evidence-driven
reporting, and human-in-the-loop governance. It is built for **authorized
security work only**: consequential actions stop at an approval gate
scoped to the engagement, out-of-scope activity is a hard stop, and
decisions are audited.

> **Authorization required.** Only run Mendicant against systems you
> own or are explicitly authorized to test. See
> [docs/mendicant/authorization.md](docs/mendicant/authorization.md).

Mendicant is AGPLv3-licensed software incorporating upstream work by
ARCANGEL0 (see `LICENSE` and `NOTICE.md`). It is pre-1.0 software:
functional and tested against local SQLite databases and inert fixtures,
not production-hardened.

## Milestone status (M0-M5 and M6 local compatibility work complete; external Docker release gates remain environment-dependent, version `0.2.0a1`)

M0 was the repository-consolidation, packaging, and schema baseline
milestone. M1 (2026-12-28, commit `faedf4b`) delivered the unified engine:

- **API server:** `mendicant serve` runs a single-process FastAPI /
  Uvicorn server (`workers=1`) over SQLite in WAL mode on loopback
  `127.0.0.1:8787`, serving 153 OpenAPI paths at the current compatibility head: health/ready, setup
  (`POST /api/setup`) plus authenticated auth/session/CSRF endpoints,
  engagements/tasks lifecycle, chat sessions and non-blocking runs with
  SSE streaming (`Last-Event-ID` resync), approvals, findings, LLM
  profiles (including `POST /api/settings/llm/apply` to hot-reload the
  pool), MCP servers, custom tools, scope/policy, and internal traffic
  ingest. OpenAPI JSON at `/api/openapi.json`, Swagger UI at `/api/docs`.
- **Engine:** goal decomposer, persistent planner (todolist `task_plans`,
  fingerprint wake suppression, out-of-scope rejection), multi-worker
  fleet with atomic `claim_intent` and provenance, task state machine
  with `state_version` and global emergency stop, transactional outbox
  `activity_events`, approval engine (matrix, 900 second TTL default,
  trusted rules), unified tool runtime wrapping Armory binaries, custom
  argv tools, and real MCP stdio/Streamable HTTP clients with quarantine
  enforcement, cancel-token execution that kills the subprocess process
  group, and OpenAI-compatible/Anthropic LLM clients with pool failover
  and `llm_call_records`.
- **Crash recovery:** SIGKILL-safe. In-flight intents, tasks, and chat
  runs are marked `interrupted`/`process_restarted` on restart, no side
  effects or LLM loops replay, steering cards survive, and operators
  recover via confirm and `requeue-as-new`.
- **Test evidence:** 385 passed, 0 skipped on Python 3.12 and 3.13
  (327 M1 tests plus 58 M2 non-Docker tests), including real loopback
  HTTP interception and HTTPS MITM decryption tests. Full M1 record:
  PRD Section 16.2; M2 record and L4 status: Section 16.3.
- **M2 Docker sandbox and MITM platform (implemented):** Docker Compose
  topology (`app`, `proxy`, `sandbox-manager`, `control-net`/`ingest-net`
  internal networks, loopback-only port publish), `sandbox-manager`
  sidecar as sole Docker socket holder with strict guardrails, per-task
  Docker sandboxes with non-root `10001` execution and writable workspace
  volumes, embedded mitmproxy service (`mendicant.proxy.service`) with
  per-task listener ports `18700..18999`, socket-bound task attribution,
  per-install MITM CA (private key `0600` only in `proxy-data`, public cert
  only in sandboxes), proxy scope ACL + mandatory metadata/internal
  denials, bounded disk spool with `dropped_flows` counter, online backup
  and verified restore including evidence blobs, orphan reconciliation,
  and the L4 real-Docker test suite (`tests_l4/`, now 12 tests including image readiness and schema filtering).
- **M2 network modes:** `bridge_egress` is default (NAT egress, raw SYN
  scans work, scope enforced by policy gate plus proxy on HTTP tools, with
  honest `"Policy gate (bash can bypass network scope)"` labeling).
  `proxy_only` is an explicit opt-in (`internal=True` bridge, no external
  route, badge `"Network-contained (proxy only)"`).
- **M2 verification boundary:** the build environment had **no Docker
  daemon**, so L4 has NOT been executed yet. Run it on your Docker host
  with `pytest tests_l4/ -v` or
  `MENDICANT_PYTHON=... sh scripts/ci_local.sh --with-docker`. Full
  instructions: [M2 local testing runbook](docs/mendicant/m2-local-testing.md).
- **Textual TUI and `--legacy` removed.** The terminal console,
  `mendicant --fixture` Textual loop, `--legacy` companion chat, and the
  legacy JSON credential/preference/session stores are gone from the
  installed package. Legacy `--legacy` is rejected by the CLI with exit
  code 2.
- **Current operator interface:** the React GUI is served by the same FastAPI app and includes the assessment wizard, explicit lifecycle controls, Live central participant conversations, activity and execution inspection, graph and lineage views, findings, retests, approvals, traffic, evidence, and report tools. Legacy `?tab=graph` and compatibility chat entry points remain supported.
- **Secrets and API keys:** LLM API keys belong in the SQL `llm_profiles`
  table (managed via the API or environment profiles) and environment
  variables, never in `~/.config/mendicant/credentials.json`. Mendicant
  never reads or writes `credentials.json`, the JSON preference store, or
  `sessions/*.json` during startup or runs. API responses never return
  plaintext LLM/MCP secrets after creation, and logs never record API
  keys, setup tokens, session tokens, or `Authorization` headers.

## Features retained from the baseline

- **Multi-agent fleet with provider-agnostic inference.** Hosted and
  self-hosted providers are handled through a profile/pool layer; models
  are selected by provider and model ID, with concurrency and usage limits
  per profile.
- **Persistent graph-based memory.** Assets, findings, and evidence
  relationships live in SQLite (WAL mode) and survive restarts.
- **Evidence integrity and reporting.** Findings carry evidence with
  claim digests; verification requires a human decision or a deterministic
  method, and reports reconcile evidence against recorded ground truth.
- **Human-in-the-loop governance.** High-impact tool categories require
  explicit per-call approval with engagement-scope validation.
- **Unified assessment oversight.** Live opens in a central durable conversation with compact participant navigation and a collapsible, resizable activity inspection rail. Eligible worker conversations support bounded, incarnation-aware durable directives consumed at safe checkpoints, while offline workers and retesters use tool-free record-grounded explanations. Report writer and coordinator channels provide direct assistant messaging with persistent delivery state and provenance. Opening or messaging a conversation never starts assessment execution. Production task execution uses readiness-gated sandbox capabilities and never falls back to host execution.
- **Administrative CLI** (`mendicant admin ...`): offline status,
  configuration validation, diagnostic export, migration checks, and
  fixture database setup.
- **Redacted diagnostics.** Logs and diagnostic bundles pass secret-scan
  tests with planted canaries.

## Architecture

Python 3.12+ (tested on 3.12 and 3.13) services over **SQLite** persistence via
SQLAlchemy async (`aiosqlite`, WAL mode), Alembic migrations, FastAPI with a
single Uvicorn worker, and an MCP integration layer. PostgreSQL, `asyncpg`,
`psycopg`, and `pgserver` are not supported or installed.

## Quickstart

### Recommended: Docker Compose (sandboxed execution + prebuilt GUI)

```bash
./install.sh
# open http://127.0.0.1:8787 (or the MENDICANT_PORT set by install.sh in .env)
```

`install.sh` generates a local `.env` at mode `0600`, builds the app image
(including the React SPA and `web/dist`), proxy, sandbox and sandbox-manager
images, and binds services on loopback only. Complete first-run admin setup at
`/setup` using the `setup_token.txt` inside the container data directory
(`docker compose exec app sh -c 'cat /data/setup_token.txt'` or your data dir).

### Host Python package install (venv or pipx)

Requires **Python 3.12 or newer**. Recommended install is **pipx** (isolated
from system Python):

```bash
pipx install .           # from an unpacked checkout; or ./install-pipx.sh
pipx ensurepath          # then open a new shell if needed
mendicant --version      # mendicant 0.2.0a1
mendicant --help
mendicant serve --help
```

You can also `pipx install ./mendicant-0.2.0a1-py3-none-any.whl` from a
prebuilt wheel, or install reproducibly from the hash-locked lockfile:

```bash
python3.12 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.lock
.venv/bin/pip install --no-deps .
```

### Run the server

Plain `mendicant` with no subcommand defaults to `mendicant serve`.

Build the SPA once on host runs if you want the browser GUI at `/` (without it
`GET /` returns JSON service metadata and the API still works):

```bash
(cd web && npm ci && npm run build)
```

```bash
mendicant serve                       # http://127.0.0.1:8787 (loopback default)
mendicant serve --db ~/assessments/client-1.db
mendicant serve --fixture             # fixture SQLite DB, fixture mode label, no fleet/MCP
mendicant serve --dev-local-executor  # DEV ONLY: run tools via local subprocesses (no Docker)
```

On first run, create the admin account with the setup token written to
`setup_token.txt` in the instance data directory (`/setup` in the browser, or
`POST /api/setup` then `POST /api/auth/setup`). All
platform routes require the session cookie or an API key; mutating routes
require the CSRF header. Programmatic scripts should login via
`POST /api/auth/login` and carry the cookie plus `X-CSRF-Token`.

Endpoints on the default bind:

- Liveness: `http://127.0.0.1:8787/api/health`
- Readiness (checks SQLite connectivity and `alembic_version`): `http://127.0.0.1:8787/api/ready`
- OpenAPI JSON: `http://127.0.0.1:8787/api/openapi.json` (docs UI: `/api/docs`)

### Operator and verification documentation

- Operations (backup, auto-backup, restore drills, upgrades, rollback, troubleshooting): [`docs/OPERATIONS.md`](docs/OPERATIONS.md)
- M6 migration/compatibility and release verification summary: [`docs/mendicant/compatibility-m6.md`](docs/mendicant/compatibility-m6.md)
- Threat model and honest network containment limits: [`docs/SECURITY.md`](docs/SECURITY.md)
- Real-assessment checklist and GUI workflow: [`docs/ENGAGEMENT_GUIDE.md`](docs/ENGAGEMENT_GUIDE.md)
- Unified oversight workspace, persistence, provenance, and security boundaries: [`docs/mendicant/oversight-workspace.md`](docs/mendicant/oversight-workspace.md)
- Benchmarks and WAL soak reports: [`docs/BENCHMARKS.md`](docs/BENCHMARKS.md), [`docs/SOAK.md`](docs/SOAK.md)
- Audit completeness, clean-room and third-party notices: [`docs/AUDIT_COVERAGE.md`](docs/AUDIT_COVERAGE.md), [`docs/CLEAN_ROOM.md`](docs/CLEAN_ROOM.md), [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)
- M3 agent deploy runbook (409 non-Docker tests on M3 packages): [`docs/mendicant/agent-deploy-runbook.md`](docs/mendicant/agent-deploy-runbook.md)

`--dev-local-executor` executes tools directly on the host with no
containment. It defaults OFF, is refused without the explicit flag, and
must never be enabled in the Compose production config (M2 adds Docker
sandboxes). Without it, M1 runs tools through the policy gate and
approvals only, with execution refused unless a sandbox backend exists.

### Run the Docker Compose stack (M2)

```bash
./install.sh
# Builds app, proxy, sandbox-manager, and sandbox toolbox images, starts
# Compose on loopback http://127.0.0.1:8787, prints the one-time setup token.
```

Docker Compose runs `app` with `mendicant serve --allow-remote-bind` inside
the container. Host port publishing defaults to loopback via `MENDICANT_BIND_HOST=127.0.0.1`;
set it to a specific host IPv4 or `0.0.0.0` to bind a LAN interface or all IPv4 interfaces.
Use `MENDICANT_PUBLIC_ORIGIN` for DNS names or HTTPS reverse proxies. `--dev-local-executor` is never set
by Compose. Backups: `./backup.sh`; verified restore: `./restore.sh --archive FILE.zip --yes`.
For **always-on HTTPS** with Caddy (HTTP redirect, secure cookies, and no direct host
HTTP port on `app`), run `./install-https.sh` and see the
[HTTPS reverse proxy guide](docs/mendicant/https-reverse-proxy.md).

See [backup.md](docs/mendicant/backup.md) and the
[M2 local testing runbook](docs/mendicant/m2-local-testing.md).

By default `--host` comes from `MENDICANT_HOST` (else `127.0.0.1`) and `--port`
from `MENDICANT_PORT` (else `8787`). Non-loopback binds are refused unless you
pass `--allow-remote-bind` explicitly (which prints a security warning).
Server startup enforces single-process execution (`WEB_CONCURRENCY` and
`UVICORN_WORKERS` must be unset or `1`), takes an exclusive `flock` on
`<db_dir>/.mendicant.lock` held for process lifetime, and runs Alembic
migrations before binding the port. Stop with Ctrl-C or SIGTERM; shutdown is
clean (exit code 0).

For `--fixture` mode without `--db`, the database is `MENDICANT_FIXTURE_DB` or
`<default_data_dir>/fixture.db`. You can pre-create it offline:

```bash
mendicant admin setup-fixture --json
mendicant admin status --fixture --json
mendicant --fixture admin check-migrations --json
```

`--db` accepts a SQLite file path (for example `~/assessments/client-1.db`) or
a `sqlite+aiosqlite://` URL, via the flag or `MENDICANT_DATABASE_URL` /
`MENDICANT_DB`. PostgreSQL URLs are rejected at startup. Run only one backend
process per database file.

### Editable development

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.lock --require-hashes  # optional hash-locked dev deps
# or standard editable install with dev extras:
.venv/bin/pip install -e ".[dev]"
```

Run the test suite (SQLite WAL, inert fixtures, real Uvicorn subprocess, and
packaging tests, zero skips expected):

```bash
python3 -m pytest tests/ -q -ra
```

## Exporting legacy TUI JSON data (manual, read-only)

If you have legacy files from the retired TUI (`credentials.json` and
`settings.json` in your config directory and `sessions/*.json` in your data
directory), export them manually with the standalone stdlib-only script. The
server never reads these files and never runs the exporter automatically:

```bash
python3 scripts/export_legacy_json.py \
  --config-dir ~/.config/mendicant \
  --data-dir ~/.local/share/mendicant \
  --out ~/mendicant-legacy-export
```

- Outputs `archive.json` (redacted by default), `archive.md` (always
  redacted, shareable summary), and `manifest.json` (SHA256 digests of the
  original source files plus warnings).
- Source files are never modified, moved, or deleted, and `--out` inside a
  source directory is refused (exit code 2). Symlinked session files are
  skipped. Malformed session JSON files are recorded as warnings while other
  files continue (pass `--strict` for exit code 1 on warnings, `--force` to
  write into a non-empty destination).
- `--include-secrets` includes raw secrets in `archive.json` only (written
  mode `0600` with a loud warning). `archive.md` never contains raw secrets.
  Exported data is not imported into SQL engagements automatically.

## Environments

- **Supported:** Linux or macOS; Python 3.12 to 3.13; SQLite 3.35+ (WAL mode).
- **Validated:** Linux (x86_64) on Python 3.12 on SQLite WAL. Python 3.13 is
  supported by packaging metadata. See
  [docs/mendicant/known-limitations.md](docs/mendicant/known-limitations.md).

## Documentation

- [Setup](docs/mendicant/setup.md) and
  [configuration](docs/mendicant/configuration.md)
- [Authorization boundaries](docs/mendicant/authorization.md) and
  [data handling](docs/mendicant/data-handling.md)
- [M2 local testing runbook](docs/mendicant/m2-local-testing.md) (Docker L4 E2E and gates)
- [Backup and recovery](docs/mendicant/backup.md) and
  [troubleshooting](docs/mendicant/troubleshooting.md)
- [Known limitations](docs/mendicant/known-limitations.md)
- [Regression scorecard](docs/mendicant/scorecard.md) and
  [supply-chain review](docs/mendicant/supply-chain.md)
- [Release process](docs/mendicant/releasing.md) and
  [changelog](docs/mendicant/changelog.md)
- [Development history](docs/development/) (phase-by-phase
  implementation notes, historical pre-M0 record)

## Contributing

Contributions are welcome. Note that this project only accepts changes consistent with its
authorized-use constraints: no offensive capability against
non-consenting targets, no weakened approval gates, and fixture-based
tests only.

## Security

To report a vulnerability, use the private channel described in
[SECURITY.md](SECURITY.md). Please do not file public issues for
security problems or include credentials, assessment data, or
unauthorized target information in any issue or pull request.

## Known limitations

Mendicant is pre-1.0 software. It includes a browser GUI and removes the
Textual TUI. In Docker Compose, production task tools execute only inside
readiness-gated per-task sandboxes managed by `sandbox-manager`; production
bash never falls back to host execution. Outside Compose, tool execution runs
through host subprocesses only with the dev-only `--dev-local-executor` flag
(no containment, never for production). L4 real-Docker E2E now has 12 tests
in `tests_l4/`, including two tool-image readiness and schema-filtering tests,
and **must be run on a Docker host** (`--with-docker`) for a package to claim
that gate. Docker was unavailable in this environment, so L4 was NOT RUN here.
Observed compatibility is fixture-based and does not establish universal
security or production readiness. The full list is in
[docs/mendicant/known-limitations.md](docs/mendicant/known-limitations.md).

## Credits and license

Mendicant is licensed under AGPL-3.0-only and incorporates upstream code by
ARCANGEL0 and contributors (copyright notices retained; the upstream portions
remain MIT-licensed as attributed in `NOTICE.md`). See
[LICENSE](LICENSE) and [NOTICE.md](NOTICE.md). Companion artwork credits are listed in
`mendicant/pets/catalog.py`.
