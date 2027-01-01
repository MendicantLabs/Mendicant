"""SQLite WAL maintenance and scheduled automatic backups (FR-NFR-02, M4).

Implements:
- Periodic passive ``PRAGMA wal_checkpoint(PASSIVE)`` (default every 300s).
- Restart-free nightly online backup (SQLite backup API via the same verified
  archive builder used by ``POST /api/system/backup``) into ``backups/auto/``
  (``/data/backups/auto/`` in the container layout).
- Retention: keeps the newest archive per UTC day for the last 7 daily dates and
  the newest archive per ISO week for the last 4 ISO weeks (union of the two
  sets). Only strictly matching auto backup filenames inside ``backups/auto/``
  are ever pruned; manual backups in ``backups/`` are never touched.

Pure functions are synchronous and run in worker threads from the async loop so
the event loop is never blocked by SQLite backup or checkpoint I/O.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_CHECKPOINT_INTERVAL_S = 300.0
DEFAULT_AUTO_BACKUP_TIME_UTC = "03:00"
DEFAULT_DAILY_KEEP = 7
DEFAULT_WEEKLY_KEEP = 4

_AUTO_BACKUP_RE = re.compile(
    r"^mendicant-backup-(\d{8}T\d{6}Z)-[0-9a-f]{6}\.zip$"
)


def auto_backup_dir_for(db_path: Path) -> Path:
    """Return ``<db_dir>/backups/auto`` and create it if needed."""
    auto_dir = Path(db_path).resolve().parent / "backups" / "auto"
    auto_dir.mkdir(parents=True, exist_ok=True)
    return auto_dir


def parse_auto_backup_timestamp(name: str) -> datetime | None:
    m = _AUTO_BACKUP_RE.match(name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _list_auto_archives(auto_dir: Path) -> list[tuple[datetime, Path]]:
    entries: list[tuple[datetime, Path]] = []
    if not auto_dir.is_dir():
        return entries
    for entry in auto_dir.iterdir():
        if not entry.is_file() or entry.is_symlink():
            continue
        ts = parse_auto_backup_timestamp(entry.name)
        if ts is None:
            continue
        entries.append((ts, entry))
    entries.sort(key=lambda pair: (pair[0], pair[1].name), reverse=True)
    return entries


def apply_auto_backup_retention(
    auto_dir: Path,
    *,
    daily_keep: int = DEFAULT_DAILY_KEEP,
    weekly_keep: int = DEFAULT_WEEKLY_KEEP,
) -> dict[str, list[str]]:
    """Prune old automatic snapshots to 7 daily + 4 weekly sets.

    Returns ``{"kept": [...filenames], "pruned": [...filenames]}`` sorted newest
    first. Archives are grouped by their embedded UTC timestamp (not mtime), so
    retention decisions are deterministic even when tests create archives with
    simulated dates or when filesystem mtimes are restored from archives.
    """
    entries = _list_auto_archives(Path(auto_dir))
    daily_keep = max(0, int(daily_keep))
    weekly_keep = max(0, int(weekly_keep))

    newest_per_day: dict[date, tuple[datetime, Path]] = {}
    newest_per_iso_week: dict[tuple[int, int], tuple[datetime, Path]] = {}
    for ts, path in entries:
        d = ts.date()
        iso = ts.isocalendar()
        wk = (int(iso.year), int(iso.week))
        newest_per_day.setdefault(d, (ts, path))
        newest_per_iso_week.setdefault(wk, (ts, path))

    sorted_days = sorted(newest_per_day.keys(), reverse=True)[:daily_keep]
    # Sort ISO weeks by the newest timestamp observed within that ISO week.
    sorted_weeks = sorted(
        newest_per_iso_week.keys(),
        key=lambda wk: newest_per_iso_week[wk][0],
        reverse=True,
    )[:weekly_keep]

    keep_paths: set[Path] = set()
    for d in sorted_days:
        keep_paths.add(newest_per_day[d][1])
    for wk in sorted_weeks:
        keep_paths.add(newest_per_iso_week[wk][1])

    kept: list[str] = []
    pruned: list[str] = []
    for ts, path in entries:
        if path in keep_paths:
            kept.append(path.name)
        else:
            path.unlink(missing_ok=True)
            pruned.append(path.name)
    return {"kept": kept, "pruned": pruned}


def passive_checkpoint_sync(db_path: Path) -> dict[str, Any]:
    """Run ``PRAGMA wal_checkpoint(PASSIVE)`` on a fresh short sqlite connection.

    Uses a separate short connection (not the shared pool) and never holds a
    transaction open across event loop awaits. Passive checkpoint never blocks
    concurrent readers or writers.
    """
    db_path = Path(db_path)
    con = sqlite3.connect(str(db_path), timeout=30)
    try:
        con.execute("PRAGMA busy_timeout=30000")
        row = con.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        busy, log_frames, ckpt_frames = int(row[0]), int(row[1]), int(row[2])
    finally:
        con.close()
    wal_path = db_path.with_name(db_path.name + "-wal")
    wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0
    return {
        "busy": busy,
        "log_frames": log_frames,
        "checkpointed_frames": ckpt_frames,
        "wal_bytes_after": wal_bytes,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


async def run_passive_checkpoint(db_path: Path) -> dict[str, Any]:
    return await asyncio.to_thread(passive_checkpoint_sync, Path(db_path))


async def run_auto_backup(
    db_path: Path,
    *,
    session_factory: Any = None,
    created_dt: datetime | None = None,
    daily_keep: int = DEFAULT_DAILY_KEEP,
    weekly_keep: int = DEFAULT_WEEKLY_KEEP,
) -> dict[str, Any]:
    """Create one verified online auto backup, prune retention, and audit it."""
    from mendicant.api.routers.system import _create_backup_archive
    from mendicant.db.tx import run_write_tx

    db_path = Path(db_path).resolve()
    auto_dir = auto_backup_dir_for(db_path)
    info = await asyncio.to_thread(
        _create_backup_archive, db_path, auto_dir, created_dt
    )
    retention = await asyncio.to_thread(
        apply_auto_backup_retention, auto_dir, daily_keep=daily_keep, weekly_keep=weekly_keep
    )
    if session_factory is not None:
        async def _audit(session):
            from mendicant.api.deps import write_audit

            await write_audit(
                session,
                action="backup.auto_created",
                actor="system:maintenance",
                target_type="backup",
                target_id=info["filename"],
                diff={
                    "filename": info["filename"],
                    "sha256": info["sha256"],
                    "size_bytes": info["size_bytes"],
                    "kept_count": len(retention["kept"]),
                    "pruned_count": len(retention["pruned"]),
                    "automatic": True,
                },
            )

        try:
            await run_write_tx(session_factory, _audit)
        except Exception:  # noqa: BLE001 - audit failure must not invalidate backup
            logger.warning("failed to persist audit row for automatic backup", exc_info=True)
    return {
        "archive": info,
        "kept": retention["kept"],
        "pruned": retention["pruned"],
        "auto_dir": str(auto_dir),
    }


def parse_backup_hhmm(value: str | None) -> tuple[int, int]:
    raw = (value or DEFAULT_AUTO_BACKUP_TIME_UTC).strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", raw)
    if not m:
        return (3, 0)
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return (3, 0)
    return (hh, mm)


def auto_backup_enabled_from_env() -> bool:
    raw = os.environ.get("MENDICANT_AUTO_BACKUP_ENABLED", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def checkpoint_interval_from_env() -> float:
    raw = os.environ.get("MENDICANT_CHECKPOINT_INTERVAL_S")
    if not raw:
        return DEFAULT_CHECKPOINT_INTERVAL_S
    try:
        return max(5.0, float(raw))
    except ValueError:
        return DEFAULT_CHECKPOINT_INTERVAL_S


def _has_auto_backup_for_utc_date(auto_dir: Path, target_date: date) -> bool:
    for ts, _path in _list_auto_archives(auto_dir):
        if ts.date() == target_date:
            return True
    return False


async def run_maintenance_loop(app: Any, db_path: Path, sf: Any) -> None:
    """Background loop: passive checkpoint every N s + nightly auto backup at HH:MM UTC.

    Sleeps 60s before first tick so short-lived test apps never trigger maintenance
    unexpectedly; pure functions above are exercised directly in unit tests.
    """
    checkpoint_interval = checkpoint_interval_from_env()
    backup_hh, backup_mm = parse_backup_hhmm(os.environ.get("MENDICANT_AUTO_BACKUP_TIME"))
    auto_enabled = auto_backup_enabled_from_env()
    stats = app.state.maintenance_stats
    stats.update(
        {
            "checkpoints_run": 0,
            "auto_backups_run": 0,
            "last_checkpoint": None,
            "last_auto_backup": None,
            "checkpoint_interval_s": checkpoint_interval,
            "auto_backup_time_utc": f"{backup_hh:02d}:{backup_mm:02d}",
            "auto_backup_enabled": auto_enabled,
        }
    )
    await asyncio.sleep(60.0)
    loop = asyncio.get_running_loop()
    last_checkpoint_mono = loop.time()
    while True:
        now_utc = datetime.now(timezone.utc)
        if loop.time() - last_checkpoint_mono >= checkpoint_interval:
            try:
                result = await run_passive_checkpoint(db_path)
                stats["checkpoints_run"] += 1
                stats["last_checkpoint"] = result
                last_checkpoint_mono = loop.time()
                logger.info(
                    "WAL passive checkpoint complete: checkpointed=%s log=%s busy=%s",
                    result["checkpointed_frames"],
                    result["log_frames"],
                    result["busy"],
                )
            except Exception:  # noqa: BLE001
                logger.warning("WAL passive checkpoint failed", exc_info=True)
        if auto_enabled and (now_utc.hour, now_utc.minute) >= (backup_hh, backup_mm):
            auto_dir = auto_backup_dir_for(db_path)
            if not _has_auto_backup_for_utc_date(auto_dir, now_utc.date()):
                try:
                    out = await run_auto_backup(db_path, session_factory=sf)
                    stats["auto_backups_run"] += 1
                    stats["last_auto_backup"] = out["archive"]
                    logger.info(
                        "Automatic online backup created: %s", out["archive"]["filename"]
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("scheduled automatic backup failed", exc_info=True)
        await asyncio.sleep(15.0)


def start_maintenance_background(app: Any, sf: Any, db_path: Path | None) -> None:
    if db_path is None or not Path(db_path).is_file():
        return
    app.state.maintenance_stats = {}
    existing = getattr(app.state, "_maintenance_bg_task", None)
    if existing is None or existing.done():
        app.state._maintenance_bg_task = asyncio.create_task(
            run_maintenance_loop(app, Path(db_path), sf),
            name="mendicant-maintenance",
        )


async def stop_maintenance_background(app: Any) -> None:
    task = getattr(app.state, "_maintenance_bg_task", None)
    app.state._maintenance_bg_task = None
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
