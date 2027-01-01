#!/usr/bin/env python3
"""Stdlib-only offline SQLite + artifact blob backup/restore (M2).

Used by ``backup.sh`` and ``restore.sh`` (on the host or via ``docker compose
exec`` / ``docker compose run`` inside the app container). Uses SQLite's online
``.backup()`` API, verifies SHA-256 for the DB and every evidence blob in
``manifest.json`` and ``SHA256SUMS``, checks ``integrity_check`` and
``foreign_key_check``, and refuses to overwrite a database whose server lock
file is currently flocked by a live server.

Archive filenames match the online API format so an archive produced offline
can also be restored via ``POST /api/system/restore``.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

FILENAME_RE = re.compile(r"^mendicant-backup-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{6}\.zip$")


class OfflineBackupError(Exception):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_member(name: str) -> bool:
    from pathlib import PurePosixPath

    if not name or "\\" in name or "\x00" in name:
        return False
    p = PurePosixPath(name)
    if p.is_absolute() or ".." in p.parts:
        return False
    if name in ("mendicant.db", "manifest.json", "SHA256SUMS"):
        return True
    return name.startswith("artifacts/") and len(p.parts) >= 2


def _assert_db_healthy(db_file: Path) -> tuple[str, int]:
    with closing(sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=30)) as con:
        integrity = str(con.execute("PRAGMA integrity_check").fetchone()[0])
        fk_rows = con.execute("PRAGMA foreign_key_check").fetchall()
    if integrity != "ok" or fk_rows:
        raise OfflineBackupError(f"database integrity failed: integrity={integrity} fk_violations={len(fk_rows)}")
    return integrity, len(fk_rows)


def create_backup(db_path: Path, out_dir: Path, *, artifacts_dir: Path | None = None) -> dict[str, Any]:
    db_path = Path(db_path).resolve()
    if not db_path.is_file():
        raise OfflineBackupError(f"database file does not exist: {db_path}")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)
    art_root = Path(artifacts_dir).resolve() if artifacts_dir is not None else db_path.parent / "artifacts"

    created_dt = datetime.now(timezone.utc)
    stamp = created_dt.strftime("%Y%m%dT%H%M%SZ")
    filename = f"mendicant-backup-{stamp}-{secrets.token_hex(3)}.zip"
    final_zip = out_dir / filename

    staging = Path(tempfile.mkdtemp(prefix=".offline-backup-", dir=str(out_dir)))
    try:
        snap = staging / "mendicant.db"
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=60)) as src:
            with closing(sqlite3.connect(str(snap), timeout=60)) as dst:
                src.backup(dst)
        _assert_db_healthy(snap)
        os.chmod(snap, 0o600)

        files_map: dict[str, dict[str, Any]] = {}
        db_sha = sha256_file(snap)
        files_map["mendicant.db"] = {"sha256": db_sha, "size_bytes": snap.stat().st_size}

        artifact_paths: list[tuple[Path, str]] = []
        if art_root.is_dir():
            for art in sorted(art_root.rglob("*")):
                if not art.is_file() or art.is_symlink():
                    continue
                rel = art.relative_to(art_root).as_posix()
                data = art.read_bytes()
                arc = f"artifacts/{rel}"
                files_map[arc] = {"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}
                artifact_paths.append((art, arc))

        manifest = {
            "format": "mendicant-backup-v1",
            "created_at": created_dt.isoformat(),
            "files": files_map,
        }
        man_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
        man_sha = hashlib.sha256(man_bytes).hexdigest()
        sums_lines = [f"{db_sha}  mendicant.db", f"{man_sha}  manifest.json"]
        for arc in sorted(files_map):
            if arc != "mendicant.db":
                sums_lines.append(f"{files_map[arc]['sha256']}  {arc}")

        tmp_zip = staging / "bundle.zip"
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(snap, arcname="mendicant.db")
            zf.writestr("manifest.json", man_bytes)
            zf.writestr("SHA256SUMS", ("\n".join(sums_lines) + "\n").encode("utf-8"))
            for p, arc in artifact_paths:
                zf.write(p, arcname=arc)

        os.chmod(tmp_zip, 0o600)
        os.replace(tmp_zip, final_zip)
        return {
            "filename": filename,
            "path": str(final_zip),
            "sha256": sha256_file(final_zip),
            "size_bytes": final_zip.stat().st_size,
            "artifacts_included": len(artifact_paths),
            "db_sha256": db_sha,
        }
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _check_server_lock_free(db_path: Path) -> None:
    lock_path = db_path.parent / ".mendicant.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise OfflineBackupError(
                f"database is locked by a running Mendicant server ({lock_path}); stop it before offline restore"
            ) from exc
    finally:
        os.close(fd)


def restore_backup(
    db_path: Path,
    archive: Path,
    *,
    artifacts_dir: Path | None = None,
    backups_dir: Path | None = None,
    check_lock: bool = True,
) -> dict[str, Any]:
    db_path = Path(db_path).resolve()
    archive = Path(archive).resolve()
    art_root = Path(artifacts_dir).resolve() if artifacts_dir is not None else db_path.parent / "artifacts"
    bkp_dir = Path(backups_dir).resolve() if backups_dir is not None else db_path.parent / "backups"
    bkp_dir.mkdir(parents=True, exist_ok=True)

    if check_lock:
        _check_server_lock_free(db_path)

    if not archive.is_file() or not FILENAME_RE.fullmatch(archive.name):
        raise OfflineBackupError(f"invalid backup archive filename: {archive.name}")

    staging = Path(tempfile.mkdtemp(prefix=".offline-restore-", dir=str(bkp_dir)))
    try:
        with zipfile.ZipFile(archive, "r") as zf:
            names = zf.namelist()
            if len(names) != len(set(names)):
                raise OfflineBackupError("archive contains duplicate member names")
            for n in names:
                if not _safe_member(n):
                    raise OfflineBackupError(f"unsafe archive member path: {n}")
            for required in ("mendicant.db", "manifest.json", "SHA256SUMS"):
                if required not in names:
                    raise OfflineBackupError(f"archive missing required member {required}")
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            files_map = manifest.get("files") or {}
            if "mendicant.db" not in files_map:
                raise OfflineBackupError("manifest missing mendicant.db")

            sums: dict[str, str] = {}
            for line in zf.read("SHA256SUMS").decode("utf-8").splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) == 2:
                    sums[parts[1].lstrip("*")] = parts[0].lower()

            blobs: list[tuple[Path, Path, str]] = []
            staged_db = staging / "mendicant.db"
            for member in names:
                if member in ("manifest.json", "SHA256SUMS"):
                    continue
                dest = staging / member
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src, dest.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                sha = sha256_file(dest)
                exp = str((files_map.get(member) or {}).get("sha256") or "").lower()
                if not exp or sha != exp:
                    raise OfflineBackupError(f"SHA-256 mismatch for {member}")
                exp_size = (files_map.get(member) or {}).get("size_bytes")
                if exp_size is not None and int(exp_size) != dest.stat().st_size:
                    raise OfflineBackupError(f"size mismatch for {member}")
                if member in sums and sums[member] != sha:
                    raise OfflineBackupError(f"SHA256SUMS mismatch for {member}")
                if member.startswith("artifacts/"):
                    rel = Path(member[len("artifacts/") :])
                    target = (art_root / rel).resolve()
                    if not target.is_relative_to(art_root):
                        raise OfflineBackupError("artifact path escapes root")
                    blobs.append((dest, target, sha))

        _assert_db_healthy(staged_db)

        pre = None
        if db_path.is_file():
            pre = create_backup(db_path, bkp_dir, artifacts_dir=art_root)

        for suffix in ("-wal", "-shm"):
            Path(str(db_path) + suffix).unlink(missing_ok=True)
        shutil.copyfile(staged_db, db_path.with_suffix(".restore-tmp"))
        os.chmod(db_path.with_suffix(".restore-tmp"), 0o600)
        os.replace(db_path.with_suffix(".restore-tmp"), db_path)

        restored_blobs = 0
        for src_file, target, sha in blobs:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".restore-tmp")
            shutil.copy2(src_file, tmp)
            if sha256_file(tmp) != sha:
                tmp.unlink(missing_ok=True)
                raise OfflineBackupError(f"blob write verification failed: {target}")
            os.replace(tmp, target)
            restored_blobs += 1

        integrity, _ = _assert_db_healthy(db_path)
        return {
            "restored": True,
            "db": str(db_path),
            "db_sha256": sha256_file(db_path),
            "integrity": integrity,
            "artifacts_restored": restored_blobs,
            "pre_restore_backup": pre["filename"] if pre else None,
        }
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mendicant offline backup/restore (stdlib-only)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("backup", help="Create online SQLite snapshot archive")
    b.add_argument("--db", required=True)
    b.add_argument("--out-dir", required=True)
    b.add_argument("--artifacts-dir", default=None)

    r = sub.add_parser("restore", help="Verify and restore from archive (server must be stopped)")
    r.add_argument("--db", required=True)
    r.add_argument("--archive", required=True)
    r.add_argument("--artifacts-dir", default=None)
    r.add_argument("--backups-dir", default=None)
    r.add_argument("--skip-lock-check", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "backup":
            res = create_backup(
                Path(args.db),
                Path(args.out_dir),
                artifacts_dir=Path(args.artifacts_dir) if args.artifacts_dir else None,
            )
        else:
            res = restore_backup(
                Path(args.db),
                Path(args.archive),
                artifacts_dir=Path(args.artifacts_dir) if args.artifacts_dir else None,
                backups_dir=Path(args.backups_dir) if args.backups_dir else None,
                check_lock=not args.skip_lock_check,
            )
        json.dump(res, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    except (OfflineBackupError, OSError, sqlite3.Error, zipfile.BadZipFile, ValueError) as exc:
        json.dump({"error": str(exc)}, sys.stderr, indent=2)
        sys.stderr.write("\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
