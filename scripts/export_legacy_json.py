#!/usr/bin/env python3
"""Standalone read-only exporter for legacy Mendicant JSON files.

Standard library only. Never imports ``mendicant``, never executes on server
startup, and never creates, modifies, moves, or deletes files inside the
source config or data directories.

Sources read:
  - ``<config-dir>/credentials.json``
  - ``<config-dir>/settings.json``
  - ``<data-dir>/sessions/*.json`` (regular non-symlink files with safe IDs)

Outputs written atomically into ``--out``:
  - ``archive.json`` (redacted unless ``--include-secrets``)
  - ``archive.md`` (always redacted, suitable for sharing)
  - ``manifest.json`` (SHA256 of each original source file, timestamps, warnings)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REDACTED = "<redacted>"

SECRET_KEY_PARTS = (
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
    "password",
    "secret",
    "authorization",
    "cookie",
    "session_key",
    "private_key",
)

_INLINE_KEY_RE = re.compile(r"sk-[A-Za-z0-9_-]{8,}")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]{8,}")
_SAFE_STEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


def _is_secret_key(key: str) -> bool:
    normalized = key.lower().replace("-", "_").replace(" ", "_")
    return any(part in normalized for part in SECRET_KEY_PARTS)


def _looks_secret_value(value: str) -> bool:
    stripped = value.strip()
    if len(stripped) >= 10 and stripped.lower().startswith("sk-"):
        return True
    return bool(_INLINE_KEY_RE.search(value) or _BEARER_RE.search(value))


def redact_value(value: Any, include_secrets: bool = False) -> Any:
    """Recursively redact sensitive keys and token-shaped string values."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if not include_secrets and _is_secret_key(name):
                out[name] = REDACTED
            else:
                out[name] = redact_value(item, include_secrets)
        return out
    if isinstance(value, list):
        return [redact_value(item, include_secrets) for item in value]
    if isinstance(value, str) and not include_secrets and _looks_secret_value(value):
        return REDACTED
    return value


def _clean_text(value: Any) -> str:
    """Flatten a value for single-line Markdown bullet rendering (always redacted)."""
    text = "" if value is None else str(value)
    if _looks_secret_value(text):
        return REDACTED
    text = " ".join(text.split())
    if "`" in text:
        text = text.replace("`", "'")
    return text


def _message_preview(message: Any) -> str:
    if not isinstance(message, dict):
        raw = message
        role = "message"
    else:
        role = _clean_text(message.get("role", "message"))
        raw = message.get("content", message.get("text", ""))
    if isinstance(raw, list):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, dict):
                parts.append(str(item.get("text", "")))
            else:
                parts.append(str(item))
        raw = " ".join(parts)
    text = _clean_text(raw)
    if len(text) > 240:
        text = text[:240] + "..."
    return f"- [{role}] {text}" if text else f"- [{role}] (empty)"


def _append_dict_bullets(lines: list[str], data: Any, indent: int = 0) -> None:
    prefix = "  " * indent + "- "
    if not isinstance(data, dict):
        lines.append(prefix + _clean_text(redact_value(data, False)))
        return
    if not data:
        lines.append(prefix + "(empty)")
        return
    for key in sorted(data.keys(), key=str):
        value = data[key]
        if isinstance(value, dict) and value:
            lines.append(f"{prefix}{_clean_text(key)}:")
            _append_dict_bullets(lines, value, indent + 1)
        elif isinstance(value, dict):
            lines.append(f"{prefix}{_clean_text(key)}: (empty)")
        elif isinstance(value, list):
            lines.append(f"{prefix}{_clean_text(key)}: [{len(value)} item(s)]")
        else:
            lines.append(f"{prefix}{_clean_text(key)}: {_clean_text(value)}")


