"""Artifact metadata + blob/volume storage with SHA-256 integrity (PRD 7.6)."""

from __future__ import annotations

import hashlib
import os
import tempfile
import uuid
import zlib
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.db.models import Artifact, ArtifactBlob

TEXT_MIME_PREFIXES = ("text/",)
TEXT_MIME_EXACT = {
    "application/json",
    "application/ld+json",
    "application/xml",
    "application/xhtml+xml",
    "application/javascript",
    "application/x-javascript",
    "application/x-ndjson",
    "application/yaml",
    "application/x-yaml",
}

DB_COMPRESSED_MAX = 512 * 1024
DB_RAW_MAX = 8 * 1024 * 1024


def default_artifact_root() -> Path:
    configured = os.environ.get("MENDICANT_ARTIFACT_DIR")
    if configured:
        root = Path(configured).expanduser().resolve()
    else:
        from mendicant.db.base import default_data_dir

        root = (default_data_dir() / "artifacts").resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        root.chmod(0o700)
    except OSError:
        pass
    return root


def _is_text_like(raw: bytes, mime_type: str) -> bool:
    mt = (mime_type or "").split(";", 1)[0].strip().lower()
    if mt.startswith(TEXT_MIME_PREFIXES) or mt in TEXT_MIME_EXACT or mt.endswith("+json") or mt.endswith("+xml"):
        return True
    sample = raw[:8192]
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


async def save_artifact(
    session: AsyncSession,
    content: bytes | str,
    *,
    engagement_id: str | None = None,
    kind: str = "tool_output",
    filename: str | None = None,
    mime_type: str = "application/octet-stream",
    contains_sensitive: bool = False,
    redacted: bool = False,
    retention_class: str = "standard",
    artifact_root: Path | None = None,
) -> Artifact:
    """Insert an artifact (and blob or volume file) into the current session.

    Does not commit: the caller's short transaction commits both metadata and
    blob atomically. Volume files are written atomically before row flush.
    """
    raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
    sha256 = hashlib.sha256(raw).hexdigest()
    text_like = _is_text_like(raw, mime_type)
    if text_like:
        stored_bytes = zlib.compress(raw, level=6)
        encoding = "zlib"
    else:
        stored_bytes = raw
        encoding = "identity"

    artifact_id = str(uuid.uuid4())
    use_db = (
        len(stored_bytes) <= DB_COMPRESSED_MAX
        and len(raw) <= DB_RAW_MAX
    )
    artifact = Artifact(
        id=artifact_id,
        engagement_id=engagement_id,
        kind=kind,
        filename=filename,
        mime_type=mime_type or "application/octet-stream",
        sha256=sha256,
        size_bytes=len(raw),
        compressed_size=len(stored_bytes) if encoding == "zlib" else None,
        encoding=encoding,
        storage="db" if use_db else "volume",
        storage_uri=None,
        contains_sensitive=bool(contains_sensitive),
        redacted=bool(redacted),
        retention_class=retention_class,
    )
    if use_db:
        session.add(artifact)
        session.add(ArtifactBlob(artifact_id=artifact_id, data=stored_bytes))
    else:
        root = (artifact_root or default_artifact_root()).resolve()
        eng_key = engagement_id if engagement_id else "_standalone"
        rel_dir = Path(eng_key) / "artifacts" / sha256[:2]
        suffix = ".zlib" if encoding == "zlib" else ".bin"
        rel_path = rel_dir / f"{artifact_id}{suffix}"
        target_dir = (root / rel_dir).resolve()
        if not target_dir.is_relative_to(root):
            raise ValueError("artifact engagement path escapes root")
        target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp_name = tempfile.mkstemp(prefix=".artifact-", dir=str(target_dir))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(stored_bytes)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, target_dir / f"{artifact_id}{suffix}")
        finally:
            tmp_path = Path(tmp_name)
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
        artifact.storage_uri = rel_path.as_posix()
        session.add(artifact)

    await session.flush()
    return artifact


async def read_artifact_bytes(
    session: AsyncSession,
    artifact_id: str,
    *,
    artifact_root: Path | None = None,
) -> bytes:
    """Read and decompress artifact content, verifying raw SHA-256."""
    artifact = await session.get(Artifact, artifact_id)
    if artifact is None:
        raise KeyError(f"artifact not found: {artifact_id}")
    if artifact.storage == "db":
        blob = await session.get(ArtifactBlob, artifact_id)
        if blob is None:
            raise ValueError(f"artifact blob missing: {artifact_id}")
        stored = bytes(blob.data)
    elif artifact.storage == "volume":
        root = (artifact_root or default_artifact_root()).resolve()
        rel = Path(artifact.storage_uri or "")
        target = (root / rel).resolve()
        if not rel.parts or rel.is_absolute() or not target.is_relative_to(root):
            raise ValueError("artifact storage_uri escapes root")
        stored = target.read_bytes()
    else:
        raise ValueError(f"unknown artifact storage mode: {artifact.storage}")

    if artifact.encoding == "zlib":
        raw = zlib.decompress(stored)
    elif artifact.encoding == "identity":
        raw = stored
    else:
        raise ValueError(f"unknown artifact encoding: {artifact.encoding}")
    if hashlib.sha256(raw).hexdigest() != artifact.sha256:
        raise ValueError(f"artifact sha256 verification failed for {artifact_id}")
    return raw
