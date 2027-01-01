# Mendicant

**Mendicant is a provider-agnostic, multi-agent security research
platform** with persistent graph-based memory, evidence-driven
reporting, and human-in-the-loop governance. It is built for **authorized
security work only**: consequential actions stop at an approval gate
scoped to the engagement, out-of-scope activity is a hard stop, and
decisions are audited.

> **Authorization required.** Only run Mendicant against systems you
> own or are explicitly authorized to test. See
> [Authorization and acceptable use](docs/mendicant/authorization.md).

Mendicant is licensed under `AGPL-3.0-only` and incorporates upstream MIT
code by ARCANGEL0 and contributors (see `LICENSE` and `NOTICE.md`).
Current version: `0.2.0a1` (pre-1.0 software).

## What operators get

- **FastAPI server and web console:** single-process Uvicorn (`workers=1`)
  over SQLite in WAL mode. Serves health/ready endpoints, first-run setup,
  auth/session/CSRF, engagements and tasks lifecycle, chat with SSE
  streaming, approvals, findings, LLM profiles with pool hot-reload, MCP
  servers, custom tools, scope/policy, and traffic ingest. OpenAPI JSON is
  served dynamically at `/api/openapi.json`, Swagger UI at `/api/docs`.
- **Multi-agent engine:** goal decomposition, persistent planner,
  multi-worker fleet with atomic intent claiming, approval policy matrix,
  trusted rules, and global emergency stop. OpenAI-compatible and Anthropic
  model clients with pool failover (optional `litellm` extra for other
  providers).
- **Sandboxed execution:** in Docker Compose, task tools run inside per-task
  Docker sandboxes managed by `sandbox-manager`. Production execution never
  falls back to the host.
- **Save-only assessment creation:** wizard creation saves a draft with an
  idempotency key. Starting execution is a separate explicit action;
  opening or messaging a conversation never starts a run.
- **Live oversight workspace:** durable participant conversations,
  bounded directives to eligible live workers, record-grounded Q&A for
  offline workers and retesters, and report-writer/coordinator messaging.
- **Crash recovery:** interrupted work is marked on restart and never
  auto-replays side effects; recovery uses explicit confirmation and
  requeue-as-new.
- **Backups and maintenance:** online SQLite backups, offline verified
  restore tooling, redacted diagnostics, and `mendicant admin` commands
  (`status`, `validate-config`, `export-diagnostics`, `check-migrations`,
  `upgrade`, `setup-fixture`, `reset-setup-token`).

## Install and run: Docker Compose (recommended production path)

Requirements: Linux with Docker Engine 24+ and Docker Compose v2. The HTTPS
installer also requires Docker Compose **2.24.4+**.

### Standard HTTP (loopback or LAN bind)

```bash
./install.sh
```

`install.sh` generates `.env` (mode `0600`) with random secrets, builds the
`sandbox` toolbox image and the `app`, `proxy`, and `sandbox-manager` images,
starts the stack on `http://127.0.0.1:8787` (loopback by default), waits for
`/api/ready`, and prints the one-time setup token.

Open `/setup` in a browser to set the admin password. If you need the token
again before completing setup:

```bash
docker compose exec -T app cat /data/setup_token.txt
```

To bind a LAN interface or all IPv4 interfaces on HTTP:

```bash
./install.sh --bind-host 192.168.1.50 --public-origin http://192.168.1.50:8787
# or all IPv4 interfaces:
./install.sh --bind-host 0.0.0.0
```

Do **not** use `--reconfigure-env` on an existing install unless you intend
to rotate `MENDICANT_SECRET_KEY` (it rewrites `.env` with new random secrets,
making previously stored encrypted credentials undecryptable).

### Always-on HTTPS with Caddy

```bash
./install-https.sh
```

`install-https.sh` runs a pinned Caddy reverse proxy on ports 80 and 443,
redirects HTTP to HTTPS, enables secure cookies, and unpublishes the direct
host HTTP port on `app`. Run with `--help` or see the
[HTTPS reverse proxy guide](docs/mendicant/https-reverse-proxy.md) for domain
(ACME/public CA) vs IP (Caddy internal CA) modes and existing-project flags.

## Host Python install (`pipx` or `pip`): API, fixture, or dev use

Host package installs run the Python API server, but **do not provide the
Docker per-task sandbox manager stack**. Outside Compose, production task
tool execution is refused unless a sandbox backend is configured or you pass
the development-only `--dev-local-executor` flag (host subprocesses, no
containment; never use for production engagements). Prefer Docker Compose
for real engagements.

`install-pipx.sh` runs `pipx install .`, which resolves dependency ranges
from `pyproject.toml` and does not use the hash-locked `requirements.lock`.
For a hash-locked runtime install use a venv instead:

```bash
python3.12 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.lock
.venv/bin/pip install --no-deps .
```

The wheel contains the backend and migrations but not the prebuilt web UI.
Build the web console once from this directory (Node 20+ required on host):

