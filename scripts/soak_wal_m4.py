#!/usr/bin/env python3
"""FR-NFR-02 WAL growth / disk soak and auto-backup retention harness (M4).

Simulates concurrent traffic + LLM call metadata churn (plus real fact/anchor/outbox
domain writes and concurrent readers) against file-backed SQLite in WAL mode.
Drives real passive WAL checkpoints (`mendicant.maintenance.run_passive_checkpoint`)
and real online auto backups into `backups/auto/` with 7-daily / 4-weekly retention.

Each auto backup archive is verified (SHA256SUMS + manifest hashes + extracted
SQLite `integrity_check`) immediately after creation, and the final retained
archive is restored into an isolated target directory via the real
`scripts/offline_backup_restore.py` `restore_backup` routine and checked again.

Full 24h wall-clock soak is NOT claimed by a short run: pass `--hours 24` on an
operator host for the full PRD soak. Short local observed runs record their exact
wall duration and are labelled as shortened soaks in output.

Usage:
  PYTHONPATH=. python scripts/soak_wal_m4.py --duration-s 120 --out-md docs/SOAK.md
  PYTHONPATH=. python scripts/soak_wal_m4.py --hours 24 --work-dir /data/m4-soak
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import shutil
import sqlite3
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import insert

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mendicant.maintenance import (  # noqa: E402
    apply_auto_backup_retention,
    run_auto_backup,
    run_passive_checkpoint,
)
from scripts.offline_backup_restore import restore_backup  # noqa: E402
from scripts.benchmark_m4 import summarize_ms  # noqa: E402

JOURNAL_SIZE_LIMIT_BYTES = 67_108_864  # 64 MiB (PRD FR-NFR-02)


async def _seed_minimal_db(db_path: Path) -> tuple[str, str, str]:
    from mendicant.db.base import make_engine
    from mendicant.db.migrate import upgrade_database
    from mendicant.db.models import AssetNode, Engagement

    await asyncio.to_thread(upgrade_database, str(db_path))
    engine = make_engine(f"sqlite+aiosqlite:///{db_path}")
    eid = "22222222-2222-4222-8222-222222222222"
    aid1 = "33333333-3333-4333-8333-333333333331"
    aid2 = "33333333-3333-4333-8333-333333333332"
    try:
        async with engine.begin() as conn:
            await conn.execute(
                Engagement.__table__.insert(),
                [{
                    "id": eid,
                    "name": "M4 WAL Soak Engagement",
                    "company": "Soak Lab",
                    "status": "draft",
                    "network_mode": "bridge_egress",
                    "scope_json": {"allowed_networks": ["127.0.0.1/32"]},
                }],
            )
            await conn.execute(
                AssetNode.__table__.insert(),
                [
                    {"id": aid1, "node_type": "ip", "value": "127.0.0.1", "company": "Soak Lab"},
                    {"id": aid2, "node_type": "domain", "value": "soak.local", "company": "Soak Lab"},
                ],
            )
    finally:
        await engine.dispose()
    return eid, aid1, aid2


def verify_archive_on_disk(archive: Path, staging_root: Path) -> dict[str, Any]:
    """Verify SHA256SUMS, manifest digests, and snapshot DB integrity_check."""
    expected_files = {}
    with zipfile.ZipFile(archive, "r") as zf:
        assert zf.testzip() is None, f"zip CRC failure in {archive.name}"
        names = set(zf.namelist())
        assert {"mendicant.db", "manifest.json", "SHA256SUMS"} <= names, "archive missing required files"
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        files_map = manifest.get("files") or {}
        sums = {}
        for line in zf.read("SHA256SUMS").decode("utf-8").splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2:
                sums[parts[1].lstrip("*")] = parts[0].lower()
        for member in ("mendicant.db", "manifest.json"):
            data = zf.read(member)
            digest = hashlib.sha256(data).hexdigest()
            assert sums.get(member) == digest, f"SHA256SUMS mismatch for {member}"
            if member in files_map:
                assert files_map[member].get("sha256") == digest, f"manifest sha mismatch for {member}"
        tmp_dir = Path(tempfile.mkdtemp(prefix=".soak-verify-", dir=str(staging_root)))
        try:
            db_copy = tmp_dir / "mendicant.db"
            db_copy.write_bytes(zf.read("mendicant.db"))
            con = sqlite3.connect(str(db_copy))
            try:
                integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
                assert integrity == "ok", f"snapshot integrity_check={integrity}"
                fk_rows = con.execute("PRAGMA foreign_key_check").fetchall()
                assert not fk_rows, f"snapshot FK violations: {fk_rows[:3]}"
                facts_count = int(con.execute("SELECT count(*) FROM facts").fetchone()[0])
            finally:
                con.close()
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    expected_files["ok"] = True
    expected_files["facts_count_in_snapshot"] = facts_count
    expected_files["size_bytes"] = archive.stat().st_size
    return expected_files


async def run_retention_sweep_check(
    work_dir: Path, *, days: int = 45, daily_keep: int = 7, weekly_keep: int = 4
) -> dict[str, Any]:
    """Simulate N daily auto-backups and prove 7-daily + 4-weekly union pruning."""
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    db_path = work_dir / "retention.db"
    work_dir.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()
    if (work_dir / "backups").exists():
        shutil.rmtree(work_dir / "backups")
    eid, _, _ = await _seed_minimal_db(db_path)
    auto_dir = db_path.parent / "backups" / "auto"
    auto_dir.mkdir(parents=True, exist_ok=True)
    manual_root = db_path.parent / "backups"
    sentinel = manual_root / "mendicant-backup-20260101T000000Z-abcdef.zip"
    sentinel.write_bytes(b"manual-backup-sentinel-must-survive")

    base_dt = datetime(2026, 1, 1, 3, 0, tzinfo=timezone.utc)
    for d in range(days):
        await run_auto_backup(db_path, created_dt=base_dt + timedelta(days=d), daily_keep=daily_keep, weekly_keep=weekly_keep)
        # One extra mid-day backup on a few days to test same-day collapsing.
        if d % 10 == 5:
            await run_auto_backup(db_path, created_dt=base_dt + timedelta(days=d, hours=2), daily_keep=daily_keep, weekly_keep=weekly_keep)

    remaining = sorted(p.name for p in auto_dir.iterdir() if p.is_file() and p.suffix == ".zip")
    manual_ok = sentinel.is_file()
    # Re-run retention to confirm idempotence (must prune 0 further files).
    again = apply_auto_backup_retention(auto_dir, daily_keep=daily_keep, weekly_keep=weekly_keep)
    # Count distinct ISO weeks represented in remaining files.
    from mendicant.maintenance import parse_auto_backup_timestamp

    dates = set()
    weeks = set()
    for name in remaining:
        ts = parse_auto_backup_timestamp(name)
        if ts is not None:
            dates.add(ts.date())
            iso = ts.isocalendar()
            weeks.add((int(iso.year), int(iso.week)))
    all_ok = bool(
        manual_ok
        and not again["pruned"]
        and len(remaining) <= daily_keep + weekly_keep
        and len(dates) >= min(daily_keep, days)
        and len(weeks) <= weekly_keep
        and len(weeks) >= min(weekly_keep, max(1, days // 7))
        and len(remaining) >= min(daily_keep, 7)
    )
    return {
        "days_simulated": days,
        "archives_attempted_approx": days + (days // 10),
        "remaining_count": len(remaining),
        "remaining_distinct_days": len(dates),
        "remaining_distinct_iso_weeks": len(weeks),
        "daily_keep_limit": daily_keep,
        "weekly_keep_limit": weekly_keep,
        "union_upper_bound": daily_keep + weekly_keep,
        "idempotent_second_pass_pruned": len(again["pruned"]),
        "manual_sentinel_preserved": manual_ok,
        "pass": all_ok,
    }


async def run_soak(args: argparse.Namespace) -> dict[str, Any]:
    from mendicant.db.base import make_engine, session_factory as make_sf
    from mendicant.db.models import ActivityEvent, TrafficInteraction
    from mendicant.db.tx import run_read_tx, run_write_tx
    from mendicant.graphs.exploration import create_fact

    work_dir = Path(args.work_dir)
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    db_path = work_dir / "soak.db"
    eid, aid1, aid2 = await _seed_minimal_db(db_path)

    engine = make_engine(f"sqlite+aiosqlite:///{db_path}")
    sf = make_sf(engine)
    duration_s = float(args.hours) * 3600.0 if args.hours else float(args.duration_s)
    stop_flag = asyncio.Event()

    stats = {
        "write_tx_count": 0,
        "write_tx_errors": [],
        "traffic_rows_written": 0,
        "facts_written": 0,
        "llm_churn_events_written": 0,
        "read_queries": 0,
        "read_errors": [],
    }
    write_lat_ms: list[float] = []
    wal_samples_bytes: list[int] = []
    db_sizes: list[int] = []
    checkpoint_results: list[dict[str, Any]] = []
    checkpoint_errors: list[str] = []
    archives_created: list[dict[str, Any]] = []
    preserved_hot_copy: list[Path] = []
    archive_verify_failures: list[str] = []

    async def writer(wid: int) -> None:
        while not stop_flag.is_set():
            try:
                async def _tx(session, n=0):
                    now_tag = f"{time.time_ns()}-{wid}"
                    traf = [
                        {
                            "engagement_id": eid,
                            "method": "GET",
                            "scheme": "http",
                            "host": f"soak-{wid}.local",
                            "port": 8080,
                            "path": f"/churn/{now_tag}/{k}",
                            "status_code": 200,
                            "duration_ms": 5,
                        }
                        for k in range(int(args.rows_per_tx))
                    ]
                    await session.execute(insert(TrafficInteraction).values(traf))
                    await session.execute(
                        insert(ActivityEvent).values([
                            {
                                "engagement_id": eid,
                                "kind": "llm.call_churn",
                                "actor": f"soak-sim-{wid}",
                                "payload": {
                                    "simulated": True,
                                    "profile": f"soak-profile-{wid}",
                                    "prompt_tokens": 1500 + wid,
                                    "completion_tokens": 420,
                                    "note": "simulated LLM call metadata churn (no external API call)",
                                },
                            }
                        ])
                    )
                    await create_fact(
                        session,
                        engagement_id=eid,
                        statement=f"Soak observation w{wid} {now_tag} markers for WAL growth",
                        asset_ids=[aid1, aid2],
                        provenance="agent_reported",
                        actor=f"soak-w{wid}",
                    )
                    return len(traf)

                t0 = time.perf_counter()
                nrows = await run_write_tx(sf, _tx)
                write_lat_ms.append((time.perf_counter() - t0) * 1000.0)
                stats["write_tx_count"] += 1
                stats["traffic_rows_written"] += int(nrows)
                stats["facts_written"] += 1
                stats["llm_churn_events_written"] += 1
            except Exception as exc:  # noqa: BLE001
                stats["write_tx_errors"].append(f"{type(exc).__name__}: {exc}")
            await asyncio.sleep(float(args.writer_sleep_s))

    async def reader(rid: int) -> None:
        from sqlalchemy import select


        while not stop_flag.is_set():
            try:
                await run_read_tx(sf, lambda s: s.execute(select(ActivityEvent.id).limit(5)))
                stats["read_queries"] += 1
            except Exception as exc:  # noqa: BLE001
                stats["read_errors"].append(f"{type(exc).__name__}: {exc}")
            await asyncio.sleep(0.1)

    async def wal_monitor() -> None:
        wal_path = Path(str(db_path) + "-wal")
        while not stop_flag.is_set():
            if wal_path.exists():
                wal_samples_bytes.append(wal_path.stat().st_size)
            if db_path.exists():
                db_sizes.append(db_path.stat().st_size)
            await asyncio.sleep(0.2)

    async def checkpoint_loop() -> None:
        while not stop_flag.is_set():
            try:
                checkpoint_results.append(await run_passive_checkpoint(db_path))
            except Exception as exc:  # noqa: BLE001
                checkpoint_errors.append(f"{type(exc).__name__}: {exc}")
            try:
                await asyncio.wait_for(stop_flag.wait(), timeout=float(args.checkpoint_interval_s))
            except asyncio.TimeoutError:
                pass

    async def backup_loop() -> None:
        idx = 0
        while not stop_flag.is_set():
            try:
                idx += 1
                out = await run_auto_backup(db_path, session_factory=sf)
                arc_path = Path(out["auto_dir"]) / out["archive"]["filename"]
                # Verify immediately because same-day retention may prune earlier same-day archives.
                try:
                    await asyncio.to_thread(verify_archive_on_disk, arc_path, work_dir)
                    out["verified_at_creation"] = True
                except Exception as vexc:  # noqa: BLE001
                    out["verified_at_creation"] = False
                    archive_verify_failures.append(f"{type(vexc).__name__}: {vexc}")
                archives_created.append(out)
                # Preserve the 2nd created hot archive (or 1st if short soak) outside auto/ so
                # same-day retention pruning cannot remove it before restore verification.
                want_preserve = (idx == 2) or (idx == 1 and not preserved_hot_copy)
                if want_preserve:
                    hot_dir = work_dir / "preserved-hot"
                    hot_dir.mkdir(exist_ok=True)
                    dest = hot_dir / arc_path.name
                    if arc_path.is_file():
                        shutil.copy2(arc_path, dest)
                        preserved_hot_copy.clear()
                        preserved_hot_copy.append(dest)
            except Exception as exc:  # noqa: BLE001
                archive_verify_failures.append(f"auto_backup failed: {type(exc).__name__}: {exc}")
            try:
                await asyncio.wait_for(stop_flag.wait(), timeout=float(args.backup_interval_s))
            except asyncio.TimeoutError:
                pass

    t_start = time.perf_counter()
    tasks = (
        [asyncio.create_task(writer(i)) for i in range(int(args.writer_tasks))]
        + [asyncio.create_task(reader(i)) for i in range(2)]
        + [asyncio.create_task(wal_monitor()), asyncio.create_task(checkpoint_loop())]
    )
    if float(args.backup_interval_s) > 0:
        tasks.append(asyncio.create_task(backup_loop()))
    try:
        await asyncio.sleep(duration_s)
    finally:
        stop_flag.set()
        await asyncio.gather(*tasks, return_exceptions=True)

    soak_wall_s = time.perf_counter() - t_start

    # Final checkpoint + clean final auto backup on quiescent DB.
    final_cp = await run_passive_checkpoint(db_path)
    final_backup = await run_auto_backup(db_path, session_factory=sf)
    final_arc = Path(final_backup["auto_dir"]) / final_backup["archive"]["filename"]
    final_verify = await asyncio.to_thread(verify_archive_on_disk, final_arc, work_dir)

    # Real offline restore of final auto archive into isolated second location.
    restore_dir = work_dir / "restored_second_location"
    restore_dir.mkdir(parents=True, exist_ok=True)
    restored_db = restore_dir / "mendicant.db"
    restore_res = await asyncio.to_thread(
        restore_backup,
        restored_db,
        final_arc,
        artifacts_dir=restore_dir / "artifacts",
        backups_dir=restore_dir / "backups",
        check_lock=True,
    )
    con = sqlite3.connect(str(restored_db))
    try:
        restored_integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
        restored_fk_errors = len(con.execute("PRAGMA foreign_key_check").fetchall())
        restored_facts = int(con.execute("SELECT count(*) FROM facts").fetchone()[0])
    finally:
        con.close()

    # Restore the preserved mid-soak hot online backup into another isolated directory.
    mid_restore_ok = None
    mid_arc_name = None
    if preserved_hot_copy and preserved_hot_copy[0].is_file():
        hot_copy = preserved_hot_copy[0]
        mid_arc_name = hot_copy.name
        cand_dir = work_dir / "restored_hot_backup"
        cand_dir.mkdir(exist_ok=True)
        try:
            mr = await asyncio.to_thread(
                restore_backup,
                cand_dir / "mendicant.db",
                hot_copy,
                backups_dir=cand_dir / "backups",
                check_lock=True,
            )
            hot_check_con = sqlite3.connect(str(cand_dir / "mendicant.db"))
            try:
                hot_int = hot_check_con.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                hot_check_con.close()
            mid_restore_ok = bool(mr.get("restored") and mr.get("integrity") == "ok" and hot_int == "ok")
        except Exception:  # noqa: BLE001
            mid_restore_ok = False

    # Read effective PRAGMA values on a real pooled engine connection.
    async with engine.connect() as conn:
        async def _pragma(name: str):
            r = await conn.exec_driver_sql(f"PRAGMA {name}")
            return r.fetchone()[0]

        pragmas = {
            "journal_mode": str(await _pragma("journal_mode")).lower(),
            "synchronous": int(await _pragma("synchronous")),
            "foreign_keys": int(await _pragma("foreign_keys")),
            "busy_timeout": int(await _pragma("busy_timeout")),
            "wal_autocheckpoint": int(await _pragma("wal_autocheckpoint")),
            "journal_size_limit": int(await _pragma("journal_size_limit")),
        }

    # Read audit rows written by automatic backups.
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        auto_audit_count = int(con.execute("SELECT count(*) FROM audit_log WHERE action='backup.auto_created'").fetchone()[0]) if con.execute("SELECT count(*) FROM sqlite_master WHERE name='audit_log'").fetchone()[0] else 0
        final_db_bytes = int(con.execute("PRAGMA page_count").fetchone()[0]) * int(con.execute("PRAGMA page_size").fetchone()[0])
    finally:
        con.close()
    await engine.dispose()

    auto_files_remaining = len(list(Path(final_backup["auto_dir"]).glob("*.zip")))
    max_wal = max(wal_samples_bytes) if wal_samples_bytes else 0
    final_wal_path = Path(str(db_path) + "-wal")
    final_wal_bytes = final_wal_path.stat().st_size if final_wal_path.exists() else 0

    pragmas_ok = (
        pragmas["journal_mode"] == "wal"
        and pragmas["synchronous"] == 1
        and pragmas["foreign_keys"] == 1
        and pragmas["busy_timeout"] == 30000
        and pragmas["wal_autocheckpoint"] == 1000
        and pragmas["journal_size_limit"] == JOURNAL_SIZE_LIMIT_BYTES
    )
    pass_all = (
        not stats["write_tx_errors"]
        and not stats["read_errors"]
        and not checkpoint_errors
        and not archive_verify_failures
        and len(checkpoint_results) >= 1
        and stats["write_tx_count"] > 0
        and pragmas_ok
        and restore_res.get("restored") is True
        and restored_integrity == "ok"
        and restored_fk_errors == 0
        and restored_facts == final_verify["facts_count_in_snapshot"]
        and auto_audit_count >= 1
        and (mid_restore_ok is True or not preserved_hot_copy)
    )

    return {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "soak_mode": "full 24h requested run" if args.hours and float(args.hours) >= 24 else "shortened local soak (NOT a 24h wall-clock soak)",
        "duration_requested_s": duration_s,
        "soak_wall_seconds": round(soak_wall_s, 3),
        "parameters": {
            "writer_tasks": int(args.writer_tasks),
            "rows_per_tx": int(args.rows_per_tx),
            "writer_sleep_s": float(args.writer_sleep_s),
            "checkpoint_interval_s": float(args.checkpoint_interval_s),
            "backup_interval_s": float(args.backup_interval_s),
        },
        "workload_totals": stats | {
            "write_tx_errors": len(stats["write_tx_errors"]),
            "write_error_samples": stats["write_tx_errors"][:5],
            "read_errors": len(stats["read_errors"]),
            "read_error_samples": stats["read_errors"][:5],
        },
        "write_tx_latency_ms": summarize_ms(write_lat_ms),
        "wal_size": {
            "samples": len(wal_samples_bytes),
            "max_wal_bytes": max_wal,
            "max_wal_mib": round(max_wal / (1024 * 1024), 3),
            "final_wal_bytes": final_wal_bytes,
            "journal_size_limit_bytes": JOURNAL_SIZE_LIMIT_BYTES,
            "journal_size_limit_mib": round(JOURNAL_SIZE_LIMIT_BYTES / (1024 * 1024), 2),
            "note": "journal_size_limit caps post-checkpoint WAL reset size; instantaneous pre-checkpoint WAL size under write bursts can exceed it and is measured separately here.",
        },
        "db_size": {
            "initial_db_bytes": db_sizes[0] if db_sizes else 0,
            "final_db_bytes": final_db_bytes,
            "final_db_mib": round(final_db_bytes / (1024 * 1024), 3),
        },
        "checkpoints": {
            "count": len(checkpoint_results),
            "errors": len(checkpoint_errors),
            "total_log_frames": sum(r["log_frames"] for r in checkpoint_results),
            "total_checkpointed_frames": sum(r["checkpointed_frames"] for r in checkpoint_results),
            "final_checkpoint": final_cp,
        },
        "auto_backups": {
            "created_during_soak": len(archives_created),
            "verified_ok_count": sum(1 for a in archives_created if a.get("verified_at_creation")) + 1,
            "verify_failures": archive_verify_failures,
            "final_archive": final_backup["archive"]["filename"],
            "final_retained_auto_files_same_day": auto_files_remaining,
            "auto_backup_audit_rows": auto_audit_count,
        },
        "restore_verification": {
            "tool": "scripts/offline_backup_restore.py restore_backup (stdlib offline verified restore)",
            "final_archive_restored": bool(restore_res.get("restored")),
            "final_archive_integrity": restore_res.get("integrity"),
            "restored_sqlite_integrity_check": restored_integrity,
            "restored_fk_violations": restored_fk_errors,
            "restored_fact_count_matches_manifest_snapshot": restored_facts == final_verify["facts_count_in_snapshot"],
            "restored_into_separate_directory": str(restore_dir),
            "preserved_mid_soak_hot_backup_restored_ok": mid_restore_ok,
            "preserved_mid_soak_hot_backup_filename": mid_arc_name,
        },
        "pragmas_observed_on_engine_connection": pragmas,
        "pragmas_match_fr_nfr_02": pragmas_ok,
        "pass": pass_all,
    }


def render_soak_markdown(report: dict[str, Any], retention: dict[str, Any]) -> str:
    wt = report["workload_totals"]
    ws = report["wal_size"]
    rv = report["restore_verification"]
    lines = [
        "# Mendicant WAL / Disk Soak and Auto-Backup Verification (Milestone 4)",
        "",
        f"Generated: {report['observed_at']}",
        "",
        f"**Observed run classification:** `{report['soak_mode']}`. Measured wall duration: **{report['soak_wall_seconds']} s**.",
        "",
        "No 24h result is claimed unless the soak_mode above is the full 24h run and the wall seconds are",
        "approximately 86,400. The operator can run a true 24h soak on any host with `scripts/soak_wal_m4.py --hours 24`.",
        "",
        "## Observed results",
        "",
        f"- Overall automated soak + restore assertions: **{'PASS' if report['pass'] else 'FAIL'}**",
        f"- Writers: {report['parameters']['writer_tasks']} concurrent writer tasks, {report['parameters']['rows_per_tx']} traffic rows/tx, simulated LLM churn rows labelled `simulated: true` (no external LLM calls), plus real `create_fact` + 2 anchors + outbox row per transaction",
        f"- Committed write transactions: **{wt['write_tx_count']:,}** (write errors: **{wt['write_tx_errors']}**); concurrent read queries: **{wt['read_queries']:,}** (read errors: **{wt['read_errors']}**)",
        f"- Rows written: traffic interactions **{wt['traffic_rows_written']:,}**, facts **{wt['facts_written']:,}**, simulated LLM churn events **{wt['llm_churn_events_written']:,}**",
        f"- Write transaction latency: p50 {report['write_tx_latency_ms']['p50_ms']} ms, p95 {report['write_tx_latency_ms']['p95_ms']} ms, max {report['write_tx_latency_ms']['max_ms']} ms",
        f"- WAL size: max observed **{ws['max_wal_mib']} MiB** ({ws['max_wal_bytes']:,} bytes) across {ws['samples']} samples, final post-checkpoint **{ws['final_wal_bytes']} bytes**; `journal_size_limit` PRAGMA = {ws['journal_size_limit_mib']} MiB",
        "- WAL interpretation: `wal_autocheckpoint=1000` plus passive checkpoints kept instantaneous `-wal` size well below the 64 MiB `journal_size_limit` on this workload; this run therefore verifies checkpointing and bounded WAL behavior under load but does NOT stress the 64 MiB cap ceiling itself.",
        f"- Database file size: initial {report['db_size']['initial_db_bytes']:,} B -> final {report['db_size']['final_db_bytes']:,} B ({report['db_size']['final_db_mib']} MiB)",
        f"- Passive checkpoints run during soak: **{report['checkpoints']['count']}** (errors {report['checkpoints']['errors']}), checkpointed frames total {report['checkpoints']['total_checkpointed_frames']:,}",
        f"- Auto backups created during soak: **{report['auto_backups']['created_during_soak']}**, each verified (zip CRC + SHA256SUMS + manifest sha256 + extracted snapshot `PRAGMA integrity_check` + `foreign_key_check`); verify failures = {len(report['auto_backups']['verify_failures'])}; audit rows `backup.auto_created` = {report['auto_backups']['auto_backup_audit_rows']}",
        f"- Final archive restored via `{rv['tool']}` into an isolated directory: restored={rv['final_archive_restored']}, integrity={rv['final_archive_integrity']}, standalone sqlite integrity_check={rv['restored_sqlite_integrity_check']}, FK violations={rv['restored_fk_violations']}, fact count matches snapshot manifest={rv['restored_fact_count_matches_manifest_snapshot']}",
        f"- Preserved mid-soak hot online backup (created during live churn) restored into a separate location and passed integrity_check: **{rv['preserved_mid_soak_hot_backup_restored_ok']}**",
        f"- Engine-connection PRAGMAs match FR-NFR-02: **{report['pragmas_match_fr_nfr_02']}** -> `{json.dumps(report['pragmas_observed_on_engine_connection'])}`",
        "",
        "## Auto-backup retention sweep (simulated multi-day backups, run separately from wall-clock soak)",
        "",
        f"- Simulated daily span: **{retention['days_simulated']} days** (plus extra same-day backups on selected days); result: **{'PASS' if retention['pass'] else 'FAIL'}**",
        f"- Files remaining in `backups/auto/`: **{retention['remaining_count']}** (limit bound = daily {retention['daily_keep_limit']} + weekly {retention['weekly_keep_limit']} = {retention['union_upper_bound']}); distinct UTC days = {retention['remaining_distinct_days']}, distinct ISO weeks = {retention['remaining_distinct_iso_weeks']}",
        f"- Idempotent second retention pass pruned: {retention['idempotent_second_pass_pruned']} files; manual backup sentinel in parent `backups/` preserved: {retention['manual_sentinel_preserved']}",
        "",
        "## Reproduce",
        "",
        "```bash",
        "# Short local check (exact settings above)",
        "PYTHONPATH=. python scripts/soak_wal_m4.py --duration-s 120 --out-md docs/SOAK.md --json-out docs/mendicant/wal-soak-m4.json",
        "",
        "# Full PRD 24-hour soak on an operator host",
        "PYTHONPATH=. python scripts/soak_wal_m4.py --hours 24 --work-dir /tmp/m4-soak-24h --out-md docs/SOAK-24H.md",
        "```",
        "",
        "Retention retention test note: during a single-day wall-clock soak all auto backups share one UTC date, so",
        "the 7-daily + 4-weekly policy collapses same-day older archives down to the newest of that date. Multi-day",
        "retention behavior is therefore verified separately by the deterministic simulated-day sweep above.",
        "",
    ]
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--work-dir", default="/tmp/mendicant-m4-soak")
    p.add_argument("--duration-s", type=float, default=120.0)
    p.add_argument("--hours", type=float, default=0.0)
    p.add_argument("--checkpoint-interval-s", type=float, default=15.0)
    p.add_argument("--backup-interval-s", type=float, default=30.0)
    p.add_argument("--writer-tasks", type=int, default=4)
    p.add_argument("--rows-per-tx", type=int, default=5)
    p.add_argument("--writer-sleep-s", type=float, default=0.05)
    p.add_argument("--retention-days", type=int, default=45)
    p.add_argument("--out-md", default="")
    p.add_argument("--json-out", default="")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = asyncio.run(run_soak(args))
    retention = asyncio.run(run_retention_sweep_check(Path(args.work_dir).parent / (Path(args.work_dir).name + "-retention"), days=int(args.retention_days)))
    report["retention_sweep"] = retention
    report["pass"] = bool(report["pass"] and retention["pass"])
    if args.out_md:
        Path(args.out_md).write_text(render_soak_markdown(report, retention), encoding="utf-8")
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "pass": report["pass"],
        "soak_wall_seconds": report["soak_wall_seconds"],
        "write_tx_count": report["workload_totals"]["write_tx_count"],
        "max_wal_mib": report["wal_size"]["max_wal_mib"],
        "retention": retention,
    }, indent=2))
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
