# M6 migration compatibility and release verification summary

## Scope and baseline

- Baseline package: `Mendicant-M5-R2` (commit `0b4fb4445df30b02e6fba2579cf365627cde2bf9`).
- Target package: `Mendicant-M6-R1`, version `0.2.0a1`, SQLite only.
- Clean-build beta validation commit: `6d63005b7d444848c3e0684a355c7a9aaa8aa3f3`. Final documentation commit and package commit are recorded in `RELEASE_INFO.json`.
- Alembic head: `0010_execution_readiness`. `0001_sqlite_baseline` is frozen.
- OpenAPI snapshot: 153 paths, 186 operations. OpenAPI snapshot and `web/src/api/schema.d.ts` are synchronized; regeneration produced no diff.

## Why no additional migration was added

The schema requirements for the lifecycle, participant workspace, and execution-readiness work are already present in committed migrations:

- `0008_draft_start_boundary`: nullable `started_at`, draft creation separated from execution start.
- `0009_participant_routing`: worker `incarnation_id`, oversight participant columns, `retest_links.participant_incarnation_id`, and `participant_directives` with indexes and FK cascades.
- `0010_execution_readiness`: execution `timed_out`, `diagnostics_json`, `artifact_provenance_json`, and retrieval provenance fields.

M6 adds compatibility tests, UI provenance consistency, documentation corrections, and test/runbook coverage. Adding another schema migration would be redundant.

## Compatibility behavior verified

- Upgrading a populated `0007_oversight_workspace` database through the real `upgrade_database` startup path creates an online pre-migration snapshot, migrates to `0010`, preserves engagements, worker runtimes, oversight content, main-agent chat, retest links, and tool execution history, and backfills distinct worker incarnations and retest participant linkage.
- Generic `main_agent` and unmatched legacy oversight rows keep NULL participant fields. Orphan retest links are not guessed.
- `timed_out` backfill and new `0010` defaults are correct, required indexes exist, duplicate operator-message directives are rejected, directive deletion cascades with message deletion, and `check_database_drift` passes.
- Downgrade to `0007` removes all `0008` through `0010` structures and restores `started_at` non-null behavior; re-upgrade and `alembic check` pass. This is a schema roundtrip test, not the recommended production rollback.
- Pre-migration snapshot remains at the original schema and original rows.
- Production rollback guidance uses a verified SQLite backup snapshot restored into a fresh file, preserving the failed DB, then runs integrity and `alembic_version` checks. Downgrade cannot recover original historical timestamps that `0008.downgrade()` fills from `created_at`.
- Legacy single-active admission, Save-only draft creation (including SSE, participant messaging, and acknowledged `auto` mode change), Start-gated execution, tool-free chat history, lifecycle-aware directives, redaction, and no raw artifact downloads from the oversight inspector remain intact.
- Retrieval outcome and source execution outcome are presented separately in oversight rail, inspector, chat, activity monitor, and telemetry. All six source outcomes (`success`, `error`, `timeout`, `blocked`, `rejected`, `interrupted`) are covered.

## Exact local verification results

All local Python commands used `/tmp/mendicant-live-venv` (Python 3.12.12, locked dev requirements, editable Mendicant install, `mitmproxy==12.3.2`) unless stated otherwise.

