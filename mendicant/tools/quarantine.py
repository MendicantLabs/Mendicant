"""Skill governance quarantine checks shared by runtime, MCP manager, and ToolGate."""

from __future__ import annotations

import re

from sqlalchemy import select

from mendicant.db.models import CustomTool, MCPServer, SkillGovernance
from mendicant.db.tx import run_read_tx
from mendicant.tools.defs import ToolDef

_BUILTIN_NAMES = frozenset(
    {
        "bash",
        "sandbox__bash",
        "http_request",
        "http__request",
        "read_artifact",
        "write_artifact",
        "upsert_asset",
        "record_fact",
        "propose_finding",
        "search_worker_traces",
        "get_worker_trace",
    }
)


class SkillQuarantinedError(Exception):
    """Raised when a quarantined skill is invoked directly."""


def _slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(value))[:60]


def _candidate_names(tool_name: str) -> set[str]:
    names = {tool_name}
    if tool_name.startswith("mcp__"):
        rest = tool_name[5:]
        if "__" in rest:
            server_part, bare_tool = rest.split("__", 1)
            names.add(server_part)
            names.add(bare_tool)
        elif rest:
            names.add(rest)
    elif tool_name.startswith("armory__"):
        rest = tool_name[len("armory__") :]
        if rest:
            names.add("armory__" + rest.replace("-", "_"))
            names.add("armory__" + rest.replace("_", "-"))
    return {n for n in names if n}


def _custom_alias_pair(tool_name: str, custom_names: set[str] | None) -> set[str]:
    if not custom_names:
        return set()
    bare = tool_name[len("custom__") :] if tool_name.startswith("custom__") else tool_name
    if tool_name.startswith(("mcp__", "armory__")) or bare in _BUILTIN_NAMES:
        return set()
    if bare in custom_names:
        return {bare, f"custom__{bare}"}
    return set()


def _server_slug_from_name(tool_name: str) -> str | None:
    if not tool_name.startswith("mcp__"):
        return None
    rest = tool_name[5:]
    if "__" not in rest:
        return None
    return rest.split("__", 1)[0]


async def _quarantine_state(session_factory, tool_names: list[str], block_unreviewed: bool):
    async def _read(session):
        custom_names: set[str] = set()
        bare_candidates: set[str] = set()
        for n in tool_names:
            if n.startswith("custom__"):
                bare_candidates.add(n[len("custom__") :])
            elif not n.startswith(("mcp__", "armory__")) and n not in _BUILTIN_NAMES:
                bare_candidates.add(n)
        if bare_candidates:
            bc = sorted(bare_candidates)
            for start in range(0, len(bc), 400):
                rows_c = (
                    await session.execute(
                        select(CustomTool.name).where(CustomTool.name.in_(bc[start : start + 400]))
                    )
                ).scalars().all()
                custom_names.update(rows_c)

        candidate_union: set[str] = set()
        for name in tool_names:
            candidate_union.update(_candidate_names(name))
            candidate_union.update(_custom_alias_pair(name, custom_names))

        gov_rows: list[SkillGovernance] = []
        candidates = sorted(candidate_union)
        for start in range(0, len(candidates), 400):
            chunk = candidates[start : start + 400]
            rows = (
                await session.execute(select(SkillGovernance).where(SkillGovernance.name.in_(chunk)))
            ).scalars().all()
            gov_rows.extend(rows)
        q_servers = (
            await session.execute(select(MCPServer).where(MCPServer.trust == "quarantined"))
        ).scalars().all()
        return gov_rows, q_servers, custom_names

    return await run_read_tx(session_factory, _read)


def _is_blocked_by(
    tool_name: str,
    gov_rows: list,
    q_servers: list,
    block_unreviewed: bool,
    custom_names: set[str] | None = None,
) -> bool:
    candidates = _candidate_names(tool_name) | _custom_alias_pair(tool_name, custom_names)
    matching = [r for r in gov_rows if r.name in candidates]
    if any(r.trust == "quarantined" for r in matching):
        return True
    slug = _server_slug_from_name(tool_name)
    if slug is not None and any(_slug(s.name) == slug or s.name == slug for s in q_servers):
        return True
    if block_unreviewed:
        if any(r.trust == "unreviewed" for r in matching):
            return True
        if not matching and tool_name.startswith(("mcp__", "custom__", "armory__")):
            return True
    return False


async def is_tool_quarantined(
    session_factory,
    tool_name: str,
    *,
    block_unreviewed: bool = False,
) -> bool:
    """Return True if governance or server quarantine blocks this tool now."""
    gov_rows, q_servers, custom_names = await _quarantine_state(session_factory, [tool_name], block_unreviewed)
    return _is_blocked_by(tool_name, gov_rows, q_servers, block_unreviewed, custom_names)


async def filter_quarantined_defs(
    session_factory,
    defs: list[ToolDef],
    *,
    block_unreviewed: bool = False,
) -> list[ToolDef]:
    """Bulk-filter quarantined tool definitions with bounded SQL queries."""
    if not defs:
        return []
    gov_rows, q_servers, custom_names = await _quarantine_state(
        session_factory, [d.name for d in defs], block_unreviewed
    )
    return [
        d
        for d in defs
        if not _is_blocked_by(d.name, gov_rows, q_servers, block_unreviewed, custom_names)
    ]


__all__ = [
    "SkillQuarantinedError",
    "filter_quarantined_defs",
    "is_tool_quarantined",
]
