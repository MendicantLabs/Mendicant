# Data handling

Mendicant stores authoritative application state in one **SQLite** database using SQLAlchemy async (`aiosqlite`) in WAL mode. Docker Compose uses `/data/mendicant.db`; host runs use the configured `--db`, `MENDICANT_DATABASE_URL`, or default data-directory path. PostgreSQL, `asyncpg`, and `pgserver` are not supported.

## What Mendicant stores

- Engagement scopes and budgets, lifecycle and `state_version` values, planner and worker state, and process-incarnation metadata.
- The asset and exploration graph domains, facts, findings, provenance, retraction state, and their links.
- Tool executions, redacted argument displays, outcome and timeout fields, diagnostics, retrieval/source provenance, traffic records, and evidence artifact references.
- Oversight conversations and messages, durable worker directives, legacy `main_agent` chat sessions, approval decisions, audit records, and configuration metadata.
- LLM usage and cost telemetry and profile settings. LLM profiles with API credentials are stored in SQL `llm_profiles` with secret fields encrypted using the installation secret key; plaintext credentials are not echoed by profile APIs.

## Secrets and backups

- API keys can come from environment variables or encrypted profile records. They must never be pasted into scope notes, participant prompts, or documents.
- Redaction is applied to logs, diagnostic exports, activity summaries, and execution previews. Redaction cannot recognize every bespoke secret format, so review exported artifacts before sharing them.
- Backups are SQLite online snapshots plus their associated evidence and manifests. A backup contains operational data and must be protected like the live database. Use the online backup API (`POST /api/system/backup`), the Settings console, or the offline backup tooling described in [backup.md](backup.md) rather than copying only the live `.db` file while WAL writes are active.

## Retention and deletion

Keep records only for the period required by the engagement's written authorization. Export required evidence and reports before deleting data.

- Delete an assessment through the authorized `DELETE /api/tasks/{task_id}` workflow when that is the approved disposition. Delete individual chat sessions or model profiles only through their supported APIs so audit and ownership checks apply.
- Do not delete arbitrary rows manually while the server is running. Offline administrative SQL maintenance, if explicitly required, must be performed on a stopped instance after a verified backup and followed by `PRAGMA foreign_key_check` and application read checks.
- Deleting live rows does not erase older backup archives. Apply the same retention policy to `backups/`, exports, and downloaded reports, and restore only into an isolated target when testing a recovery point.
- After deletion, verify through the GUI or the corresponding read API that the assessment is no longer listed and that unrelated assessments and evidence remain intact.

## Cross-engagement isolation

Assessment-scoped APIs filter by engagement and check membership for linked assets, conversations, artifacts, and executions. Evidence, findings, participants, and execution inspection are not shared across assessments by identifier alone. Treat any cross-assessment disclosure as a release-blocking defect.

## Fixture mode

`mendicant serve --fixture` uses a SQLite fixture database and deterministic local fixtures. It does not use an embedded PostgreSQL service. L6 and beta-validation harnesses use isolated loopback HTTP servers and mock model endpoints only.
