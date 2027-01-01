"""System settings, audit log, version, online backups, metrics, and logs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from alembic.script import ScriptDirectory
from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError

from mendicant import __version__
from mendicant.api.deps import (
    client_ip,
    get_session_factory,
    paginated_envelope,
    pagination_params,
    write_audit,
)
from mendicant.api.errors import APIError
from mendicant.api.schemas.system import PROXY_SETTING_DEFAULTS, SYSTEM_SETTING_DEFAULTS
from mendicant.db.migrate import alembic_config
from mendicant.db.models import AppSetting, AuditLog, Engagement, RuntimeLease
from mendicant.db.seed import database_path_from_session_factory, get_data_dir_from_session_factory
from mendicant.db.tx import run_read_tx, run_write_tx, tx_stats
from mendicant.events.broker import get_broker
from mendicant.security.crypto import encrypt_value, master_key_fingerprint, pack_secret
from mendicant.security.redaction import redact_text
from mendicant.security.ssrf import UnsafeURLError, validate_outbound_url

router = APIRouter()

BACKUP_FILENAME_RE = re.compile(r"^mendicant-backup-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{6}\.zip$")
PROXY_OUTBOUND_AAD = "app_settings:proxy_outbound"

# H-04: restore-side resource bounds. A crafted archive (or compression
# bomb) must not be able to exhaust disk or memory before the manifest
# hash/size checks run, so declared sizes are validated up front and the
# actual extraction is capped.
MAX_RESTORE_MEMBER_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB per member
MAX_RESTORE_TOTAL_BYTES = 16 * 1024 * 1024 * 1024  # 16 GiB cumulative uncompressed
MAX_CONTROL_FILE_BYTES = 16 * 1024 * 1024  # manifest.json / SHA256SUMS cap


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_system_updates(updates: dict[str, Any]) -> None:
    allowed = set(SYSTEM_SETTING_DEFAULTS)
    unknown = sorted(set(updates) - allowed)
    if unknown:
        raise APIError(400, "unknown_setting", f"Unknown system settings: {', '.join(unknown)}")
    if "theme" in updates and updates["theme"] not in ("light", "dark", "system"):
        raise APIError(400, "invalid_setting", "theme must be 'light', 'dark', or 'system'")
    if "max_running_tasks" in updates and not (_is_int(updates["max_running_tasks"]) and updates["max_running_tasks"] == 1):
        raise APIError(
            400,
            "invalid_setting",
            "max_running_tasks is deprecated: Mendicant enforces a single active assessment (effective limit 1). "
            "Set max_running_tasks to 1 or configure worker concurrency per assessment.",
            {"field": "max_running_tasks", "max_running_tasks": 1, "deprecated": True},
        )
    if "log_level" in updates and updates["log_level"] not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        raise APIError(400, "invalid_setting", "log_level must be DEBUG, INFO, WARNING, or ERROR")
    if "block_unreviewed_skills" in updates and not isinstance(updates["block_unreviewed_skills"], bool):
        raise APIError(400, "invalid_setting", "block_unreviewed_skills must be a boolean")
    if "brand_name" in updates and (not isinstance(updates["brand_name"], str) or not updates["brand_name"].strip() or len(updates["brand_name"]) > 64):
        raise APIError(400, "invalid_setting", "brand_name must be a non-empty string up to 64 characters")
    for key in ("budget_defaults", "report_defaults"):
        if key in updates and not isinstance(updates[key], dict):
            raise APIError(400, "invalid_setting", f"{key} must be an object")
    if "planner_fallback_tick_s" in updates and not (_is_int(updates["planner_fallback_tick_s"]) and 1 <= updates["planner_fallback_tick_s"] <= 300):
        raise APIError(400, "invalid_setting", "planner_fallback_tick_s must be between 1 and 300")
    if "planner_debounce_s" in updates:
        val = updates["planner_debounce_s"]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not (1 <= val <= 10):
            raise APIError(400, "invalid_setting", "planner_debounce_s must be between 1 and 10")


async def _upsert_setting(session, key: str, value: Any, *, is_secret: bool = False) -> None:
    row = await session.get(AppSetting, key)
    if row is None:
        session.add(AppSetting(key=key, value_json={"v": value}, is_secret=is_secret))
    else:
        row.value_json = {"v": value}
        row.is_secret = is_secret


@router.get("/api/settings/system")
async def get_system_settings(request: Request) -> dict[str, Any]:
    sf = get_session_factory(request)

    async def _q(session):
        rows = (
            await session.execute(select(AppSetting).where(AppSetting.key.in_(list(SYSTEM_SETTING_DEFAULTS))))
        ).scalars().all()
        values = {k: v for k, v in SYSTEM_SETTING_DEFAULTS.items()}
        for row in rows:
            if isinstance(row.value_json, dict) and "v" in row.value_json:
                values[row.key] = row.value_json["v"]
        values["max_running_tasks"] = 1
        return values

    return await run_read_tx(sf, _q)


@router.put("/api/settings/system")
async def put_system_settings(request: Request, updates: dict[str, Any] = Body(...)) -> dict[str, Any]:
    _validate_system_updates(updates)
    sf = get_session_factory(request)

    async def _tx(session):
        existing_rows = (
            await session.execute(select(AppSetting).where(AppSetting.key.in_(list(updates))))
        ).scalars().all() if updates else []
        before = {row.key: row.value_json.get("v") for row in existing_rows if isinstance(row.value_json, dict)}
        for key, value in updates.items():
            stored = 1 if key == "max_running_tasks" else value
            await _upsert_setting(session, key, stored)
        if updates:
            await write_audit(
                session,
                action="settings.system_updated",
                actor=getattr(request.state, "user", {}).get("username", "admin"),
                target_type="system_settings",
                remote_ip=client_ip(request),
                diff={"before": {k: (1 if k == "max_running_tasks" else v) for k, v in before.items()}, "after": {k: (1 if k == "max_running_tasks" else v) for k, v in updates.items()}},
                correlation_id=getattr(request.state, "correlation_id", None),
            )

    await run_write_tx(sf, _tx)
    return await get_system_settings(request)


def _masked_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.password is None:
        return url
    hostpart = parts.hostname or ""
    if ":" in hostpart and not hostpart.startswith("["):
        hostpart = f"[{hostpart}]"
    if parts.port is not None:
        hostpart = f"{hostpart}:{parts.port}"
    user = parts.username or ""
    return urlunsplit((parts.scheme, f"{user}:***@{hostpart}", parts.path, parts.query, parts.fragment))


def _validate_proxy_updates(updates: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    allowed = set(PROXY_SETTING_DEFAULTS)
    unknown = sorted(set(updates) - allowed)
    if unknown:
        raise APIError(400, "unknown_setting", f"Unknown proxy settings: {', '.join(unknown)}")
    for key in ("proxy_enabled", "proxy_auto_bind", "capture_binary_bodies"):
        if key in updates and not isinstance(updates[key], bool):
            raise APIError(400, "invalid_setting", f"{key} must be a boolean")
    if "max_traffic_body_bytes" in updates and not (
        _is_int(updates["max_traffic_body_bytes"]) and 1024 <= updates["max_traffic_body_bytes"] <= 104_857_600
    ):
        raise APIError(400, "invalid_setting", "max_traffic_body_bytes must be between 1024 and 104857600")

    result = dict(updates)
    packed_secret: str | None = None
    if "proxy_outbound" in updates:
        raw_url = str(updates["proxy_outbound"] or "").strip()
        if not raw_url:
            result["proxy_outbound"] = ""
            packed_secret = ""
        else:
            try:
                normalized = validate_outbound_url(
                    raw_url,
                    allow_private=True,
                    allow_loopback=True,
                    allow_userinfo=True,
                    resolve_dns=False,
                )
            except UnsafeURLError as exc:
                raise APIError(400, "invalid_proxy_url", str(exc)) from exc
            orig_parts = urlsplit(raw_url)
            host_netloc = urlsplit(normalized).netloc
            if orig_parts.password is not None:
                from urllib.parse import unquote

                plain_pw = unquote(orig_parts.password)
                ciphertext_b64, nonce_b64 = encrypt_value(plain_pw, aad=PROXY_OUTBOUND_AAD)
                packed_secret = pack_secret(ciphertext_b64, nonce_b64)
                if orig_parts.username is not None:
                    result["proxy_outbound"] = f"{orig_parts.username}:***@{host_netloc}"
                else:
                    result["proxy_outbound"] = normalized
            else:
                result["proxy_outbound"] = _masked_url(normalized)
    return result, packed_secret


@router.get("/api/settings/proxy")
async def get_proxy_settings(request: Request) -> dict[str, Any]:
    sf = get_session_factory(request)

    async def _q(session):
        rows = (
            await session.execute(select(AppSetting).where(AppSetting.key.in_(list(PROXY_SETTING_DEFAULTS))))
        ).scalars().all()
        values = dict(PROXY_SETTING_DEFAULTS)
        for row in rows:
            if isinstance(row.value_json, dict) and "v" in row.value_json:
                values[row.key] = row.value_json["v"]
        return values

    values = await run_read_tx(sf, _q)
    values["proxy_runtime"] = "not_started (M2)"
    return values


@router.put("/api/settings/proxy")
async def put_proxy_settings(request: Request, updates: dict[str, Any] = Body(...)) -> dict[str, Any]:
    clean_updates, packed_secret = _validate_proxy_updates(updates)
    sf = get_session_factory(request)

    async def _tx(session):
        for key, value in clean_updates.items():
            await _upsert_setting(session, key, value)
        if packed_secret is not None:
            if packed_secret == "":
                from sqlalchemy import delete

                await session.execute(delete(AppSetting).where(AppSetting.key == "proxy_outbound_secret"))
            else:
                await _upsert_setting(session, "proxy_outbound_secret", packed_secret, is_secret=True)
        if updates:
            safe_diff = {k: ("<redacted>" if k == "proxy_outbound" else v) for k, v in clean_updates.items()}
            await write_audit(
                session,
                action="settings.proxy_updated",
                actor=getattr(request.state, "user", {}).get("username", "admin"),
                target_type="proxy_settings",
                remote_ip=client_ip(request),
                diff=safe_diff,
                correlation_id=getattr(request.state, "correlation_id", None),
            )

    await run_write_tx(sf, _tx)
    return await get_proxy_settings(request)


def _serialize_audit(row: AuditLog) -> dict[str, Any]:
    return {
        "id": row.id,
        "actor": row.actor,
        "action": row.action,
        "target_type": row.target_type,
        "target_id": row.target_id,
        "remote_ip": row.remote_ip,
        "diff": row.diff_json,
        "diff_json": row.diff_json,
        "correlation_id": row.correlation_id,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


@router.get("/api/system/audit-log")
async def get_audit_log(
    request: Request,
    action: str | None = None,
    actor: str | None = None,
    target_id: str | None = None,
    page: tuple[int, int] = Depends(pagination_params),
) -> dict[str, Any]:
    limit, offset = page
    sf = get_session_factory(request)

    async def _q(session):
        stmt = select(AuditLog)
        count_stmt = select(func.count()).select_from(AuditLog)
        if action:
            stmt = stmt.where(AuditLog.action == action)
            count_stmt = count_stmt.where(AuditLog.action == action)
        if actor:
            stmt = stmt.where(AuditLog.actor == actor)
            count_stmt = count_stmt.where(AuditLog.actor == actor)
        if target_id:
            stmt = stmt.where(AuditLog.target_id == target_id)
            count_stmt = count_stmt.where(AuditLog.target_id == target_id)
        total = int((await session.execute(count_stmt)).scalar_one())
        rows = (
            await session.execute(stmt.order_by(AuditLog.id.desc()).limit(limit).offset(offset))
        ).scalars().all()
        return [_serialize_audit(r) for r in rows], total

    items, total = await run_read_tx(sf, _q)
    return paginated_envelope(items, total, limit, offset)


def _alembic_head_for(url: str) -> str | None:
    scripts = ScriptDirectory.from_config(alembic_config(url))
    return scripts.get_current_head()


@router.get("/api/system/version")
async def get_system_version(request: Request) -> dict[str, Any]:
    sf = get_session_factory(request)
    bind = (getattr(sf, "kw", None) or {}).get("bind")
    url = str(getattr(bind, "url", "")) if bind is not None else request.app.state.database_url

    try:
        current = await run_read_tx(
            sf,
            lambda session: _scalar_first(session, text("SELECT version_num FROM alembic_version")),
        )
    except SQLAlchemyError:
        current = None

    try:
        head = await asyncio.to_thread(_alembic_head_for, url)
    except Exception:  # noqa: BLE001 - offline/test safety
        head = None

    try:
        fingerprint = master_key_fingerprint()
    except Exception:  # noqa: BLE001
        fingerprint = None

    return {
        "app_version": __version__,
        "alembic_current": str(current) if current is not None else None,
        "alembic_head": head,
        "db_engine": "sqlite",
        "sqlite_version": sqlite3.sqlite_version,
        "python_version": platform.python_version(),
        "encryption_key_fingerprint": fingerprint,
    }


async def _scalar_first(session, clause):
    return (await session.execute(clause)).scalars().first()




def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _create_backup_archive(
    db_path: Path, backup_dir: Path, created_dt: datetime | None = None
) -> dict[str, Any]:
    if created_dt is None:
        created_dt = datetime.now(timezone.utc)
    elif created_dt.tzinfo is None:
        created_dt = created_dt.replace(tzinfo=timezone.utc)
    else:
        created_dt = created_dt.astimezone(timezone.utc)
    backup_dir.mkdir(parents=True, exist_ok=True)
    created_iso = created_dt.isoformat()
    stamp = created_dt.strftime("%Y%m%dT%H%M%SZ")
    filename = f"mendicant-backup-{stamp}-{secrets.token_hex(3)}.zip"
    final_zip = backup_dir / filename

    staging_dir = Path(tempfile.mkdtemp(prefix=".staging-", dir=str(backup_dir)))
    try:
        snapshot_db = staging_dir / "mendicant.db"
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)) as src:
            with closing(sqlite3.connect(str(snapshot_db), timeout=30)) as dst:
                src.backup(dst)
                integrity = dst.execute("PRAGMA integrity_check").fetchone()
                if not integrity or integrity[0] != "ok":
                    raise RuntimeError("online backup snapshot failed integrity_check")
                counts = {}
                for label, table in (("tasks", "engagements"), ("facts", "facts"), ("findings", "findings")):
                    try:
                        counts[label] = int(dst.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0])
                    except sqlite3.Error:
                        counts[label] = 0
                rev_rows = dst.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='alembic_version'"
                ).fetchall()
                rev = (
                    dst.execute("SELECT version_num FROM alembic_version").fetchone()[0]
                    if rev_rows
                    else None
                )

        db_sha = _sha256_file(snapshot_db)
        db_size = snapshot_db.stat().st_size
        try:
            head_rev = _alembic_head_for(f"sqlite+aiosqlite:///{db_path}") or rev or ""
        except Exception:
            head_rev = rev or ""

        files_map: dict[str, dict[str, Any]] = {
            "mendicant.db": {"sha256": db_sha, "size_bytes": db_size, "size": db_size}
        }
        artifact_files: list[tuple[Path, str]] = []
        artifacts_root = (db_path.parent / "artifacts").resolve()
        if artifacts_root.is_dir():
            for art in sorted(artifacts_root.rglob("*")):
                if not art.is_file() or art.is_symlink():
                    continue
                rel = art.relative_to(artifacts_root).as_posix()
                if ".." in rel.split("/"):
                    continue
                data = art.read_bytes()
                arc = f"artifacts/{rel}"
                files_map[arc] = {
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "size_bytes": len(data),
                    "size": len(data),
                }
                artifact_files.append((art, arc))

        manifest = {
            "version": __version__,
            "app_version": __version__,
            "revision": rev or head_rev,
            "alembic_head": head_rev or (rev or ""),
            "created_at": created_iso,
            "counts": counts,
            "files": files_map,
        }
        manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
        manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
        sums_lines = [f"{db_sha}  mendicant.db", f"{manifest_sha}  manifest.json"]
        for arc in sorted(files_map):
            if arc != "mendicant.db":
                sums_lines.append(f"{files_map[arc]['sha256']}  {arc}")
        sums_text = "\n".join(sums_lines) + "\n"

        staging_zip = staging_dir / "bundle.zip"
        with zipfile.ZipFile(staging_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(snapshot_db, arcname="mendicant.db")
            zf.writestr("manifest.json", manifest_bytes)
            zf.writestr("SHA256SUMS", sums_text.encode("utf-8"))
            for art_path, arc in artifact_files:
                zf.write(art_path, arcname=arc)
        os.replace(staging_zip, final_zip)
        return {
            "filename": filename,
            "sha256": _sha256_file(final_zip),
            "size_bytes": final_zip.stat().st_size,
            "created_at": created_iso,
        }
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def _valid_backup_filename(filename: str) -> bool:
    if not filename or ".." in filename or "/" in filename or "\\" in filename:
        return False
    return bool(BACKUP_FILENAME_RE.fullmatch(filename))


@router.post("/api/system/backup")
async def create_backup(request: Request) -> dict[str, Any]:
    sf = get_session_factory(request)
    db_path = database_path_from_session_factory(sf)
    if db_path is None:
        raise APIError(400, "backup_unavailable", "Online backup requires a file-backed SQLite database")
    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    try:
        info = await asyncio.to_thread(_create_backup_archive, db_path, backup_dir)
    except Exception as exc:  # noqa: BLE001
        raise APIError(500, "backup_failed", f"Online backup failed: {type(exc).__name__}") from exc

    async def _audit(session):
        await write_audit(
            session,
            action="backup.created",
            actor=getattr(request.state, "user", {}).get("username", "admin"),
            target_type="backup",
            target_id=info["filename"],
            remote_ip=client_ip(request),
            diff={"filename": info["filename"], "size_bytes": info["size_bytes"]},
            correlation_id=getattr(request.state, "correlation_id", None),
        )

    await run_write_tx(sf, _audit)
    return info


def _find_backup_archive(db_path: Path, filename: str) -> Path | None:
    """Resolve a basename inside backups/ or backups/auto/ without traversal."""
    if not _valid_backup_filename(filename):
        return None
    backups_root = (db_path.resolve().parent / "backups").resolve()
    for parent in (backups_root, (backups_root / "auto").resolve()):
        candidate = (parent / filename).resolve()
        if candidate.parent == parent and candidate.is_file():
            return candidate
    return None


@router.get("/api/backups")
async def list_backups(request: Request) -> dict[str, Any]:
    from mendicant.maintenance import parse_auto_backup_timestamp

    sf = get_session_factory(request)
    db_path = database_path_from_session_factory(sf)
    backup_dir = (db_path.parent / "backups") if db_path is not None else None
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    if backup_dir is not None and backup_dir.is_dir():
        for scan_dir in (backup_dir, backup_dir / "auto"):
            if not scan_dir.is_dir():
                continue
            for entry in sorted(scan_dir.iterdir(), key=lambda p: p.name, reverse=True):
                if entry.is_file() and not entry.is_symlink() and _valid_backup_filename(entry.name) and entry.name not in seen:
                    seen.add(entry.name)
                    ts = parse_auto_backup_timestamp(entry.name) if "auto" in scan_dir.parts else None
                    created_iso = (
                        ts.isoformat()
                        if ts is not None
                        else datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc).isoformat()
                    )
                    items.append(
                        {
                            "filename": entry.name,
                            "size_bytes": entry.stat().st_size,
                            "created_at": created_iso,
                        }
                    )
    items.sort(key=lambda item: (item["created_at"], item["filename"]), reverse=True)
    return {"items": items, "total": len(items)}


@router.get("/api/backups/{filename}/download")
async def download_backup(filename: str, request: Request) -> FileResponse:
    if not _valid_backup_filename(filename):
        raise APIError(400, "invalid_backup_filename", "Invalid backup archive filename")
    sf = get_session_factory(request)
    db_path = database_path_from_session_factory(sf)
    if db_path is None:
        raise APIError(404, "backup_not_found", "Backup archive not found")
    target = _find_backup_archive(db_path, filename)
    if target is None:
        raise APIError(404, "backup_not_found", "Backup archive not found")

    async def _audit(session):
        await write_audit(
            session,
            action="backup.downloaded",
            actor=getattr(request.state, "user", {}).get("username", "admin"),
            target_type="backup",
            target_id=filename,
            remote_ip=client_ip(request),
            diff={"filename": filename},
            correlation_id=getattr(request.state, "correlation_id", None),
        )

    await run_write_tx(sf, _audit)
    return FileResponse(str(target), media_type="application/zip", filename=filename)


def _safe_zip_member_name(name: str) -> bool:
    from pathlib import PurePosixPath

    if not name or "\\" in name or "\x00" in name:
        return False
    p = PurePosixPath(name)
    if p.is_absolute() or ".." in p.parts:
        return False
    if name in ("mendicant.db", "manifest.json", "SHA256SUMS"):
        return True
    return name.startswith("artifacts/") and len(p.parts) >= 2


def _read_zip_member_capped(zf: zipfile.ZipFile, member: str, limit: int) -> bytes:
    """Read a zip member with a hard byte cap (H-04 hardening).

    ``zf.read`` trusts the archive and will decompress unbounded data, so
    control-file reads (manifest.json, SHA256SUMS) are streamed through a
    cap instead of being loaded whole.
    """
    info = zf.getinfo(member)
    if info.file_size > limit:
        raise APIError(400, "invalid_backup_archive", f"Archive control file too large: {member}")
    out = bytearray()
    with zf.open(member, "r") as src:
        while True:
            chunk = src.read(64 * 1024)
            if not chunk:
                break
            out.extend(chunk)
            if len(out) > limit:
                raise APIError(400, "invalid_backup_archive", f"Archive control file too large: {member}")
    return bytes(out)


def _validate_restore_plan(
    zf: zipfile.ZipFile,
    names: list[str],
    files_map: dict[str, Any] | None,
    backup_dir: Path,
) -> list[tuple[str, int]]:
    """H-04: validate every extractable member BEFORE anything is written.

    The old restore streamed each member to disk and only then compared
    manifest sizes/hashes, so a crafted archive with a huge declared
    ``ZipInfo.file_size`` or a compression bomb could exhaust disk before
    any validation ran. This helper enforces, per member:

    - manifest.json declares a ``size_bytes``/``size`` that is a non-negative
      int (report requirement: present for every extracted member),
    - the zip central-directory size agrees with the manifest declaration,
    - the member fits ``MAX_RESTORE_MEMBER_BYTES``,

    then enforces the cumulative uncompressed bound and available disk space
    (``shutil.disk_usage``) before the handler touches the filesystem.

    Returns the extraction plan ``[(member, declared_size), ...]``.
    """
    plan: list[tuple[str, int]] = []
    total_declared = 0
    for member in names:
        if member in ("manifest.json", "SHA256SUMS"):
            continue
        info = zf.getinfo(member)
        expected = files_map.get(member) if isinstance(files_map, dict) else None
        declared = None
        if isinstance(expected, dict):
            declared = expected.get("size_bytes", expected.get("size"))
        if declared is None or not isinstance(declared, int) or isinstance(declared, bool) or declared < 0:
            raise APIError(
                400, "invalid_backup_manifest", f"manifest.json missing or invalid size for {member}"
            )
        if info.file_size != declared:
            raise APIError(
                400, "backup_integrity_failed", f"Archive size disagrees with manifest for {member}"
            )
        if declared > MAX_RESTORE_MEMBER_BYTES:
            raise APIError(413, "member_too_large", f"Backup member exceeds per-member limit: {member}")
        total_declared += declared
        plan.append((member, declared))
    if total_declared > MAX_RESTORE_TOTAL_BYTES:
        raise APIError(413, "archive_too_large", "Backup uncompressed size exceeds restore limit")
    free_bytes = shutil.disk_usage(str(backup_dir)).free
    if total_declared > free_bytes:
        raise APIError(507, "insufficient_disk_space", "Not enough disk space to extract this backup")
    return plan


def _copy_member_capped(zf: zipfile.ZipFile, member: str, dest: Path, declared: int) -> None:
    """Stream one zip member to ``dest``, aborting past ``declared`` bytes.

    Defense in depth for H-04: ``zipfile`` trusts the central directory, so a
    crafted member can decompress to more than its declared ``file_size``.
    The chunked copy enforces the manifest-declared bound during extraction
    rather than only after the fact.
    """
    written = 0
    with zf.open(member, "r") as src, open(dest, "wb") as dst:
        while True:
            chunk = src.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > declared:
                raise APIError(
                    400, "backup_integrity_failed", f"Member expanded beyond declared size: {member}"
                )
            dst.write(chunk)


@router.post("/api/system/restore")
async def restore_backup(
    request: Request,
    body: dict[str, Any] = Body(...),
) -> dict[str, Any]:
    """Verified online restore from a server-side backup archive (M2, F12).

    Verifies manifest + SHA256SUMS + per-blob hashes and DB integrity/FK checks
    before touching the live database. Requires ``confirm: true`` and refuses
    while tasks are running/starting/pausing. Writes a pre-restore safety backup
    first, then atomically swaps the DB file and restores artifact blobs.
    """
    confirm = body.get("confirm")
    if confirm is not True:
        raise APIError(400, "restore_confirmation_required", "Restoring overwrites the live database; pass confirm=true")
    filename = body.get("filename")
    if not isinstance(filename, str) or not _valid_backup_filename(filename):
        raise APIError(400, "invalid_backup_filename", "Invalid backup archive filename")

    sf = get_session_factory(request)
    db_path = database_path_from_session_factory(sf)
    if db_path is None:
        raise APIError(400, "restore_unavailable", "Online restore requires a file-backed SQLite database")
    db_path = db_path.resolve()
    archive_path = _find_backup_archive(db_path, filename)
    if archive_path is None:
        raise APIError(404, "backup_not_found", "Backup archive not found")
    backup_dir = archive_path.parent

    async def _running_count(session) -> int:
        return int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(Engagement)
                    .where(Engagement.status.in_(("running", "starting", "pausing")))
                )
            ).scalar_one()
        )

    running = await run_read_tx(sf, _running_count)
    if running > 0:
        raise APIError(
            409,
            "active_tasks_running",
            f"{running} task(s) are running or starting; stop them before restoring",
        )

    staging_dir = Path(tempfile.mkdtemp(prefix=".restore-", dir=str(backup_dir)))
    try:
        try:
            zf_ctx = zipfile.ZipFile(archive_path, "r")
        except zipfile.BadZipFile as exc:
            raise APIError(400, "invalid_backup_archive", "Backup file is not a valid zip archive") from exc

        with zf_ctx as zf:
            names = zf.namelist()
            if len(names) != len(set(names)):
                raise APIError(400, "invalid_backup_archive", "Backup archive contains duplicate entries")
            for n in names:
                if not _safe_zip_member_name(n):
                    raise APIError(400, "unsafe_archive_member", "Backup archive contains an unsafe path")
            if "mendicant.db" not in names or "manifest.json" not in names:
                raise APIError(400, "invalid_backup_archive", "Backup archive missing mendicant.db or manifest.json")
            # H-04: control files are read through a byte cap (zf.read would
            # decompress unbounded data); the manifest's declared per-member
            # sizes are then validated BEFORE anything is extracted.
            manifest_raw = _read_zip_member_capped(zf, "manifest.json", MAX_CONTROL_FILE_BYTES)
            try:
                manifest = json.loads(manifest_raw.decode("utf-8"))
            except Exception as exc:
                raise APIError(400, "invalid_backup_manifest", "manifest.json is invalid JSON") from exc
            files_map = manifest.get("files") if isinstance(manifest, dict) else None
            if not isinstance(files_map, dict) or not isinstance(files_map.get("mendicant.db"), dict):
                raise APIError(400, "invalid_backup_manifest", "manifest.json missing files.mendicant.db")

            sums_map: dict[str, str] = {}
            if "SHA256SUMS" in names:
                sums_raw = _read_zip_member_capped(zf, "SHA256SUMS", MAX_CONTROL_FILE_BYTES)
                for line in sums_raw.decode("utf-8", errors="replace").splitlines():
                    parts = line.strip().split(None, 1)
                    if len(parts) == 2:
                        sums_map[parts[1].lstrip("*")] = parts[0].lower()

            plan = _validate_restore_plan(zf, names, files_map, backup_dir)
            extracted: list[tuple[Path, str, str, int]] = []
            for member, declared in plan:
                dest = staging_dir / member
                dest.parent.mkdir(parents=True, exist_ok=True)
                # H-04: capped streaming copy -- aborts if the member expands
                # past its declared size instead of filling the disk first.
                _copy_member_capped(zf, member, dest, declared)
                data_sha = _sha256_file(dest)
                size = dest.stat().st_size
                expected = files_map.get(member)
                exp_sha = str((expected or {}).get("sha256") or "").lower()
                if not exp_sha or data_sha != exp_sha:
                    raise APIError(400, "backup_integrity_failed", f"SHA-256 mismatch for {member}")
                exp_size = (expected or {}).get("size_bytes", (expected or {}).get("size"))
                if exp_size is not None and int(exp_size) != size:
                    raise APIError(400, "backup_integrity_failed", f"Size mismatch for {member}")
                if member in sums_map and sums_map[member] != data_sha:
                    raise APIError(400, "backup_integrity_failed", f"SHA256SUMS mismatch for {member}")
                extracted.append((dest, member, data_sha, size))

            sums_manifest_sha = sums_map.get("manifest.json")
            if sums_manifest_sha:
                man_sha = hashlib.sha256(manifest_raw).hexdigest()
                if man_sha != sums_manifest_sha:
                    raise APIError(400, "backup_integrity_failed", "SHA256SUMS mismatch for manifest.json")

        staged_db = staging_dir / "mendicant.db"
        with closing(sqlite3.connect(f"file:{staged_db}?mode=ro", uri=True, timeout=30)) as con:
            integ = con.execute("PRAGMA integrity_check").fetchone()[0]
            fk_rows = con.execute("PRAGMA foreign_key_check").fetchall()
        if integ != "ok" or fk_rows:
            raise APIError(400, "backup_db_integrity_failed", f"Backup DB failed integrity checks: {integ}, fk={len(fk_rows)}")

        # Pre-restore safety snapshot of current DB + artifacts.
        pre_info = await asyncio.to_thread(_create_backup_archive, db_path, backup_dir)

        engine = getattr(request.app.state, "engine", None) or (getattr(sf, "kw", {}) or {}).get("bind")
        if engine is not None and hasattr(engine, "dispose"):
            await engine.dispose()
        for suffix in ("-wal", "-shm"):
            stale = Path(str(db_path) + suffix)
            if stale.exists():
                stale.unlink()

        os.replace(staged_db, db_path)
        os.chmod(db_path, 0o600)

        artifacts_restored = 0
        artifacts_root = (db_path.parent / "artifacts").resolve()
        for dest, member, data_sha, _size in extracted:
            if not member.startswith("artifacts/"):
                continue
            rel = Path(member[len("artifacts/") :])
            target = (artifacts_root / rel).resolve()
            if not target.is_relative_to(artifacts_root):
                raise APIError(400, "unsafe_archive_member", "Artifact path escapes root")
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp_target = target.with_name(target.name + f".restore-{secrets.token_hex(4)}")
            shutil.copy2(dest, tmp_target)
            if _sha256_file(tmp_target) != data_sha:
                tmp_target.unlink(missing_ok=True)
                raise APIError(500, "restore_blob_write_failed", "Written artifact blob failed verification")
            os.replace(tmp_target, target)
            artifacts_restored += 1

        from mendicant.db.migrate import upgrade_database

        await asyncio.to_thread(upgrade_database, str(db_path))
        with closing(sqlite3.connect(str(db_path), timeout=30)) as con:
            post_integ = con.execute("PRAGMA integrity_check").fetchone()[0]
            post_fk = con.execute("PRAGMA foreign_key_check").fetchall()
        if post_integ != "ok" or post_fk:
            raise APIError(500, "restore_post_check_failed", "Restored DB failed post-migration integrity checks")

        engine2 = getattr(request.app.state, "engine", None) or (getattr(sf, "kw", {}) or {}).get("bind")
        if engine2 is not None and hasattr(engine2, "dispose"):
            await engine2.dispose()

        async def _audit_tx(session):
            await write_audit(
                session,
                action="backup.restored",
                actor=getattr(request.state, "user", {}).get("username", "admin") if isinstance(getattr(request.state, "user", None), dict) else "admin",
                target_type="backup",
                target_id=filename,
                remote_ip=client_ip(request),
                diff={"filename": filename, "pre_restore_backup": pre_info["filename"], "artifacts_restored": artifacts_restored},
                correlation_id=getattr(request.state, "correlation_id", None),
            )

        await run_write_tx(sf, _audit_tx)
        return {
            "ok": True,
            "restored": True,
            "from_backup": filename,
            "pre_restore_backup": pre_info["filename"],
            "integrity_check": post_integ,
            "artifacts_restored": artifacts_restored,
        }
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


@router.get("/api/metrics")
async def get_metrics(request: Request) -> dict[str, Any]:
    sf = get_session_factory(request)
    db_path = database_path_from_session_factory(sf)
    db_size = db_path.stat().st_size if db_path is not None and db_path.exists() else 0
    wal_path = Path(str(db_path) + "-wal") if db_path is not None else None
    wal_size = wal_path.stat().st_size if wal_path is not None and wal_path.exists() else 0
    now = datetime.now(timezone.utc)

    async def _q(session):
        active_leases = int(
            (
                await session.execute(
                    select(func.count()).select_from(RuntimeLease).where(RuntimeLease.expires_at > now)
                )
            ).scalar_one()
        )
        running_tasks = int(
            (
                await session.execute(
                    select(func.count()).select_from(Engagement).where(Engagement.status == "running")
                )
            ).scalar_one()
        )
        return active_leases, running_tasks

    active_leases, running_tasks = await run_read_tx(sf, _q)
    return {
        "tx_stats": tx_stats(),
        "db_size_bytes": db_size,
        "wal_size_bytes": wal_size,
        "active_leases": active_leases,
        "running_tasks": running_tasks,
        "broker_generation": get_broker().generation,
    }


@router.get("/api/system/logs")
async def get_system_logs(
    request: Request,
    lines: int = Query(default=200, ge=1, le=2000),
    level: str = "",
    q: str = "",
) -> dict[str, Any]:
    data_dir = get_data_dir_from_session_factory(request.app.state.session_factory)
    log_path = data_dir / "logs" / "app.log"
    items: list[str] = []
    if log_path.is_file():
        content = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in content[-lines:]:
            if level and level.upper() not in line.upper():
                continue
            if q and q.lower() not in line.lower():
                continue
            items.append(redact_text(line))
    return {"items": items}


@router.get("/api/meta/about")
async def meta_about() -> dict[str, Any]:
    return {
        "name": "Mendicant",
        "license": "AGPL-3.0-only",
        "version": __version__,
        "notices": "NOTICE.md",
    }


@router.get("/api/settings/public-ui")
async def get_public_ui_settings(request: Request) -> dict[str, Any]:
    values = await get_system_settings(request)
    from mendicant import __version__

    return {
        "brand_name": values.get("brand_name") or "Mendicant",
        "version": __version__,
        "theme": values.get("theme") or "light",
    }


@router.get("/api/tools/catalog")
async def get_tools_catalog(request: Request) -> dict[str, Any]:
    from mendicant.armory.catalog import CATEGORIES, TOOLS

    items = [
        {
            "id": t.id,
            "name": t.name,
            "category_id": t.category_id,
            "description": t.description,
            "executables": list(t.executables),
        }
        for t in TOOLS
    ]
    from mendicant.armory.image_manifests import load_manifest, manifest_binary_inventory

    orch = getattr(request.app.state, "sandbox_orchestrator", None)
    image = getattr(orch, "default_image", None) or "mendicant/sandbox:0.2.0a1"
    manifest = load_manifest(image)
    installed = manifest_binary_inventory(image)
    return {
        "items": items,
        "categories": [{"id": c.id, "name": c.name, "description": c.description} for c in CATEGORIES],
        "binary_installed": installed,
        "image": image,
        "manifest_version": manifest.get("manifest_version") if manifest else None,
        "source": "manifest" if manifest else "unavailable",
    }