def render_markdown(
    credentials: Any,
    settings: Any,
    sessions: list[dict[str, Any]],
    exported_at: str,
    warnings: list[str],
) -> str:
    """Render archive.md from already-redacted structures (never raw secrets)."""
    lines = [
        "# Mendicant Legacy Archive",
        "",
        f"- Exported at: {exported_at}",
        "- Secrets: redacted (this Markdown file never includes unredacted secrets)",
        "",
        "## Credentials",
        "",
    ]
    if credentials is not None:
        _append_dict_bullets(lines, credentials)
    else:
        lines.append("- No legacy credentials.json found")
    lines.extend(["", "## Settings", ""])
    if settings is not None:
        _append_dict_bullets(lines, settings)
    else:
        lines.append("- No legacy settings.json found")

    lines.extend(["", "## Sessions", ""])
    if not sessions:
        lines.append("- No legacy session files exported")
    for entry in sessions:
        data = entry["data"]
        session_id = entry["session_id"]
        title = _clean_text(data.get("title") or data.get("name") or session_id)
        model = data.get("model")
        if model is None and isinstance(data.get("settings"), dict):
            model = data["settings"].get("model")
        created = data.get("created_at", data.get("created", "unknown"))
        updated = data.get("updated_at", data.get("updated", "unknown"))
        messages = data.get("messages")
        if not isinstance(messages, list):
            messages = data.get("history") if isinstance(data.get("history"), list) else []
        lines.append(f"### {title}")
        lines.append("")
        lines.append(f"- Session ID: {_clean_text(session_id)}")
        lines.append(f"- Created: {_clean_text(created)}")
        lines.append(f"- Updated: {_clean_text(updated)}")
        lines.append(f"- Model: {_clean_text(model) if model is not None else 'unspecified'}")
        lines.append(f"- Message count: {len(messages)}")
        lines.append("- Message previews:")
        if messages:
            for msg in messages[:50]:
                lines.append("  " + _message_preview(redact_value(msg, False)))
            if len(messages) > 50:
                lines.append(f"  - ... ({len(messages) - 50} additional message(s) omitted)")
        else:
            lines.append("  - (none)")
        lines.append("")

    if warnings:
        lines.extend(["## Warnings", ""])
        for warning in warnings:
            lines.append(f"- {_clean_text(warning)}")
        lines.append("")
    return "\n".join(lines)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_regular_file(path: Path) -> tuple[bytes, int, int]:
    """Read file bytes without following symlinks; return (bytes, mtime_ns, size)."""
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        st = os.fstat(fd)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks), st.st_mtime_ns, st.st_size
    finally:
        os.close(fd)


def _atomic_write(directory: Path, filename: str, payload: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=".mendicant-export-", dir=str(directory))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(directory / filename))
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _default_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "mendicant"


