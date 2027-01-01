# Troubleshooting

Current Mendicant is **SQLite-only** and served by a single FastAPI/Uvicorn process. The retired Textual TUI and PostgreSQL runtime are not part of supported troubleshooting paths.

## SQLite database is unreachable or permissions fail

1. Confirm the process uses the expected file and only one Mendicant backend process holds it:
   ```sh
   mendicant admin --db /path/to/mendicant.db status --json
   ```
2. Check directory and file ownership and modes. The server needs write access to the database directory for SQLite WAL and `-shm` files, pre-migration backups, and lock files.
3. Inspect `/api/ready` and redacted server logs. Do not delete `.db-wal` or `.db-shm` while any process has the database open.
4. Confirm the URL is SQLite. PostgreSQL URLs are rejected by startup validation.

## Migrations pending or schema drift after an upgrade

Run read-only checks first:
```sh
mendicant admin --db /path/to/mendicant.db check-migrations --json
```

Startup applies pending Alembic migrations automatically after creating a pre-migration snapshot when a versioned non-empty database is behind head. You can apply them explicitly with:
```sh
mendicant admin --db /path/to/mendicant.db upgrade --json
```

Never edit `alembic_version` by hand or point `0001_sqlite_baseline` at live model metadata. If upgrade fails, leave the service stopped, preserve logs and the failed database for diagnosis, and restore the verified pre-migration or manual backup rather than attempting a partial downgrade in production.

## Draft creation, chat, or reads appear to start work

Creation and reads are expected to be passive:

- Plain Create must leave the task in `draft` with `started_at = null` and zero goals, intents, worker runtimes, and tool executions.
- Opening Live, selecting a participant, sending oversight messages, checking passive readiness, or connecting to `/api/events` must not call Start or Resume.
- Explicit Start and Resume run preflight before creating goals or model calls.

Inspect `/api/tasks/{task_id}`, `/api/tasks/{task_id}/oversight`, and browser network logs for unexpected `/start` or `/resume` requests. Preserve the request trace and revision before reporting.

## Tool or schema is not advertised or bash is refused

- Use **Live -> Execution controls & readiness -> Check execution readiness** or `POST /api/tasks/{task_id}/execution/readiness` explicitly. Passive readiness GETs do not provision sandboxes or probe binaries.
- Compare the report's executor type, image/digest, manifest, and tool readiness with the schemas offered to the model. Unknown images and unavailable binaries fail closed.
- Production bash never falls back to host execution. `--dev-local-executor` is for isolated local development and loopback fixtures only; it is not a production fix.

## Retrieval says success but the original tool failed

Retrieval status and source execution outcome are separate. Check `retrieval_status` alongside `source_exit_status`, `source_exit_code`, `source_timed_out`, and `source_blocked_by_scope` in the inspector, activity feed, chat summary, or telemetry detail. A `read_artifact` success means the original bytes were read and does not turn an earlier error, timeout, blocked, rejected, or interrupted execution into success.

## Test suite fails or skips

Release and CI gates allow zero skipped tests. Do not use environment flags to bypass PTY, Docker, proxy, or browser tests. Install the locked development dependencies, `mitmproxy`, and the required Playwright browsers on an equipped host, then run:
```sh
MENDICANT_PYTHON=/path/to/python sh scripts/ci_local.sh
```

The fast tier does not include real-Docker L4, the full L6 browser matrix, or Lighthouse. On a Docker-capable host run `scripts/ci_local.sh --full` for the combined release tier. Report unavailable external tiers as NOT RUN, never as passed.

## Diagnosing a redacted support bundle

```sh
mendicant admin --db /path/to/mendicant.db export-diagnostics /tmp/mendicant-bundle.json --json
```

Review the bundle manually before sharing it. It is designed to redact credentials and exclude raw evidence by default, but bespoke data formats can still contain client-sensitive values.

## Verbose logging

Start with `MENDICANT_LOG_LEVEL=DEBUG` or pass the corresponding log-level option to `mendicant serve`. Keep debug logs local unless reviewed and redacted; they can contain operational metadata even when secrets are filtered.

## pipx installation issues

Current wheels include `mendicant/version.txt`, Alembic configuration, and migration files. Use Python 3.12 or newer and reinstall from the verified wheel:
```sh
pipx install --force ./mendicant-0.2.0a1-py3-none-any.whl
```

If pipx itself is broken after a system Python upgrade, repair pipx with your platform package manager first, then run `pipx ensurepath`. SQLite is the only database engine, so no embedded PostgreSQL binary is downloaded or compiled.
