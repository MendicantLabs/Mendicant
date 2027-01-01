# Mendicant WAL / Disk Soak and Auto-Backup Verification (Milestone 4)

Generated: 2026-12-29T02:06:57.908098+00:00

**Observed run classification:** `shortened local soak (NOT a 24h wall-clock soak)`. Measured wall duration: **90.056 s**.

No 24h result is claimed unless the soak_mode above is the full 24h run and the wall seconds are
approximately 86,400. The operator can run a true 24h soak on any host with `scripts/soak_wal_m4.py --hours 24`.

## Observed results

- Overall automated soak + restore assertions: **PASS**
- Writers: 4 concurrent writer tasks, 5 traffic rows/tx, simulated LLM churn rows labelled `simulated: true` (no external LLM calls), plus real `create_fact` + 2 anchors + outbox row per transaction
- Committed write transactions: **6,033** (write errors: **0**); concurrent read queries: **1,710** (read errors: **0**)
- Rows written: traffic interactions **30,165**, facts **6,033**, simulated LLM churn events **6,033**
- Write transaction latency: p50 8.373 ms, p95 13.793 ms, max 123.006 ms
- WAL size: max observed **0.786 MiB** (824,032 bytes) across 182 samples, final post-checkpoint **0 bytes**; `journal_size_limit` PRAGMA = 64.0 MiB
- WAL interpretation: `wal_autocheckpoint=1000` plus passive checkpoints kept instantaneous `-wal` size well below the 64 MiB `journal_size_limit` on this workload; this run therefore verifies checkpointing and bounded WAL behavior under load but does NOT stress the 64 MiB cap ceiling itself.
- Database file size: initial 851,968 B -> final 19,275,776 B (18.383 MiB)
- Passive checkpoints run during soak: **9** (errors 0), checkpointed frames total 0
- Auto backups created during soak: **5**, each verified (zip CRC + SHA256SUMS + manifest sha256 + extracted snapshot `PRAGMA integrity_check` + `foreign_key_check`); verify failures = 0; audit rows `backup.auto_created` = 6
- Final archive restored via `scripts/offline_backup_restore.py restore_backup (stdlib offline verified restore)` into an isolated directory: restored=True, integrity=ok, standalone sqlite integrity_check=ok, FK violations=0, fact count matches snapshot manifest=True
- Preserved mid-soak hot online backup (created during live churn) restored into a separate location and passed integrity_check: **True**
- Engine-connection PRAGMAs match FR-NFR-02: **True** -> `{"journal_mode": "wal", "synchronous": 1, "foreign_keys": 1, "busy_timeout": 30000, "wal_autocheckpoint": 1000, "journal_size_limit": 67108864}`

## Auto-backup retention sweep (simulated multi-day backups, run separately from wall-clock soak)

- Simulated daily span: **45 days** (plus extra same-day backups on selected days); result: **PASS**
- Files remaining in `backups/auto/`: **9** (limit bound = daily 7 + weekly 4 = 11); distinct UTC days = 9, distinct ISO weeks = 4
- Idempotent second retention pass pruned: 0 files; manual backup sentinel in parent `backups/` preserved: True

## Reproduce

```bash
# Short local check (exact settings above)
PYTHONPATH=. python scripts/soak_wal_m4.py --duration-s 120 --out-md docs/SOAK.md --json-out docs/mendicant/wal-soak-m4.json

# Full PRD 24-hour soak on an operator host
PYTHONPATH=. python scripts/soak_wal_m4.py --hours 24 --work-dir /tmp/m4-soak-24h --out-md docs/SOAK-24H.md
```

Retention retention test note: during a single-day wall-clock soak all auto backups share one UTC date, so
the 7-daily + 4-weekly policy collapses same-day older archives down to the newest of that date. Multi-day
retention behavior is therefore verified separately by the deterministic simulated-day sweep above.
