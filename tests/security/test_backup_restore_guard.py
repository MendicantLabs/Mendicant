"""H-04 regression tests: backup-restore extraction resource bounds.

The report's H-04 concern: the restore endpoint streamed each zip member to
disk (``shutil.copyfileobj``) and only compared manifest sizes/hashes AFTER
extraction, so a crafted archive with a huge declared ``ZipInfo.file_size``
or a compression bomb could exhaust disk before any validation ran.

The remediation moves validation BEFORE extraction and caps the writes:
- ``_validate_restore_plan``: every extracted member must declare a
  non-negative int size in manifest.json that agrees with the zip central
  directory, fit the per-member bound, and the cumulative total must fit
  the archive bound plus available disk space (shutil.disk_usage).
- ``_read_zip_member_capped``: control-file reads (manifest.json /
  SHA256SUMS) are byte-capped instead of ``zf.read`` whole.
- ``_copy_member_capped``: extraction streams through a declared-size cap,
  so a member that expands past its declaration aborts mid-copy.

These tests pin the helpers directly with real zip archives (the repo has no
FastAPI test harness for the full endpoint yet).
"""
from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from mendicant.api.errors import APIError
from mendicant.api.routers import system as system_router
from mendicant.api.routers.system import (
    _copy_member_capped,
    _read_zip_member_capped,
    _validate_restore_plan,
)


def _build_backup(tmp_path: Path, db_content: bytes, extra: dict[str, bytes] | None = None,
                  size_key: str = "size_bytes", override_size: int | None = None) -> Path:
    """Create a minimal valid-looking backup zip in tmp_path and return its path."""
    archive = tmp_path / "test-backup.zip"
    files_map: dict[str, dict] = {}
    members = {"mendicant.db": db_content}
    if extra:
        members.update(extra)
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
            declared = override_size if override_size is not None else len(data)
            files_map[name] = {"sha256": hashlib.sha256(data).hexdigest(), size_key: declared}
        manifest = {"files": files_map, "version": 1}
        zf.writestr("manifest.json", json.dumps(manifest).encode())
    return archive


def _open(archive: Path) -> zipfile.ZipFile:
    return zipfile.ZipFile(archive, "r")


def test_h04_valid_plan_accepted(tmp_path):
    archive = _build_backup(tmp_path, b"sqlite-header-payload")
    with _open(archive) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        plan = _validate_restore_plan(zf, zf.namelist(), manifest["files"], tmp_path)
    assert plan == [("mendicant.db", len(b"sqlite-header-payload"))]


def test_h04_missing_declared_size_rejected(tmp_path):
    archive = tmp_path / "test-backup.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("mendicant.db", b"x" * 10)
        zf.writestr("manifest.json", json.dumps({"files": {"mendicant.db": {"sha256": "a" * 64}}}).encode())
    with _open(archive) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        with pytest.raises(APIError) as excinfo:
            _validate_restore_plan(zf, zf.namelist(), manifest["files"], tmp_path)
    assert excinfo.value.code == "invalid_backup_manifest"


def test_h04_size_key_alias_size_also_accepted(tmp_path):
    archive = _build_backup(tmp_path, b"payload", size_key="size")
    with _open(archive) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        plan = _validate_restore_plan(zf, zf.namelist(), manifest["files"], tmp_path)
    assert plan == [("mendicant.db", len(b"payload"))]


def test_h04_manifest_size_disagrees_with_zip(tmp_path):
    # Manifest lies about the size (declares 5, actual 10) -> central
    # directory check must reject before extraction.
    archive = _build_backup(tmp_path, b"x" * 10, override_size=5)
    with _open(archive) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        with pytest.raises(APIError) as excinfo:
            _validate_restore_plan(zf, zf.namelist(), manifest["files"], tmp_path)
    assert excinfo.value.code == "backup_integrity_failed"


@pytest.mark.parametrize("bad_size", [None, -1, True, "10", 1.5])
def test_h04_invalid_declared_size_types_rejected(tmp_path, bad_size):
    archive = tmp_path / "test-backup.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("mendicant.db", b"x" * 10)
        files_map = {"mendicant.db": {"sha256": "b" * 64}}
        if bad_size is not None:
            files_map["mendicant.db"]["size_bytes"] = bad_size
        zf.writestr("manifest.json", json.dumps({"files": files_map}).encode())
    with _open(archive) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        with pytest.raises(APIError) as excinfo:
            _validate_restore_plan(zf, zf.namelist(), manifest["files"], tmp_path)
    assert excinfo.value.code == "invalid_backup_manifest"


