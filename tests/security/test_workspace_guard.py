"""H-03 regression tests: workspace .artifacts guard + symlink-delete semantics.

Covers the two H-03 fixes from the security review report:
- download_workspace_file now runs the internal-path guard (it previously
  skipped it), and all three handlers reject targets whose RESOLVED path lands
  under the protected ``.artifacts`` dir -- catching symlink indirection that
  the raw first-component check misses.
- delete_workspace_file operates on the UNRESOLVED leaf, so deleting a symlink
  removes the symlink itself rather than its target.

The router handlers need full FastAPI/session test infrastructure (none exists
in this repo yet), so these tests pin the security helpers directly and verify
the leaf-unlink semantics at the filesystem level.
"""
from __future__ import annotations

import pytest

from mendicant.api.errors import APIError
from mendicant.api.routers.workspace import _check_not_internal, _check_resolved_not_internal


def test_h03_check_not_internal_raw():
    with pytest.raises(APIError):
        _check_not_internal(".artifacts/secret")
    with pytest.raises(APIError):
        _check_not_internal(".artifacts")
    # Ordinary paths pass.
    _check_not_internal("normal.txt")
    _check_not_internal("subdir/file.txt")


def test_h03_resolved_guard_rejects_artifacts_target(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    artifacts = root / ".artifacts"
    artifacts.mkdir()
    secret = artifacts / "secret.txt"
    secret.write_text("s")
    with pytest.raises(APIError):
        _check_resolved_not_internal(root, secret)


def test_h03_resolved_guard_allows_normal_target(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    normal = root / "file.txt"
    normal.write_text("x")
    _check_resolved_not_internal(root, normal)  # no raise


def test_h03_resolved_guard_catches_symlink_indirection(tmp_path):
    """A symlink whose RESOLVED target is under .artifacts must be rejected,
    even though the raw path's first component is not .artifacts."""
    root = tmp_path / "ws"
    root.mkdir()
    artifacts = root / ".artifacts"
    artifacts.mkdir()
    secret = artifacts / "secret.txt"
    secret.write_text("s")
    link = root / "innocent.txt"
    link.symlink_to(secret)
    # The raw first component is "innocent.txt" (passes the raw check)...
    _check_not_internal("innocent.txt")
    # ...but the resolved target is under .artifacts -> rejected.
    resolved = link.resolve()
    with pytest.raises(APIError):
        _check_resolved_not_internal(root, resolved)


def test_h03_delete_symlink_removes_link_not_target(tmp_path):
    """Filesystem-level check of the leaf-unlink semantics the delete handler
    now uses: unlinking a symlink removes the link and leaves the target."""
    root = tmp_path / "ws"
    root.mkdir()
    target = root / "real.txt"
    target.write_text("data")
    link = root / "link.txt"
    link.symlink_to(target)

    # Mirror the handler: leaf = root / path, and a symlink leaf is unlinked.
    leaf = root / "link.txt"
    assert leaf.is_symlink()
    leaf.unlink()
    assert not leaf.exists() and not leaf.is_symlink()  # link is gone
    assert target.exists() and target.read_text() == "data"  # target intact


def test_h03_delete_regular_file_still_works(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    f = root / "file.txt"
    f.write_text("x")
    leaf = root / "file.txt"
    assert not leaf.is_symlink()
    assert leaf.is_file()
    leaf.unlink()
    assert not f.exists()