def _default_data_dir() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "mendicant"


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="export_legacy_json.py",
        description=(
            "Read-only export of legacy Mendicant JSON files (credentials.json, "
            "settings.json, sessions/*.json) into redacted JSON, Markdown, and a "
            "SHA256 manifest. Source files are never modified. Secrets are "
            "redacted by default."
        ),
    )
    parser.add_argument(
        "--config-dir",
        default=None,
        help="legacy config dir (default: $XDG_CONFIG_HOME/mendicant or ~/.config/mendicant)",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="legacy data dir (default: $XDG_DATA_HOME/mendicant or ~/.local/share/mendicant)",
    )
    parser.add_argument("--out", required=True, help="destination directory for archive outputs (must not be inside a source dir)")
    parser.add_argument(
        "--include-secrets",
        action="store_true",
        help="include raw secret values in archive.json ONLY (archive.md always stays redacted); outputs are written mode 0600",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="allow writing into a non-empty --out directory (never allowed inside source dirs)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit non-zero (1) after writing the archive if any malformed files or warnings were encountered",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    config_root = (
        Path(args.config_dir).expanduser() if args.config_dir else _default_config_dir()
    ).resolve()
    data_root = (
        Path(args.data_dir).expanduser() if args.data_dir else _default_data_dir()
    ).resolve()
    out_dir = Path(args.out).expanduser().resolve()

    # Source safety check runs before creating or writing any output.
    for label, root in (("config", config_root), ("data", data_root)):
        if out_dir == root or root in out_dir.parents:
            print(
                f"error: --out ({out_dir}) must not be equal to or inside the legacy {label} directory ({root})",
                file=sys.stderr,
            )
            return 2

    if out_dir.exists() and not out_dir.is_dir():
        print(f"error: --out ({out_dir}) exists and is not a directory", file=sys.stderr)
        return 2
    if out_dir.is_dir() and not args.force and any(out_dir.iterdir()):
        print(
            f"error: --out ({out_dir}) is not empty; pass --force to write into a non-empty destination",
            file=sys.stderr,
        )
        return 2

    warnings: list[str] = []
    source_blobs: list[tuple[str, Path, bytes, int]] = []

    def collect(path: Path, label: str, is_session: bool = False) -> None:
        try:
            if path.is_symlink():
                msg = f"skipped symlink {label}"
                warnings.append(msg)
                print(f"warning: {msg}", file=sys.stderr)
                return
            if not path.exists():
                return
            if not path.is_file():
                warnings.append(f"skipped non-regular file {label}")
                return
            if is_session and not _SAFE_STEM_RE.fullmatch(path.stem):
                warnings.append(f"skipped unsafe session filename {label}")
                print(f"warning: skipped unsafe session filename {path.name}", file=sys.stderr)
                return
            raw, mtime_ns, _size = _read_regular_file(path)
            source_blobs.append((label, path, raw, mtime_ns))
        except OSError as exc:
            print(f"error: cannot read source file {path}: {exc}", file=sys.stderr)
            raise

    try:
        collect(config_root / "credentials.json", "credentials.json")
        collect(config_root / "settings.json", "settings.json")
        sessions_dir = data_root / "sessions"
        if sessions_dir.is_symlink():
            warnings.append("skipped symlinked sessions directory")
        elif sessions_dir.is_dir():
            for path in sorted(sessions_dir.glob("*.json"), key=lambda p: p.name):
                collect(path, f"sessions/{path.name}", is_session=True)
    except OSError as exc:
        print(f"error: failed reading legacy sources: {exc}", file=sys.stderr)
        return 2

    sources_manifest: dict[str, dict[str, Any]] = {}
    credentials_raw: Any = None
    settings_raw: Any = None
    sessions_raw: list[dict[str, Any]] = []
    parse_errors: list[tuple[str, str]] = []

    for label, _path, raw, _mtime_ns in source_blobs:
        sources_manifest[label] = {"sha256": _sha256(raw), "bytes": len(raw)}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            parse_errors.append((label, type(exc).__name__))
            msg = f"malformed JSON in {label} ({type(exc).__name__}); file skipped from data payload"
            warnings.append(msg)
            continue
        if label == "credentials.json":
            credentials_raw = parsed
        elif label == "settings.json":
            settings_raw = parsed
        else:
            stem = label[len("sessions/") : -len(".json")]
            sessions_raw.append({"session_id": stem, "source_file": label, "data": parsed})

    exported_at = datetime.now(UTC).isoformat()
    archive_payload = {
        "format": "mendicant-legacy-archive-v1",
        "exported_at": exported_at,
        "include_secrets": bool(args.include_secrets),
        "credentials": redact_value(credentials_raw, args.include_secrets),
        "settings": redact_value(settings_raw, args.include_secrets),
        "sessions": [
            {
                "session_id": entry["session_id"],
                "source_file": entry["source_file"],
                "data": redact_value(entry["data"], args.include_secrets),
            }
            for entry in sessions_raw
        ],
        "warnings": warnings,
    }

    # archive.md is ALWAYS built from fully redacted data.
    markdown_text = render_markdown(
        redact_value(credentials_raw, False),
        redact_value(settings_raw, False),
        [
            {**entry, "data": redact_value(entry["data"], False)}
            for entry in sessions_raw
        ],
        exported_at,
        warnings,
    )

    created_out = not out_dir.exists()
    try:
        out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if created_out:
            out_dir.chmod(0o700)
        _atomic_write(
            out_dir,
            "archive.json",
            (json.dumps(archive_payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
        )
        _atomic_write(out_dir, "archive.md", markdown_text.encode("utf-8"))
    except OSError as exc:
        print(f"error: failed writing archive outputs: {exc}", file=sys.stderr)
        return 2

    # Verify sources remain byte-for-byte identical and untouched before final manifest.
    try:
        for label, path, original_raw, original_mtime in source_blobs:
            current_raw, current_mtime, _ = _read_regular_file(path)
            if current_mtime != original_mtime or _sha256(current_raw) != sources_manifest[label]["sha256"]:
                print(f"error: source file changed during export: {path}", file=sys.stderr)
                return 2
    except OSError as exc:
        print(f"error: failed verifying source files after export: {exc}", file=sys.stderr)
        return 2

    manifest = {
        "tool": "scripts/export_legacy_json.py",
        "exported_at": exported_at,
        "include_secrets": bool(args.include_secrets),
        "sources": sources_manifest,
        "source_sha256_unchanged": True,
        "archive_md_redacted_only": True,
        "warnings": warnings,
    }
    try:
        _atomic_write(
            out_dir,
            "manifest.json",
            (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
        )
    except OSError as exc:
        print(f"error: failed writing manifest.json: {exc}", file=sys.stderr)
        return 2

    if args.include_secrets:
        print(
            "WARNING: --include-secrets was given. archive.json contains RAW SECRETS "
            "(mode 0600). Do not share or commit archive.json. archive.md remains redacted.",
            file=sys.stderr,
        )
    if parse_errors:
        print(
            f"warning: {len(parse_errors)} malformed source file(s) skipped; see manifest.json warnings",
            file=sys.stderr,
        )
    print(f"Exported legacy archive to {out_dir} ({len(sessions_raw)} session(s), {len(warnings)} warning(s))")
    if args.strict and warnings:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
