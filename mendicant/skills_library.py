"""Parsing and validation for instructional skill library imports (pure logic).

Supports Markdown / SKILL.md (with optional YAML frontmatter), JSON, and YAML.
Never executes code, installs packages, or touches executable tool registries.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

import yaml

from mendicant.api.errors import APIError
from mendicant.security.redaction import redact_text, scan

MAX_SKILL_BYTES = 1_048_576  # 1 MiB
LIBRARY_TRUSTS = ("unreviewed", "reviewed", "quarantined")
SUPPORTED_FORMATS = ("markdown", "json", "yaml")
_SLUG_ALLOWED_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,127}$")
_HEADING_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)


@dataclass
class ParsedSkillImport:
    is_custom_tool: bool = False
    name: str = ""
    description: str = ""
    version: str = ""
    skill_key: str = ""
    content: str = ""
    format: str = "markdown"
    custom_tool_payload: dict[str, Any] = field(default_factory=dict)


def slugify_skill_key(value: str) -> str:
    raw = (value or "").strip().lower()
    raw = re.sub(r"[\s/]+", "-", raw)
    raw = re.sub(r"[^a-z0-9_-]+", "-", raw)
    raw = re.sub(r"-{2,}", "-", raw).strip("-_")
    return raw[:128]


def validate_skill_key(raw: str) -> str:
    key = slugify_skill_key(raw)
    if not key or not _SLUG_ALLOWED_RE.fullmatch(key):
        raise APIError(400, "invalid_skill_key", "Skill identifier must start with a letter or digit and contain only letters, digits, '-' or '_' (1-128 chars)")
    return key


def decode_skill_bytes(raw: bytes) -> str:
    if len(raw) > MAX_SKILL_BYTES:
        raise APIError(413, "skill_too_large", "Skill import exceeds the maximum size of 1 MiB")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise APIError(400, "invalid_utf8", "Skill file must be valid UTF-8 text") from exc
    if len(text.encode("utf-8")) > MAX_SKILL_BYTES:
        raise APIError(413, "skill_too_large", "Skill import exceeds the maximum size of 1 MiB")
    return text


def reject_credentials(text: str, *, label: str = "Skill content") -> None:
    patterns = list(scan(text or ""))
    if redact_text(text or "") != (text or "") and not patterns:
        patterns = ["registered_credential"]
    if patterns:
        raise APIError(
            400,
            "skill_secret_detected",
            f"{label} contains credential-shaped material. Remove secrets before saving; nothing was stored.",
            {"credential_patterns": patterns},
        )


def normalize_format_hint(format_hint: str | None, filename: str = "") -> str:
    h = (format_hint or "").strip().lower()
    if h in ("", "auto"):
        h = ""
    elif h in ("md", "markdown", "skill.md", "skill_md"):
        h = "markdown"
    elif h == "json":
        h = "json"
    elif h in ("yaml", "yml"):
        h = "yaml"
    else:
        raise APIError(400, "unsupported_skill_format", "Supported formats are markdown (including SKILL.md), json, and yaml", {"supported_formats": list(SUPPORTED_FORMATS)})

    base = (PurePosixPath(filename.replace("\\", "/")).name or "").lower()
    ext_fmt = ""
    if base.endswith(".json"):
        ext_fmt = "json"
    elif base.endswith((".yaml", ".yml")):
        ext_fmt = "yaml"
    elif base.endswith((".md", ".markdown")) or base == "skill.md":
        ext_fmt = "markdown"

    if h and ext_fmt and h != ext_fmt:
        raise APIError(400, "format_mismatch", f"Declared format '{h}' does not match filename '{base}'")
    return h or ext_fmt


def is_custom_tool_candidate(data: dict[str, Any]) -> dict[str, Any] | None:
    kind = str(data.get("kind") or data.get("type") or "").strip().lower()
    if kind in ("custom_tool", "custom-tool"):
        inner = data.get("tool") or data.get("definition")
        if isinstance(inner, dict):
            return inner
        return data
    if "executable" in data and "argv_template" in data:
        return data
    return None


def _optional_str(meta: dict[str, Any], key: str, max_len: int, *, default: str = "") -> str:
    val = meta.get(key, default)
    if val is None:
        return default
    if isinstance(val, bool) or isinstance(val, (dict, list)):
        raise APIError(400, "invalid_skill_field", f"Skill field '{key}' must be a string or number")
    s = str(val).strip()
    if len(s) > max_len:
        raise APIError(400, "invalid_skill_field", f"Skill field '{key}' exceeds {max_len} characters")
    return s


def _parse_markdown(text: str, filename: str, override_name: str | None) -> tuple[dict[str, Any], str, str]:
    meta: dict[str, Any] = {}
    body = text
    stripped = text.lstrip("\ufeff")
    if stripped.startswith("---\n") or stripped.startswith("---\r\n") or stripped.strip() == "---":
        m = re.match(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)(.*)$", stripped, re.DOTALL)
        if m is None:
            raise APIError(400, "invalid_frontmatter", "Markdown YAML frontmatter is not closed with a '---' line")
        fm_raw, body = m.group(1), m.group(2)
        if len(fm_raw.encode("utf-8")) > 65536:
            raise APIError(400, "invalid_frontmatter", "YAML frontmatter block exceeds 64 KiB")
        try:
            loaded = yaml.safe_load(fm_raw)
        except yaml.YAMLError as exc:
            raise APIError(400, "invalid_yaml", "Invalid YAML frontmatter in Markdown skill") from exc
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, dict):
            raise APIError(400, "invalid_frontmatter", "Markdown YAML frontmatter must be a mapping/object")
        meta = dict(loaded)
    content = body.strip()
    if not content:
        raise APIError(400, "empty_skill_content", "Instructional skill content must not be empty")

    name = (override_name or _optional_str(meta, "name", 200) or _optional_str(meta, "title", 200)).strip()
    if not name:
        hm = _HEADING_RE.search(content)
        if hm:
            name = hm.group(1)[:200].strip()
    if not name and filename:
        stem = PurePosixPath(filename).stem
        if stem.lower() != "skill" and stem:
            name = stem[:200]
    if not name:
        raise APIError(400, "skill_name_required", "Provide skill name in frontmatter, a '# Heading', or the name field")
    return meta, content, name  # type: ignore[return-value]


def parse_skill_import(
    text: str,
    *,
    filename: str = "",
    format_hint: str | None = None,
    override_name: str | None = None,
    override_key: str | None = None,
) -> ParsedSkillImport:
    if not isinstance(text, str) or not text.strip():
        raise APIError(400, "empty_skill_content", "Skill content must not be empty")
    if len(text.encode("utf-8")) > MAX_SKILL_BYTES:
        raise APIError(413, "skill_too_large", "Skill import exceeds the maximum size of 1 MiB")
    reject_credentials(text)

    fmt = normalize_format_hint(format_hint, filename)
    if not fmt:
        fmt = "json" if text.lstrip().startswith("{") else "markdown"

    if fmt == "markdown":
        meta, content, resolved_name = _parse_markdown(text, filename, override_name)
        reject_credentials(content)
        version = _optional_str(meta, "version", 64)
        desc = _optional_str(meta, "description", 8000)
        raw_key = override_key or (meta.get("skill_key") or meta.get("slug") or meta.get("id") if isinstance(meta.get("skill_key") or meta.get("slug") or meta.get("id"), str) else None)
        key = validate_skill_key(raw_key or resolved_name)
        return ParsedSkillImport(
            name=resolved_name[:200],
            description=desc,
            version=version,
            skill_key=key,
            content=content,
            format="markdown",
        )

    if fmt == "json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise APIError(400, "invalid_json", f"Invalid JSON skill definition (line {exc.lineno})") from exc
    else:
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise APIError(400, "invalid_yaml", "Invalid YAML skill definition") from exc

    if not isinstance(data, dict):
        raise APIError(400, "invalid_skill_definition", f"{fmt.upper()} skill definition must be a mapping/object at the root")

    ct_payload = is_custom_tool_candidate(data)
    if ct_payload is not None:
        if override_name and not ct_payload.get("name"):
            ct_payload = {**ct_payload, "name": override_name}
        return ParsedSkillImport(is_custom_tool=True, custom_tool_payload=ct_payload, format=fmt)

    name = (override_name or _optional_str(data, "name", 200) or _optional_str(data, "title", 200)).strip()
    if not name:
        raise APIError(400, "skill_name_required", "Structured skill definition requires a non-empty 'name'")
    raw_content = data.get("content", data.get("body", data.get("instructions", data.get("markdown"))))
    if not isinstance(raw_content, str) or not raw_content.strip():
        raise APIError(400, "empty_skill_content", "Structured skill definition requires non-empty string 'content'")
    content = raw_content.strip()
    reject_credentials(content)
    desc = _optional_str(data, "description", 8000)
    version = _optional_str(data, "version", 64)
    raw_key = override_key or next((data[k] for k in ("skill_key", "slug", "id") if isinstance(data.get(k), str) and data.get(k)), None)
    key = validate_skill_key(raw_key or name)
    return ParsedSkillImport(
        name=name[:200],
        description=desc,
        version=version,
        skill_key=key,
        content=content,
        format=fmt,
    )
