# Changelog and release notes

This is the active release-note companion for `scripts/release/release.py`. The full maintained change history lives in root `CHANGELOG.md`. Mendicant `0.2.0a1` is **SQLite-only**. Nothing in this file authorizes publication or deployment, which requires explicit maintainer approval and environment-specific gates.

## Mendicant-M6-R1: Compatibility and release

- Lifecycle compatibility: wizard creation is save-only and returns a draft with null `started_at`. Explicit Start and Resume retain lifecycle, single-active admission, state-version, approval, scope, and preflight boundaries. Reads, SSE, participant selection, autonomy changes, and conversations do not start execution.
- Participant compatibility: durable participant conversations and incarnation-aware worker directives coexist with preserved `main_agent` chat history and read-only retest transcripts. Legacy retest chat rows carry explicit retester participant metadata after migration, while unmatched or non-retest rows keep null participant fields and their existing routing semantics.
- Live interface: Live opens in the central coordinator or first participant conversation. Participant switching preserves server history and local drafts. Activity inspection is available from the right rail and compact in-chat indicators. Execution previews use secret redaction and cross-assessment detail checks.
- Execution provenance: `0010_execution_readiness` separates retrieval success from source outcomes. Oversight rail and inspector, chat, activity monitor, and telemetry surfaces present retrieval and source statuses independently for success, error, timeout, blocked, rejected, and interrupted outcomes.
- Graph compatibility: Attack graph is available in Live and assessment detail, `?tab=graph` remains supported, and the existing SQLite graph store and 2,000-node server cap are unchanged.
- OpenAPI and types: `openapi.json` and `web/src/api/schema.d.ts` are generated from the current app and verified in sync. No additional schema migration is required by Phase 5 or the Live UI changes.

### Migration notes (fresh installs and upgrades)

The Alembic head is `0010_execution_readiness`, with a linear chain:

- `0001_sqlite_baseline` is frozen and uses its own frozen baseline metadata, never live `Base.metadata.create_all`.
- `0007_oversight_workspace` creates durable oversight conversations and messages.
- `0008_draft_start_boundary` makes `engagements.started_at` nullable, removes its creation-time default, and clears only existing draft timestamps.
- `0009_participant_routing` adds worker incarnation IDs, chat participant metadata, and `worker_directives`. It assigns distinct incarnation UUIDs to existing runtime rows and backfills matched retest chat rows from `finding_retests`.
- `0010_execution_readiness` adds `exit_code`, `timed_out`, `diagnostics_json`, `retrieval_status`, and `source_tool_execution_id` with the named self-referencing foreign key and index. Existing timeout rows receive `timed_out = 1`; other rows default to `0`.

Startup upgrade behavior for existing SQLite databases:

1. Stop or pause and back up active work using the supported backup procedure. Do not unpack a new version over a live server without stopping it first.
2. Verify free space and SQLite `integrity_check` status. On startup with pending migrations, `upgrade_database()` writes an online snapshot to `backups/pre-migrate-<from>-to-head-<UTC>.db` and verifies that backup before DDL.
3. Start the single Uvicorn process. Alembic applies only the pending chain through `0010_execution_readiness`; `0001` remains untouched.
4. Verify `GET /api/ready`, the current Alembic revision, `alembic check`, and `PRAGMA foreign_key_check`. Confirm legacy main-agent chat and retest transcripts still open in their proper read/write modes.

Fresh installations create an empty SQLite file and apply the same chain from `0001` to `0010`. SQLite is the only authoritative database format.

### Rollback guidance

Production rollback is **backup-based**, not an in-place Alembic downgrade:

1. Stop the application container or single Uvicorn process. Confirm no worker or proxy process is writing to the database.
2. Preserve the failed current database and logs for diagnosis. Restore the pre-upgrade snapshot created before migration or a newer verified manual backup using `restore.sh` or `scripts/offline_backup_restore.py`.
3. Re-pin the previous application package, image tag, and image digest. Keep `.env` and `MENDICANT_SECRET_KEY` consistent with the backup so encrypted profile secrets remain decryptable.
4. Start the previous version, verify `/api/ready`, log in, and confirm tasks, conversations, retests, graph records, and evidence links load. Restore matching artifact and proxy CA backups when the rollback point requires them.

Alembic downgrades are supported only in isolated migration tests to verify chain integrity. `0008.downgrade()` repopulates null `started_at` values from `created_at`, so a later re-upgrade cannot recover whether a non-draft row's original timestamp was already null. Never use that roundtrip as production rollback.

## Mendicant-M5: Graph evidence and Live chat workspace

- Graph evidence uses the existing SQLite exploration and asset stores with explicit loading, error, empty, filtered, disconnected, truncated, paused, and historical states. Intent evidence links are assessment-scoped and redacted.
- Live centralizes durable participant conversations and keeps graph access, lifecycle controls, readiness, approvals, and secondary operations panels available without changing assessment execution by implication.
