"""Pure argv construction and binary resolution helpers for Armory tools."""

from __future__ import annotations

import re
from typing import Any

from mendicant.armory.catalog import CATEGORY_BY_ID, TOOL_BY_ID, ToolSpec

_CATEGORY_SAFETY = {
    "osint-recon": "passive",
    "network-mapping": "active_recon",
    "web-assessment": "active_recon",
    "exploitation": "high_impact",
    "exploit": "high_impact",
    "bruteforce": "high_impact",
    "password-auditing": "high_impact",
    "credential-attack": "high_impact",
    "dos": "high_impact",
    "post-exploitation": "high_impact",
}

# F-07 per-tool safety overrides: Armory tools that actively touch targets/network
# even though they are catalogued under the passive-looking ``osint-recon`` category
# must be evaluated as active recon. Genuine third-party / public-dataset OSINT
# tools (subfinder, shodan-cli, censys-cli, waybackurls, gau, whois, etc.) query
# external indexes and stay passive; these six resolve/connect to the operator's
# targets directly and are therefore reclassified.
_TOOL_SAFETY_OVERRIDE = {
    "katana": "active_recon",
    "tlsx": "active_recon",
    "amass": "active_recon",
    "dnsrecon": "active_recon",
    "dnsenum": "active_recon",
    "fierce": "active_recon",
}


def armory_safety_class(category_id: str, tool_id: str | None = None) -> str:
    if tool_id is not None:
        override = _TOOL_SAFETY_OVERRIDE.get(tool_id)
        if override is not None:
            return override
    return _CATEGORY_SAFETY.get(category_id, "active_recon")


def get_armory_spec(tool_id: str) -> ToolSpec | None:
    spec = TOOL_BY_ID.get(tool_id)
    if spec is not None:
        return spec
    alt = tool_id.replace("_", "-")
    return TOOL_BY_ID.get(alt)


def build_armory_argv(spec: ToolSpec, args: dict[str, Any]) -> list[str]:
    """Build a pure argv list from validated array or structured target inputs.

    Execution always uses `shell=False`, so each returned string is one literal
    argv element and shell metacharacters have no shell meaning.
    """
    raw_argv = args.get("argv")
    tokens: list[str] = []
    if raw_argv is not None:
        if not isinstance(raw_argv, list) or any(not isinstance(x, str) for x in raw_argv):
            raise ValueError("argv must be a list of strings")
        tokens = list(raw_argv)
    else:
        flags = args.get("flags") or {}
        if not isinstance(flags, dict):
            raise ValueError("flags must be an object")
        for flag, value in flags.items():
            if not isinstance(flag, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", flag):
                raise ValueError(f"invalid flag name: {flag!r}")
            prefix = flag if flag.startswith("-") else f"--{flag.replace('_', '-')}"
            if isinstance(value, bool):
                if value:
                    tokens.append(prefix)
            elif value is not None:
                tokens.append(prefix)
                tokens.append(str(value))
        for field in ("target", "url", "host", "ip", "rhost", "domain"):
            val = args.get(field)
            if val:
                tokens.append(str(val))
                break
    for tok in tokens:
        if "\0" in tok:
            raise ValueError("NUL byte in argv item is not allowed")
    extra = args.get("extra_args")
    if isinstance(extra, list):
        for item in extra:
            if not isinstance(item, str) or "\0" in item:
                raise ValueError("extra_args must contain strings without NUL bytes")
            tokens.append(item)
    return tokens




def armory_category_name(category_id: str) -> str:
    cat = CATEGORY_BY_ID.get(category_id)
    return cat.name if cat is not None else category_id


__all__ = [
    "armory_category_name",
    "armory_safety_class",
    "build_armory_argv",
    "get_armory_spec",
]
