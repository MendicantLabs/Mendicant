"""Safe per-engagement workspace listing, download, upload, and delete routes."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from fastapi import APIRouter, File, Query, Request, UploadFile
from fastapi.responses import FileResponse

from mendicant.api.deps import get_session_factory, write_audit
from mendicant.api.errors import APIError
from mendicant.db.models import Engagement
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.tools.executors import data_dir_for_session_factory, workspace_root_for

router = APIRouter()

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_UPLOAD_CONTENT_LENGTH = MAX_UPLOAD_BYTES + 64 * 1024
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024


async def _workspace_root(request: Request, task_id: str | None) -> tuple[Path, str]:
    sf = get_session_factory(request)
    data_dir = data_dir_for_session_factory(sf)
    if task_id is None or task_id in ("", "standalone"):
        return workspace_root_for(None, data_dir), "standalone"
    row = await run_read_tx(sf, lambda s: s.get(Engagement, task_id))
    if row is None:
        raise APIError(404, "task_not_found", "Task not found")
    return workspace_root_for(task_id, data_dir), task_id


def _resolve_inside(root: Path, rel: str, *, allow_empty: bool = False) -> Path:
    raw = (rel or "").strip()
    if not raw:
        if allow_empty:
            target = root.resolve()
            return target
        raise APIError(400, "path_traversal", "path must be a non-empty relative path")
    p = Path(raw)
    if p.is_absolute():
        raise APIError(400, "path_traversal", "absolute paths are not allowed")
    try:
        target = (root / p).resolve()
    except (OSError, RuntimeError) as exc:
        raise APIError(400, "path_traversal", "invalid or escaping path") from exc
    root_res = root.resolve()
    if target == root_res:
        if allow_empty:
            return target
        raise APIError(400, "path_traversal", "path must reference an item inside the workspace")
    if not target.is_relative_to(root_res):
        raise APIError(400, "path_traversal", "path escapes workspace root")
    return target


def _check_not_internal(rel_path: str) -> None:
    parts = Path(rel_path).parts
    if parts and parts[0] == ".artifacts":
        raise APIError(400, "protected_path", "operations on .artifacts are not permitted")


def _check_resolved_not_internal(root: Path, target: Path) -> None:
    """H-03: reject a target that RESOLVES under the protected ``.artifacts`` dir.

    ``_check_not_internal`` only inspects the first component of the *raw*
    relative path, so a symlink inside the workspace pointing at
    ``.artifacts/...`` slips past it. Comparing the resolved target's
    workspace-relative path catches that indirection. ``target`` must already
    have been validated to lie inside ``root`` by ``_resolve_inside``.
    """
    root_res = root.resolve()
    try:
        rel = target.relative_to(root_res)
    except ValueError:
        # _resolve_inside already rejects escapes; fail closed regardless.
        raise APIError(400, "path_traversal", "resolved path escapes workspace root")
    if rel.parts and rel.parts[0] == ".artifacts":
        raise APIError(400, "protected_path", "operations on .artifacts are not permitted")


@router.get("/api/workspace")
async def list_workspace(
    request: Request,
    task_id: str | None = None,
    show_internal: bool = False,
) -> dict:
    root, label = await _workspace_root(request, task_id)
    root_res = root.resolve()
    entries: list[tuple[str, Path]] = []
    # Depth-limited walk without following symlinks out of the root.
    stack: list[tuple[Path, int]] = [(root_res, 1)]
    while stack and len(entries) < 5000:
        current, depth = stack.pop()
        try:
            children = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for child in children:
            if not show_internal and child.name == ".artifacts" and depth == 1:
                continue
            if len(entries) >= 5000:
                break
            try:
                resolved = child.resolve()
                if not resolved.is_relative_to(root_res):
                    continue
                rel_posix = child.relative_to(root_res).as_posix()
            except (OSError, ValueError):
                continue
            entries.append((rel_posix, child))
            if child.is_dir() and not child.is_symlink() and depth < 4:
                stack.append((child, depth + 1))
    items = []
    for rel_posix, child in sorted(entries, key=lambda pair: pair[0]):
        try:
            st = child.stat()
            is_dir = child.is_dir()
        except OSError:
            continue
        items.append(
            {
                "path": rel_posix,
                "name": child.name,
                "is_dir": is_dir,
                "size": 0 if is_dir else st.st_size,
                "mtime": st.st_mtime,
            }
        )
    return {"items": items, "total": len(items), "root": label}


@router.get("/api/workspace/file")
async def download_workspace_file(request: Request, task_id: str | None = None, path: str = Query(...)):
    root, _ = await _workspace_root(request, task_id)
    # H-03: download previously skipped the internal-path guard entirely;
    # check the raw path AND the resolved target (symlink indirection).
    _check_not_internal(path or "")
    target = _resolve_inside(root, path)
    _check_resolved_not_internal(root, target)
    if not target.exists() or not target.is_file():
        raise APIError(404, "workspace_file_not_found", "Workspace file not found")
    try:
        size = target.stat().st_size
    except OSError as exc:
        raise APIError(404, "workspace_file_not_found", "Workspace file not readable") from exc
    if size > MAX_DOWNLOAD_BYTES:
        raise APIError(413, "file_too_large", "File exceeds 200 MB download limit")
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", target.name) or "download.bin"
    suffix = target.suffix.lower()
    media_type = "text/plain" if suffix in (".txt", ".md", ".log") else "application/octet-stream"
    return FileResponse(
        path=str(target),
        media_type=media_type,
        filename=safe_name,
        content_disposition_type="attachment",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.post("/api/workspace/upload")
async def upload_workspace_file(
    request: Request,
    task_id: str | None = None,
    path: str = "",
    file: UploadFile = File(...),
) -> dict:
    sf = get_session_factory(request)
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_UPLOAD_CONTENT_LENGTH:
                raise APIError(413, "file_too_large", "Upload exceeds 50 MB limit")
        except ValueError:
            pass
    root, label = await _workspace_root(request, task_id)
    rel_dir = path or ""
    if rel_dir:
        _check_not_internal(rel_dir)
    parent = _resolve_inside(root, rel_dir, allow_empty=True)
    parent_rel = parent.relative_to(root.resolve())
    if parent_rel.parts and parent_rel.parts[0] == ".artifacts":
        raise APIError(400, "protected_path", "Cannot upload into .artifacts")
    safe_name = Path(file.filename or "upload.bin").name
    if safe_name in ("", ".", ".."):
        safe_name = "upload.bin"
    dest = _resolve_inside(root, (rel_dir.rstrip("/") + "/" if rel_dir else "") + safe_name)
    # H-03: resolved-target guard (the parent check above catches rel_dir
    # symlink indirection; this also covers the final component).
    _check_resolved_not_internal(root, dest)
    parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    size = 0
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".upload-", dir=str(parent))
        with os.fdopen(fd, "wb") as fh:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise APIError(413, "file_too_large", "Upload exceeds 50 MB limit")
                fh.write(chunk)
            fh.flush()
        os.chmod(tmp_name, 0o640)
        os.replace(tmp_name, dest)
        tmp_name = None
    except APIError:
        if tmp_name:
            Path(tmp_name).unlink(missing_ok=True)
        raise
    except Exception as exc:
        if tmp_name:
            Path(tmp_name).unlink(missing_ok=True)
        raise APIError(500, "upload_failed", f"Upload failed: {type(exc).__name__}") from exc
    finally:
        await file.close()
    rel_dest = dest.relative_to(root.resolve()).as_posix()

    async def _audit(session):
        await write_audit(
            session,
            action="workspace.upload",
            target_type="engagement",
            target_id=task_id if label != "standalone" else None,
            diff={"path": rel_dest, "size": size},
        )

    await run_write_tx(sf, _audit)
    return {"ok": True, "path": rel_dest, "size": size}


@router.delete("/api/workspace/file")
async def delete_workspace_file(request: Request, task_id: str | None = None, path: str = Query(...)) -> dict:
    sf = get_session_factory(request)
    root, label = await _workspace_root(request, task_id)
    _check_not_internal(path or "")
    # Validate the RESOLVED target stays inside the workspace and outside
    # .artifacts (catches symlink indirection). H-03.
    target = _resolve_inside(root, path)
    _check_resolved_not_internal(root, target)
    # H-03: operate on the UNRESOLVED leaf so deleting a symlink removes the
    # symlink itself rather than its target. `path` is a safe relative path
    # here (_resolve_inside rejected absolute/escaping components), so
    # `root / path` is the leaf entry inside the workspace.
    leaf = root / path
    if not leaf.exists() and not leaf.is_symlink():
        raise APIError(404, "workspace_file_not_found", "Workspace file not found")
    if leaf.is_symlink():
        leaf.unlink()  # remove the link, not what it points at
    elif leaf.is_dir():
        raise APIError(400, "directory_delete_refused", "Directory deletion is not allowed")
    else:
        leaf.unlink()
    rel_deleted = leaf.relative_to(root).as_posix()

    async def _audit(session):
        await write_audit(
            session,
            action="workspace.delete",
            target_type="engagement",
            target_id=task_id if label != "standalone" else None,
            diff={"path": rel_deleted},
        )

    await run_write_tx(sf, _audit)
    return {"deleted": True}
