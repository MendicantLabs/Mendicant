# Setup

> **Historical pre-M0 document.** Parts of this page still describe the retired pre-M0 PostgreSQL/Textual baseline and are kept for history. Current M2 reality is **SQLite WAL only** (`mendicant serve` or Docker Compose on SQLite at `/data/mendicant.db`); see [README.md](../../README.md) and [M2 local testing runbook](m2-local-testing.md).

## Supported platforms

- Linux or macOS. M0 is a headless API server and no PTY terminal UI is
  required.
- Python 3.12 through 3.13 (validated locally on Python 3.12).
- SQLite 3.35+ with FTS5 (bundled in standard CPython builds on Linux, macOS, and Windows). No external database server is needed.

## Install

Requires Python 3.12 or newer. Recommended: **pipx** (isolated environment, `mendicant` shim in `~/.local/bin`):

```
pipx install .                                   # from an unpacked checkout
# or from a prebuilt wheel:
pipx install mendicant-0.2.0a1-py3-none-any.whl
pipx ensurepath
```

Or run `./install-pipx.sh` from the unpacked checkout to install via pipx
and print the verification steps. Unpacked zips do not need `.git` for
`pipx install .`. To reinstall from a newer wheel, use `pipx install --force
<wheel>`.

Reproducible hash-locked install into a fresh Python 3.12 venv:

```
python3.12 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.lock
.venv/bin/pip install --no-deps .
```

For development, `pip install -e ".[dev]"` works as well (or use
`requirements-dev.lock` for hash-locked dev dependencies). All of these install
both the `mendicant` console entry point and the `mendicant` Python package
(`import mendicant`, `python -m mendicant`).

## Startup commands (M0)

The Textual operator console and `--legacy` companion chat were removed in
`0.2.0a1`. `mendicant` now starts the FastAPI server:

```
mendicant serve --help
mendicant serve                      # default: http://127.0.0.1:8787
mendicant                            # no subcommand defaults to serve
mendicant serve --fixture            # fixture DB on 127.0.0.1:8787
```

`mendicant serve` options:

- `--host`: bind address (default `MENDICANT_HOST` or `127.0.0.1`). Binding a
  non-loopback address is refused unless `--allow-remote-bind` is also passed.
- `--port`: port `1..65535` (default `MENDICANT_PORT` or `8787`).
- `--db`: SQLite file path or `sqlite+aiosqlite://` URL (overrides
  `MENDICANT_DATABASE_URL` and `MENDICANT_DB`).
- `--fixture`: uses `MENDICANT_FIXTURE_DB` or `<default_data_dir>/fixture.db`
  when `--db` is not given, labels fixture mode in logs and `/api/ready`, and
  never starts legacy fleet or MCP processes.
- `--log-level`: default `MENDICANT_LOG_LEVEL` or `INFO`.
- `--allow-remote-bind`: explicit opt-in for non-loopback binds (prints a
  security warning).

Verify from any working directory once the server is running:

```
curl -s http://127.0.0.1:8787/api/health
curl -s http://127.0.0.1:8787/api/ready
```

`/api/health` reports process liveness. `/api/ready` verifies real SQLite
connectivity and Alembic migration state, and reports `setup_required` (True
while no admin user is provisioned, or on schemas before `admin_users` exists).
OpenAPI JSON is at `/api/openapi.json` and Swagger UI at `/api/docs`. The React
browser GUI arrives in M3.

Single-process rules at startup:

- `WEB_CONCURRENCY` and `UVICORN_WORKERS` must be unset or `1`, else startup
  exits with code 2. Uvicorn always runs `workers=1`.
- An exclusive non-blocking `flock` is taken on `<db_dir>/.mendicant.lock`
  (mode `0600`) before migrations and held until shutdown. A second `serve`
  against the same database directory exits with code 2.

## Real engagement database (SQLite file)

Pass a SQLite file path (or a `sqlite+aiosqlite://` URL) with `--db` or
`MENDICANT_DATABASE_URL` / `MENDICANT_DB`. Parent directories are created
automatically, the file is created with `0600` permissions, and Alembic
migrations run automatically at startup before Uvicorn binds:

```
mkdir -p ~/assessments
mendicant serve --db ~/assessments/client-1.db
mendicant admin check-migrations --db ~/assessments/client-1.db
mendicant admin status --db ~/assessments/client-1.db --json
```

`--db` must point to SQLite (paths or `sqlite://` / `sqlite+aiosqlite://` URLs).
PostgreSQL DSNs are rejected with exit code 2.

## Administrative CLI

```
mendicant admin setup-fixture --json
mendicant admin status --fixture --json
mendicant --fixture admin check-migrations --json
mendicant admin validate-config ./candidate.json
mendicant admin export-diagnostics ./bundle.json
```

## Legacy JSON files and API keys

Mendicant never reads or writes `credentials.json`, the JSON preference store
(`settings.json`), or `sessions/*.json` at startup or during runs. API keys
for models live in SQL `llm_profiles` (managed via SQL or environment
profiles) with keys supplied through environment variables; they do not live
in `~/.config/mendicant/credentials.json`. `ConfigManager` (`MENDICANT_CONFIG`, default `~/.config/mendicant/config.json`)
is retained only for offline `mendicant admin validate-config` and config document
helpers, using `api_key_env` (an environment variable NAME, never a raw key).

To archive old TUI JSON files manually, run the read-only exporter (stdlib
only, never imported or run by the server):

```
python3 scripts/export_legacy_json.py \
  --config-dir ~/.config/mendicant \
  --data-dir ~/.local/share/mendicant \
  --out ~/mendicant-legacy-export
```

It writes redacted `archive.json`, always-redacted `archive.md`, and
`manifest.json` with source SHA256 digests, leaving source files unchanged.
`--include-secrets` includes secrets in JSON only (0600 files plus stderr
warning); `archive.md` is always redacted. The exporter does not import data
into SQL.

## Verifying the install

```
python3 -m pytest tests/ -q -ra
```

Expected: all tests pass with zero skips on SQLite WAL (including two-graph,
packaging, real Uvicorn subprocess, and legacy exporter tests). A green suite
is a milestone gate, not a production-readiness claim (see
[known-limitations.md](known-limitations.md)).

## SQLite operational notes

- SQLite WAL mode allows concurrent readers (for example `mendicant admin
  status --fixture`) alongside short server writes, but only one server
  process may hold the database lock at a time.
- Stop the server with Ctrl-C (SIGINT) or SIGTERM. Both shut down cleanly with
  exit code 0 and release the lock file descriptor.
