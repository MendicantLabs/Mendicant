# Known limitations

Mendicant `0.2.0a1` is pre-1.0 software. Passing automated tests do not
establish production readiness or universal security.

## Release status

- **Current scope:** Mendicant includes the React GUI, save-only creation,
  central Live participant workspace, worker directives, execution readiness,
  provenance-aware retrieval, and graph evidence. It serves 153 OpenAPI paths
  and uses Alembic head `0010_execution_readiness`.
- **Verify Docker sandbox containment on your deployment host.** Per-task
  sandboxes, proxy MITM, and non-root/read-only enforcement depend on your
  Docker Engine and Compose versions. Run a fixture or lab engagement first
  after deploying on a new host before assessing authorized targets.
- **API and schema are still evolving.** Endpoints, configuration format,
  and schema may change without a deprecation window between pre-1.0
  releases.
- **Validation is fixture-based.** No production deployment history exists,
  and Mendicant must not be deployed as an unattended or safety-critical
  component.

## TUI removal and legacy data

- **Textual TUI and `--legacy` are gone.** `mendicant` starts `serve`; passing
  `--legacy` fails with exit code 2. The old console slash commands and
  `mendicant --fixture` terminal chat no longer exist (`mendicant serve
  --fixture` is the supported fixture startup).
- **Legacy JSON stores are not imported automatically.** Old
  `credentials.json`, `settings.json`, and `sessions/*.json` files are never
  read or migrated by the server. Use `scripts/export_legacy_json.py`
  manually to produce a redacted Markdown/JSON archive. Exported legacy
  sessions are not imported into SQL engagements, and pattern-based redaction
  cannot guarantee removal of every novel secret format.
- **API keys are not stored in `credentials.json`.** LLM credentials live in
  SQL `llm_profiles` (managed via the API; `POST /api/settings/llm/apply`
  hot-reloads the pool) or environment variable names via `api_key_env`.
  API responses never return plaintext LLM/MCP secrets after creation, and
  logs never record API keys, setup tokens, session tokens, or
  `Authorization` headers.

## Security-relevant

- **Redaction is pattern-based and English-centric.** Novel secret formats
  evade it; diagnostics, logs, and exporter previews can only be as safe as
  the patterns. Even with `--include-secrets`, `archive.md` is redacted, but
  you should still review any exported archive before sharing.
- **Quarantine and trust labels are enforced in M1.** Quarantined custom
  tools are hidden from the catalog and blocked at invoke time (including
  bare-name/`custom__` alias canonicalization and Armory `-`/`_` variants).
  This is enforcement at the tool gate, not a sandbox boundary.
- **Bare-metal execution requires explicit development opt-in.** Outside Compose,
  `mendicant serve --dev-local-executor` runs tools directly on the host with no
  containment (default OFF). Production execution requires `SandboxOrchestrator`
  and readiness-gated per-task containers and never falls back to host execution.
  Only the Docker Compose stack provides `sandbox-manager` per-task containers.
  Never enable `--dev-local-executor` in Compose or production.
- **`bridge_egress` is not network containment.** `bridge_egress` (default)
  gives sandboxes NAT egress so raw SYN scans work; raw sockets from `bash`
  can reach outside engagement scope unless obfuscated-free strings are caught
  by the policy gate. UI/API labels say so explicitly. Use `proxy_only` for
  network-enforced isolation (no external route, all traffic through scoped MITM).
- **MITM CA and TLS caveats.** CA private keys stay in `proxy-data` (`0600`),
  are never mounted into `app` or sandboxes, and are not included in default
  backups. If you restore without the old CA key, a new CA is generated and
  operator tools must trust the new public cert. `MENDICANT_PROXY_SSL_INSECURE=1`
  disables upstream TLS verification for self-signed lab targets only; never
  enable it in production (the L4 suite enables it solely in its isolated test
  env file).
- **Proxy spool has bounded buffers.** Batches are flushed on a timer (default
  2s) or when 200 flows / 3 MiB accumulate. A SIGKILL of the `proxy` container
  itself can lose flows still in the in-memory queue between flushes. When
  ingest is down, disk spool is capped (default 2 GiB); exceeding the cap drops
  OLDEST batches and increments `dropped_flows` (visible in `GET /api/proxy/status`),
  never dropping silently. Body payloads > 2 MiB are truncated to match app
  ingest per-body limits and flagged `truncated=true`; static media bodies are
  skipped by default (counters tracked).
- **Exec cancel kills exec leader PID.** Sidecar exec cancel kills the
  `docker exec` leader PID inside the sandbox; orphaned detached grandchildren
  inside a sandbox are cleaned up on container stop (`stop`/pause/delete).
- **Approval UX and policy audit durability are incomplete for v1.** Durable
  approval rows with events and audit records exist in SQL; an operator who
  rubber-stamps approvals defeats the gate.
- **Non-loopback bind is an explicit opt-in.** Compose defaults
  `MENDICANT_BIND_HOST` to `127.0.0.1`; setting a host IPv4 or `0.0.0.0` explicitly
  publishes the API on that interface. Direct IP-literal sign-in is supported for
  non-loopback binds; DNS names require `MENDICANT_PUBLIC_ORIGIN`. Set
  `MENDICANT_FORWARDED_ALLOW_IPS` only for trusted reverse proxies and protect
  non-loopback deployments with firewall rules and TLS. Do not expose Mendicant to untrusted networks.
- **Internal ingest firewall fails closed.** `/internal/*` routes require
  `MENDICANT_INTERNAL_TOKEN`; without it they return 503. The traffic ingest
  path additionally checks the raw-socket peer against
  `MENDICANT_INGEST_PEER_IPS`.

## Platform and packaging

- **Python 3.12+ only.** Python 3.10 and 3.11 are no longer supported.
  Validated locally on Linux x86_64 with Python 3.12.12 and 3.13.18 (M1: 327
  passed, 0 skipped on each) and SQLite WAL; macOS is supported in metadata
  but not observed in this local validation run.
- **Hash-locked runtime installs are Python 3.12/Linux oriented.**
  `requirements.lock` contains SHA-256 hashes for Python 3.12 wheels. On other
  platforms or Python versions, cross-platform wheels may differ. Docker
  builds use the pinned Linux base images and lockfile directly.
- **svglib (LGPL-3.0-or-later)** ships transitively via `xhtml2pdf` as an
  unmodified library (license recorded in `NOTICE.md`).

## Operational

- **Single-process constraint is mandatory.** `serve` enforces `workers=1`,
  rejects multi-worker environment variables, and holds `.mendicant.lock` for
  the database directory. Horizontal scaling or multiple replicas over the
  same SQLite file is intentionally unsupported.
- **Usage ceilings are process-wide** in the headless pool configuration, not
  per-profile.
- **Host metrics are optional** (psutil); when unavailable diagnostic bundles
  report `available: false` rather than estimating.

## Verification scope in this operator package

This source tree ships runtime code, installers, and operator documentation,
not the development test suites. Automated tests and CI checks run upstream
in the full contributor repository. Operators can verify a deployment
locally via `GET /api/ready`, `mendicant admin status --json`, and an
offline snapshot with `scripts/offline_backup_restore.py backup`.