```bash
(cd web && npm ci && npm run build)
export MENDICANT_WEB_DIST="$PWD/web/dist"   # needed if running mendicant from another directory
```

The server looks for `web/dist/index.html` in `MENDICANT_WEB_DIST`, then
`./web/dist` relative to the directory you start it from, then
`/opt/mendicant/web/dist`. Without `web/dist`, `/` returns service JSON while
the API still works.

Run the server (Python 3.12+ required):

```bash
mendicant serve --db ~/assessments/client-1.db   # default 127.0.0.1:8787
mendicant serve                                  # default DB ~/.local/share/mendicant/mendicant.db
```

Setup token is written to `setup_token.txt` in the database directory at
mode `0600` until setup completes. Non-loopback host binds require
`--allow-remote-bind` (prints a security warning).

### Fixture mode (no target execution)

```bash
mendicant admin setup-fixture --json
mendicant serve --fixture
mendicant admin status --fixture --json
```

Fixture mode uses a separate fixture SQLite database and local fixtures and
does not start fleet or MCP background processes.

## Model profiles and configuration

LLM profiles and API keys are managed in **Settings** in the web console or
via `/api/llm-profiles` (pool hot-reload at `POST /api/settings/llm/apply`)
and stored in SQLite `llm_profiles`. API responses do not echo plaintext keys
after creation. Legacy JSON credential files are never read.

Common environment variables and Compose variables are documented in
[Configuration](docs/mendicant/configuration.md) and `.env.example`. See also
[Inference protocols and profiles](docs/INFERENCE_PROTOCOLS.md).

## Backup, upgrade, and rollback

- Backup: online backup in Settings (`POST /api/system/backup`) or a stdlib-only
  snapshot via `scripts/offline_backup_restore.py backup`. Verified restore:
  `POST /api/system/restore` or `scripts/offline_backup_restore.py restore`.
- Startup runs Alembic migrations to head (`0010_execution_readiness`) after
  taking an online SQLite backup of an existing database. Never run multiple
  backend processes against the same SQLite file.
- Upgrade Compose: pause assessments, take an online backup (Settings or
  `POST /api/system/backup`), preserve `.env` (especially `MENDICANT_SECRET_KEY`)
  and Docker volumes, update source, then:

  ```bash
  docker compose up -d --build app
  ```

- Production rollback restores a verified pre-upgrade backup together with
  the previous application version and matching `MENDICANT_SECRET_KEY`, not
  Alembic `downgrade()`. Details in
  [Backup and recovery](docs/mendicant/backup.md) and the
  [Operations guide](docs/OPERATIONS.md).

## Operator documentation

- Setup: [Setup guide](docs/mendicant/setup.md),
  [Configuration](docs/mendicant/configuration.md),
  [HTTPS reverse proxy](docs/mendicant/https-reverse-proxy.md)
- Engagements: [Operator engagement guide](docs/ENGAGEMENT_GUIDE.md),
  [Oversight workspace](docs/mendicant/oversight-workspace.md),
  [Assessments, concurrency, and skills](docs/ASSESSMENTS_AND_SKILLS.md)
- Models: [Inference protocols and profiles](docs/INFERENCE_PROTOCOLS.md)
- Maintenance: [Operations guide](docs/OPERATIONS.md),
  [Backup and recovery](docs/mendicant/backup.md),
  [Troubleshooting](docs/mendicant/troubleshooting.md)
- Security and data: [Threat model and boundaries](docs/SECURITY.md),
  [Authorization](docs/mendicant/authorization.md),
  [Data handling](docs/mendicant/data-handling.md),
  [Security policy](SECURITY.md)
- Limits: [Known limitations](docs/mendicant/known-limitations.md)

## Exporting legacy TUI JSON data (manual, read-only)

Older TUI versions stored `credentials.json`, `settings.json`, and session
JSON files. The current server never reads them. To archive an exported,
redacted copy using the stdlib-only script kept in `scripts/`:

```bash
python3 scripts/export_legacy_json.py \
  --config-dir ~/.config/mendicant \
  --data-dir ~/.local/share/mendicant \
  --out ~/mendicant-legacy-export
```

`--include-secrets` writes unredacted secrets only into `archive.json` (mode
`0600`). `archive.md` is always redacted. Exported data is not imported into
SQL engagements automatically.

## Supported environments and security notes

- Linux or macOS, Python 3.12 to 3.13, SQLite 3.35+ (WAL mode). Sandboxed
  production execution runs on Linux Docker Compose.
- This repository is trimmed to operator deployment and runtime files. Test
  suites, CI workflows, contributor docs, and maintainer release scripts are
  not included.
- Report vulnerabilities privately via GitHub Security Advisories (see
  [SECURITY.md](SECURITY.md)). Never post credentials, engagement scopes, or
  assessment data in public issues.

## Credits and license

Licensed under `AGPL-3.0-only` with upstream MIT portions by ARCANGEL0 and
contributors. See [LICENSE](LICENSE) and [NOTICE.md](NOTICE.md). Companion
artwork credits are listed in `mendicant/pets/catalog.py`.