def test_h04_member_over_per_member_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(system_router, "MAX_RESTORE_MEMBER_BYTES", 4)
    archive = _build_backup(tmp_path, b"x" * 10)
    with _open(archive) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        with pytest.raises(APIError) as excinfo:
            _validate_restore_plan(zf, zf.namelist(), manifest["files"], tmp_path)
    assert excinfo.value.code == "member_too_large"


def test_h04_cumulative_total_over_limit(tmp_path, monkeypatch):
    # Two 3-byte members; cumulative bound of 4 -> archive_too_large.
    monkeypatch.setattr(system_router, "MAX_RESTORE_TOTAL_BYTES", 4)
    monkeypatch.setattr(system_router, "MAX_RESTORE_MEMBER_BYTES", 1024)
    archive = _build_backup(tmp_path, b"aaa", extra={"artifacts/one.bin": b"bbb"})
    with _open(archive) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        with pytest.raises(APIError) as excinfo:
            _validate_restore_plan(zf, zf.namelist(), manifest["files"], tmp_path)
    assert excinfo.value.code == "archive_too_large"


def test_h04_insufficient_disk_space(tmp_path, monkeypatch):
    # Archive is fine, but the filesystem claims almost no free space.
    import shutil as shutil_mod
    import types

    monkeypatch.setattr(
        shutil_mod, "disk_usage", lambda path: types.SimpleNamespace(total=100, used=99, free=1)
    )
    archive = _build_backup(tmp_path, b"yy" * 100)
    with _open(archive) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        with pytest.raises(APIError) as excinfo:
            _validate_restore_plan(zf, zf.namelist(), manifest["files"], tmp_path)
    assert excinfo.value.code == "insufficient_disk_space"
    assert excinfo.value.status_code == 507


def test_h04_control_file_read_capped(tmp_path, monkeypatch):
    archive = _build_backup(tmp_path, b"payload")
    with _open(archive) as zf:
        # Within cap: returns content.
        data = _read_zip_member_capped(zf, "manifest.json", 1024 * 1024)
        assert data == zf.read("manifest.json")
        # Over cap: rejects instead of decompressing unbounded.
        with pytest.raises(APIError) as excinfo:
            _read_zip_member_capped(zf, "manifest.json", 1)
    assert excinfo.value.code == "invalid_backup_archive"


def test_h04_control_file_rejected_on_declared_size(tmp_path, monkeypatch):
    # Central directory already declares a too-large control file.
    archive = tmp_path / "test-backup.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("manifest.json", b"{" * 100)  # declared 100 bytes
    with _open(archive) as zf:
        with pytest.raises(APIError) as excinfo:
            _read_zip_member_capped(zf, "manifest.json", 10)
    assert excinfo.value.code == "invalid_backup_archive"


def test_h04_capped_copy_writes_exact_member(tmp_path):
    archive = _build_backup(tmp_path, b"hello-world")
    dest = tmp_path / "out.bin"
    with _open(archive) as zf:
        _copy_member_capped(zf, "mendicant.db", dest, len(b"hello-world"))
    assert dest.read_bytes() == b"hello-world"


def test_h04_capped_copy_aborts_beyond_declared(tmp_path):
    # Member actually holds 10 bytes but the plan declares 4 (manifest lies,
    # zip header also lies -> the streaming cap is the last line of defense).
    archive = tmp_path / "test-backup.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("mendicant.db", b"x" * 10)
    dest = tmp_path / "out.bin"
    with _open(archive) as zf:
        with pytest.raises(APIError) as excinfo:
            _copy_member_capped(zf, "mendicant.db", dest, 4)
    assert excinfo.value.code == "backup_integrity_failed"
    assert dest.exists()  # partial file created but handler aborts; staging dir is rmtree'd


def test_h04_plan_skips_control_files(tmp_path):
    archive = _build_backup(tmp_path, b"db", extra={"artifacts/blob.bin": b"blob"})
    with _open(archive) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        plan = _validate_restore_plan(zf, zf.namelist(), manifest["files"], tmp_path)
    members = [m for m, _ in plan]
    assert "manifest.json" not in members
    assert "SHA256SUMS" not in members
    assert set(members) == {"mendicant.db", "artifacts/blob.bin"}