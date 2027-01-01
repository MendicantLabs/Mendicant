# Backup, restore, and migration safety (M2, SQLite WAL)

Mendicant is **SQLite-only** (SQLAlchemy `aiosqlite`, WAL mode). One SQLite file is
the system of record for all engagements, tasks, graphs, findings, approvals,
chat history, LLM call records, and `traffic_interactions`. Evidence blobs larger
than the in-DB threshold are stored as files under `<data_dir>/artifacts/`
(default `/data/artifacts` in Docker Compose) with SHA-256 digests recorded in the
`artifacts` table.

## What a Mendicant backup contains

Every backup archive (`mendicant-backup-<UTC>-<6hex>.zip`) contains:

- `mendicant.db`: a consistent snapshot produced via SQLite's online `.backup()`
  API (safe under WAL while the server is running).
- `manifest.json`: version metadata plus a `files` map with `{sha256, size_bytes}`
  for `mendicant.db` and **every evidence blob** under `artifacts/`.
- `SHA256SUMS`: checksums of `mendicant.db`, `manifest.json`, and all artifacts.
- `artifacts/...`: the evidence blob files themselves.

The MITM CA **private key** (`mitmproxy-ca.pem` in the `proxy-data` volume) is
**never** included in standard backups and never mounted into `app` or sandboxes.
If you must back up the CA private key for a specific compliance policy, copy
`/data/proxy/mitmproxy-ca.pem` offline from the `proxy` container with `0600`
permissions and store it separately. Without the CA key, restoring a backup on a
fresh stack simply generates a new CA and requires re-importing the public CA
certificate into tools that pinned the old one.

## Online backup (server running)

- **HTTP API:** `POST /api/system/backup` (authenticated admin, CSRF header) writes
  into `<data_dir>/backups/`. List with `GET /api/backups`, download with
  `GET /api/backups/{filename}/download`.
- **Host-side snapshot (Compose or bare file):**
  `scripts/offline_backup_restore.py backup --db /path/to/mendicant.db
  --out-dir ./backups` snapshots the SQLite file directly (no root on host
  needed); for Compose, point `--db` at the data volume's DB path and
  `--artifacts-dir` at the artifacts volume path.

## Verified restore

Mendicant verifies **before** touching the live database and **again after**
restoring. Verification covers:

1. Archive member safety (rejects absolute paths, `..` traversal, backslashes,
   NUL bytes, duplicate names).
2. SHA-256 digests and byte sizes in `manifest.json` for every member, plus
   `SHA256SUMS` cross-checks.
3. SQLite `PRAGMA integrity_check == 'ok'` and `PRAGMA foreign_key_check` empty on
   the staged database before swapping anything.
4. Post-restore write of every artifact blob is re-hashed on disk after writing.

Before overwriting, Mendicant automatically writes a **pre-restore safety backup**
of the current database and artifacts into `<data_dir>/backups/`.

### Online API restore

`POST /api/system/restore` with JSON body:

```json
{"filename": "mendicant-backup-20261228T120000Z-a1b2c3.zip", "confirm": true}
```

- `confirm: true` is mandatory (else 400 `restore_confirmation_required`).
- Refuses with **409 `active_tasks_running`** while any task is `running`,
  `starting`, or `pausing`. Stop tasks first.
- Archive must reside in `<data_dir>/backups/` (download via
  `GET /api/backups/{filename}/download`, or place it in the named volume).

### Offline restore (Compose or bare file)

`scripts/offline_backup_restore.py restore --db PATH --archive FILE.zip`
(stdlib-only; the server must be stopped):

1. Takes a non-blocking `flock` on `<db_dir>/.mendicant.lock` and **refuses if
   a live server holds the lock** — for Compose, `docker compose stop app`
   first to release it.
2. Verifies the archive (member safety, `manifest.json` + `SHA256SUMS` digests,
   `PRAGMA integrity_check`, foreign-key check) before swapping anything.
3. Restores the verified DB and artifact blobs and writes its own pre-restore
   backup (`--backups-dir` to relocate it).
4. For Compose, copy the archive into the `mendicant-data` volume and run the
   script in a one-shot container (`docker compose run --rm app python
   scripts/offline_backup_restore.py restore --db <db-path> --archive
   <archive-path>`), then `docker compose up -d app`. `mendicant serve` runs
   Alembic `upgrade_database` to head **before binding the port**, then
   `/api/ready` health gate runs.

## Automatic pre-migration snapshots

`mendicant serve` (and container startup) calls `mendicant.db.migrate.upgrade_database`
before binding. Existing non-fresh databases are snapshotted via SQLite's online
backup API into `<db_dir>/backups/pre-migrate-*.db` after free-disk and integrity
checks; backup integrity is verified before DDL runs, and `foreign_key_check` is
enforced after upgrade. Alembic linear chain at M2:
`0001_sqlite_baseline -> 0002_platform_core -> 0003_m1_runtime -> 0004_m2_platform`
(`0004_m2_platform` adds `engagements.proxy_port` plus a partial unique index).

## Recovery after container/host crash

- A SIGKILLed `app` container restarted with `restart: unless-stopped` (or by Docker
  Compose) runs `recover_platform_state` on startup: in-flight intents/tasks/chat
  runs become `interrupted` / `process_restarted` and are **never replayed
  automatically**.
- `TaskManager.aclose()` marks running engagements `interrupted` with
  `status_reason='server_shutdown'` on clean shutdown too.
- Sandbox orphan reconciliation (`sandbox-manager` plus app's 60s reconcile loop)
  removes containers for unknown or terminal tasks of this install's
  `instance_id`, and **stops and keeps** sandboxes of `interrupted` tasks until you
  resume or delete the task. Workspaces are named volumes `mendicant-ws-<task_id>`
  and survive container replacement unless explicitly deleted with
  `keep_volume=false` (or `DELETE /api/tasks/{id}` data deletion).
