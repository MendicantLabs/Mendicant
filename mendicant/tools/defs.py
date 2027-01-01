"""Normalized tool definitions, execution results, and schema utilities."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

DEFAULT_TOOL_LIMIT = 15

_SCHEMA_KEYS = {
    "type",
    "properties",
    "items",
    "enum",
    "required",
    "description",
    "additionalProperties",
    "default",
    "minimum",
    "maximum",
    "minLength",
    "maxLength",
}


def sanitize_json_schema(schema: Any, *, _depth: int = 0) -> dict:
    """Normalize untrusted JSON Schema to a safe bounded subset."""
    if _depth > 12 or not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    if "$ref" in schema or "$defs" in schema or "definitions" in schema:
        if "$ref" in schema:
            return {"type": "object", "additionalProperties": True}
    out: dict[str, Any] = {}
    for key in _SCHEMA_KEYS:
        if key not in schema:
            continue
        val = schema[key]
        if key == "type":
            if isinstance(val, str):
                out["type"] = val
            elif isinstance(val, list):
                types = [t for t in val if isinstance(t, str)]
                if types:
                    out["type"] = types
        elif key == "properties" and isinstance(val, dict):
            props: dict[str, Any] = {}
            for k, sub in val.items():
                if isinstance(k, str) and len(k) <= 128:
                    props[k] = sanitize_json_schema(sub, _depth=_depth + 1)
            out["properties"] = props
        elif key == "items" and isinstance(val, dict):
            out["items"] = sanitize_json_schema(val, _depth=_depth + 1)
        elif key == "enum" and isinstance(val, list):
            prims = [v for v in val if v is None or isinstance(v, (str, int, float, bool))]
            if prims:
                out["enum"] = prims[:100]
        elif key == "required" and isinstance(val, list):
            props = out.get("properties") or (schema.get("properties") if isinstance(schema.get("properties"), dict) else {})
            req = [r for r in val if isinstance(r, str) and r in props][:100]
            if req:
                out["required"] = req
        elif key == "description" and isinstance(val, str):
            out["description"] = val[:500]
        elif key == "additionalProperties" and isinstance(val, (bool, dict)):
            out["additionalProperties"] = (
                val if isinstance(val, bool) else sanitize_json_schema(val, _depth=_depth + 1)
            )
        elif key in ("default",) and (val is None or isinstance(val, (str, int, float, bool, list, dict))):
            try:
                import json

                json.dumps(val)
                out[key] = val
            except (TypeError, ValueError):
                pass
        elif key in ("minimum", "maximum") and isinstance(val, (int, float)) and not isinstance(val, bool):
            out[key] = val
        elif key in ("minLength", "maxLength") and isinstance(val, int) and not isinstance(val, bool):
            if val >= 0:
                out[key] = val
    if "type" not in out and ("properties" in out or "items" not in out):
        if "properties" in out:
            out["type"] = "object"
    return out


@dataclass
class ToolDef:
    name: str
    namespaced_name: str = ""
    description: str = ""
    category: str = "custom"
    safety_class: str = "active_recon"
    input_schema: dict = field(default_factory=lambda: {"type": "object", "properties": {}})
    server_ref: str | None = None
    is_read_only: bool = False
    low_impact: bool = True
    trust: str = "builtin"
    target_fields: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.namespaced_name:
            self.namespaced_name = self.name

    @property
    def category_safety_class(self) -> str:
        return self.safety_class

    def to_openai_schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.namespaced_name,
                "description": self.description or "",
                "parameters": sanitize_json_schema(self.input_schema),
            },
        }


@dataclass
class ToolExecResult:
    output: str
    raw_output: bytes = b""
    exit_code: int | None = 0
    exit_status: str = "success"
    duration_ms: float = 0.0
    timed_out: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.raw_output and self.output:
            self.raw_output = self.output.encode("utf-8", errors="replace")


def tool_defs_to_openai(defs: list[ToolDef]) -> list[dict]:
    return [d.to_openai_schema() for d in defs]


_CORE_PRIORITY = ("bash", "sandbox__bash", "http_request", "read_artifact", "write_artifact")


def select_tool_defs(
    defs: list[ToolDef],
    *,
    allowed_mcp_categories: list[str] | None = None,
    skill_tags: list[str] | None = None,
    limit: int = DEFAULT_TOOL_LIMIT,
) -> list[ToolDef]:
    """Deterministically select up to ``limit`` tools, keeping core builtins available."""
    cats = {c.lower() for c in (allowed_mcp_categories or []) if isinstance(c, str)}
    tags = {t.lower() for t in (skill_tags or []) if isinstance(t, str)}

    def key(item: tuple[int, ToolDef]):
        orig_idx, d = item
        overlap = 0
        if d.category.lower() in cats:
            overlap += 3
        haystack = f"{d.name} {d.description}".lower()
        overlap += sum(2 for t in tags if t in haystack)
        core_rank = _CORE_PRIORITY.index(d.name) if d.name in _CORE_PRIORITY else 99
        is_core = d.name in _CORE_PRIORITY or (d.trust == "builtin" and not d.server_ref and d.name in _CORE_PRIORITY)
        return (0 if is_core else 1, core_rank if is_core else 0, -overlap, d.name, orig_idx)

    ranked = sorted(enumerate(defs), key=key)
    return [d for _, d in ranked[: max(0, int(limit))]]


__all__ = [
    "DEFAULT_TOOL_LIMIT",
    "ToolDef",
    "ToolExecResult",
    "sanitize_json_schema",
    "select_tool_defs",
    "tool_defs_to_openai",
]