| Gate | Observed result |
|---|---|
| Official `scripts/ci_local.sh` fast tier | PASS, exit 0. Migration 0001 through head and drift check passed with 49 base tables and `integrity_check=ok`; OpenAPI snapshot passed; Ruff passed; full backend `tests/` **528 passed in 406.14s**, JUnit zero-skip check passed; frontend `npm ci`, ESLint, typecheck and OpenAPI sync, Vitest **115 passed in 18 files**, production Vite build, and `npm audit --omit=dev` (**0 vulnerabilities**) all passed. |
| `npm ci` advisory output | npm reported **28 audit findings (20 moderate, 8 high)** for the full development dependency installation. Production dependency audit remained **0 vulnerabilities**. These findings are recorded, not hidden. |
| L6 cross-browser Playwright | **21 expected, 0 unexpected, 0 skipped, 0 flaky**: setup, Chromium full gates and Live oversight, Chromium smoke, Firefox smoke, WebKit smoke. JSON: `/tmp/m6-l6-final/results/playwright-results.json`. |
| Lighthouse accessibility script | **PASS**, score **100** on all 7 pages (`login`, `dashboard`, `tasks`, `findings`, `approvals`, `llm-settings`, `chat`), threshold `>=90`. JSON: `/tmp/m6-lh/lighthouse.json`. |
| Graph performance inside L6 | Passed 2,050-node fixture check; observed 50ms main-thread long task against the 200ms budget. |
| `validate_beta.py` | **PASS** on clean committed tree `6d63005b7d444848c3e0684a355c7a9aaa8aa3f3`: wheel built from `git archive HEAD`, isolated install, all 4 CLI smoke checks passed. Acceptance: evidence integrity **8 passed**, authorization boundary **6 passed**, lifecycle integrity **4 passed**, diagnostics **3 passed**; total **21 passed, 0 failed, 0 errors, 0 skipped**. Final doc/metadata commit is also run before packaging. |
| Focused migration module | `tests/test_alembic_m0_schema.py`: **11 passed**. |
| Save-only hard guards | Focused test with mocked model/engine/sandbox/Start/Resume failure guards and finite SSE: **passed**. |
| L4 static tests and L4 collection | Static L4/Docker/execution-readiness tests: **23 passed** in focused run. `tests_l4/` collection: **12 tests collected**, no import errors. |
| Independent code review | PASS after fixes to L4 rootfs/CapAdd inspection, API-response secret scan, and external L6 JSON validation runbook. |

## External Docker gates: NOT RUN

Docker is not installed or available in this environment. The following were **NOT RUN** and are not counted as passes:

- L4 real-Docker containment and the 2 new `test_l4_05` tests (12 L4 tests total).
- `scripts/ci_local.sh --with-docker` and the Docker portion of `scripts/ci_local.sh --full`.
- Live deployment smoke with production sandbox execution.
- Actual running application, sandbox, and proxy image IDs/digests from a deployed host. `REVIEW_BUILD_INFO.json` and `RELEASE_INFO.json` explicitly record these as NOT RUN rather than reusing older M2/M4 digests.
- Beta tag/release script. Only milestone package build and `validate_beta.py` validation are run.

Runbook and test additions prepare external verification for a Docker-capable operator. Earlier M2/M4 L4 results (10 tests at that time) do not prove the current 12-test L4 suite.

## Exact changed files relative to M5-R2

Total: **31 files** (all changes since `0b4fb4445df30b02e6fba2579cf365627cde2bf9`).

### Migration, release, and compatibility records

- `CHANGELOG.md`
- `OVERSIGHT.md`
- `README.md`
- `REVIEW_BUILD_INFO.json`
- `docs/ASSESSMENTS_AND_SKILLS.md`
- `docs/ENGAGEMENT_GUIDE.md`
- `docs/OPERATIONS.md`
- `docs/SECURITY.md`
- `docs/mendicant/agent-deploy-runbook.md`
- `docs/mendicant/beta-validation.md`
- `docs/mendicant/changelog.md`
- `docs/mendicant/compatibility-m6.md`
- `docs/mendicant/configuration.md`
- `docs/mendicant/data-handling.md`
- `docs/mendicant/known-limitations.md`
- `docs/mendicant/m2-local-testing.md`
- `docs/mendicant/oversight-workspace.md`
- `docs/mendicant/releasing.md`
- `docs/mendicant/troubleshooting.md`

### Backend tests

- `tests/test_alembic_m0_schema.py`
- `tests/test_assessment_concurrency_and_scoping.py`
- `tests_l4/test_l4_05_tool_readiness.py`

### Frontend and browser tests

- `web/src/components/ActivityMonitor.test.tsx`
- `web/src/components/oversight/ActivityInspector.test.tsx`
- `web/src/components/oversight/ActivityInspector.tsx`
- `web/src/components/oversight/ActivityTimeline.test.tsx`
- `web/src/components/oversight/ActivityTimeline.tsx`
- `web/src/components/oversight/OversightWorkspace.test.tsx`
- `web/src/pages/ChatRelocation.test.tsx`
- `web/src/pages/TelemetryPages.test.tsx`
- `web/tests/e2e/oversight.spec.ts`
