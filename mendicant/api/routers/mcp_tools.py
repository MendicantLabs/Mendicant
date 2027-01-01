"""MCP server, skill governance, custom tool, tool execution, and artifact routes."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased

from mendicant.api.deps import (
    get_session_factory,
    paginated_envelope,
    pagination_params,
    write_audit,
)
from mendicant.api.errors import APIError
from mendicant.api.schemas.mcp_tools import SkillTrustIn
from mendicant.db.models import (
    Artifact,
    CustomTool,
    MCPServer,
    SkillGovernance,
    ToolExecution,
    TrafficInteraction,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.evidence.artifacts import read_artifact_bytes
from mendicant.security.crypto import encrypt_value, pack_secret
from mendicant.security.redaction import redact_data, redact_text
from mendicant.security.ssrf import UnsafeURLError, validate_outbound_url
from mendicant.tools.executors import data_dir_for_session_factory, workspace_root_for
from mendicant.tools.mcp_runtime import MCPClientManager
from mendicant.tools.runtime import RealToolRuntime, substitute_argv_template

router = APIRouter()

_SECRET_ENV_RE = re.compile(r"(?i)(key|token|secret|password|auth)")
_SENSITIVE_HEADER_RE = re.compile(r"(?i)(authorization|cookie|token|secret|api[-_]?key)")
_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_EXE_BARE_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_EXE_PATH_RE = re.compile(r"^/(?:usr/(?:local/)?|)bin/[A-Za-z0-9_.-]+$")
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z0-9_]+)\}")


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None and hasattr(value, "isoformat") else None


def _get_mcp_manager(request: Request) -> MCPClientManager:
    mgr = getattr(request.app.state, "mcp_manager", None)
    if mgr is None:
        mgr = MCPClientManager(get_session_factory(request))
        request.app.state.mcp_manager = mgr
    return mgr


def _get_runtime(request: Request, *, allow_local: bool = False) -> RealToolRuntime:
    rt = getattr(request.app.state, "tool_runtime", None)
    if rt is not None:
        return rt
    return RealToolRuntime(get_session_factory(request), allow_local_executor=allow_local)


async def _manager_reload_best_effort(request: Request) -> None:
    mgr = getattr(request.app.state, "mcp_manager", None)
    if mgr is not None and hasattr(mgr, "reload"):
        try:
            await mgr.reload()
        except Exception:
            pass


def _decrypt_env(row: MCPServer) -> dict[str, str]:
    env = {str(k): str(v) for k, v in (row.env_json or {}).items()}
    if row.env_ciphertext:
        try:
            from mendicant.security.crypto import decrypt_value, unpack_secret

            ct, nonce = unpack_secret(row.env_ciphertext)
            parsed = json.loads(decrypt_value(ct, nonce, aad=f"mcp_server:{row.id}:env") or "{}")
            if isinstance(parsed, dict):
                env.update({str(k): str(v) for k, v in parsed.items()})
        except Exception:
            pass
    return env


def _decrypt_headers(row: MCPServer) -> dict[str, str]:
    if not row.headers_ciphertext:
        return {}
    try:
        from mendicant.security.crypto import decrypt_value, unpack_secret

        ct, nonce = unpack_secret(row.headers_ciphertext)
        parsed = json.loads(decrypt_value(ct, nonce, aad=f"mcp_server:{row.id}:headers") or "{}")
        return {str(k): str(v) for k, v in parsed.items()} if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _mask_env(env: dict[str, str]) -> dict[str, str]:
    return {k: ("<redacted>" if _SECRET_ENV_RE.search(k) else v) for k, v in env.items()}


def _mask_headers(headers: dict[str, str]) -> dict[str, str]:
    return {k: ("<redacted>" if _SENSITIVE_HEADER_RE.search(k) else "<redacted>") for k in headers}


def _pack_secret_dict(d: dict[str, str], aad: str) -> str | None:
    if not d:
        return None
    ct, nonce = encrypt_value(json.dumps(d, ensure_ascii=False), aad=aad)
    return pack_secret(ct, nonce)


def _serialize_mcp(row: MCPServer) -> dict[str, Any]:
    masked_env = _mask_env(_decrypt_env(row))
    headers_dict = _decrypt_headers(row)
    masked_headers = {k: "<redacted>" for k in headers_dict}
    tools_cache = row.tools_cache if isinstance(row.tools_cache, list) else []
    return {
        "id": row.id,
        "name": row.name,
        "transport": row.transport,
        "command": row.command,
        "args": row.args or [],
        "url": row.url,
        "enabled": bool(row.enabled),
        "task_scoped": bool(row.task_scoped),
        "trust": row.trust,
        "last_status": row.last_status,
        "ready": row.last_status == "running",
        "last_error": redact_text(row.last_error) if row.last_error else None,
        "tool_count": len(tools_cache),
        "tools_cache": tools_cache,
        "env": masked_env,
        "headers": masked_headers,
        "has_env_secret": bool(row.env_ciphertext),
        "has_headers": bool(row.headers_ciphertext),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _validate_mcp_fields(body: dict[str, Any], *, partial: bool = False, row: MCPServer | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if not partial:
        data.update({"transport": "stdio", "args": [], "env": {}, "headers": {}, "enabled": True, "task_scoped": False, "trust": "unreviewed"})
    elif row is not None:
        data.update({"name": row.name, "transport": row.transport, "command": row.command, "url": row.url})
    data.update(body)
    if "name" in data:
        name = data["name"]
        if not isinstance(name, str) or not (1 <= len(name.strip()) <= 128) or "\0" in name:
            raise APIError(400, "invalid_mcp_server", "name must be 1..128 non-NUL characters")
        data["name"] = name.strip()
    transport = data.get("transport", "stdio")
    if transport == "streamable_http":
        transport = "http"
    if transport not in ("stdio", "http"):
        raise APIError(400, "invalid_mcp_transport", "transport must be stdio or http")
    data["transport"] = transport
    trust = data.get("trust", "unreviewed")
    if trust == "trusted":
        trust = "reviewed"
    if trust not in ("unreviewed", "reviewed", "quarantined"):
        raise APIError(400, "invalid_trust", "trust must be unreviewed, reviewed, or quarantined")
    data["trust"] = trust
    for list_key in ("args",):
        val = data.get(list_key, [])
        if not isinstance(val, list) or any(not isinstance(a, str) or "\0" in a for a in val):
            raise APIError(400, "invalid_mcp_args", f"{list_key} must be a list of strings without NUL bytes")
    for dict_key in ("env", "headers"):
        val = data.get(dict_key) or {}
        if not isinstance(val, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in val.items()):
            raise APIError(400, "invalid_mcp_env", f"{dict_key} must be a string-to-string object")
    if transport == "stdio":
        command = data.get("command")
        if not isinstance(command, str) or not command.strip() or "\0" in command:
            raise APIError(400, "invalid_mcp_command", "stdio server requires a command without NUL bytes")
    else:
        url = data.get("url")
        try:
            validate_outbound_url(str(url or ""), allow_private=True, allow_loopback=True, resolve_dns=False)
        except UnsafeURLError as exc:
            raise APIError(400, "unsafe_mcp_url", str(exc)) from exc
    return data


# Static routes registered before parameter routes.
@router.post("/api/mcp-servers/test")
async def test_unsaved_mcp_server(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    mgr = _get_mcp_manager(request)
    try:
        return await mgr.test_server(payload)
    except ValueError as exc:
        raise APIError(400, "invalid_mcp_server", str(exc)) from exc


@router.post("/api/mcp-servers/reload")
async def reload_mcp_servers(request: Request) -> dict[str, Any]:
    return await _get_mcp_manager(request).reload()


@router.get("/api/mcp-servers")
async def list_mcp_servers(
    request: Request,
    pagination: tuple[int, int] = Depends(pagination_params),
) -> dict[str, Any]:
    limit, offset = pagination
    sf = get_session_factory(request)
    async def _q(session):
        rows = list((await session.execute(select(MCPServer).order_by(MCPServer.name.asc()))).scalars())
        return rows

    rows = await run_read_tx(sf, _q)
    return {"items": [_serialize_mcp(r) for r in rows[offset : offset + limit]], "total": len(rows), "limit": limit, "offset": offset}


@router.post("/api/mcp-servers", status_code=201)
async def create_mcp_server(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    data = _validate_mcp_fields(payload, partial=False)
    server_id = str(uuid.uuid4())
    env = dict(data.get("env") or {})
    headers = dict(data.get("headers") or {})
    env_json = {k: v for k, v in env.items() if not _SECRET_ENV_RE.search(k)}
    env_ct = _pack_secret_dict(env, f"mcp_server:{server_id}:env")
    hdr_ct = _pack_secret_dict(headers, f"mcp_server:{server_id}:headers")
    try:
        async def _w(session):
            dup = await session.scalar(select(MCPServer.id).where(MCPServer.name == data["name"]))
            if dup is not None:
                raise APIError(409, "mcp_server_name_exists", "MCP server name already exists")
            row = MCPServer(
                id=server_id,
                name=data["name"],
                transport=data["transport"],
                command=data.get("command") if data["transport"] == "stdio" else None,
                args=data.get("args") or [],
                env_json=env_json,
                url=data.get("url") if data["transport"] == "http" else None,
                headers_ciphertext=hdr_ct,
                env_ciphertext=env_ct,
                enabled=bool(data.get("enabled", True)),
                task_scoped=bool(data.get("task_scoped", False)),
                trust=data["trust"],
                last_status="stopped",
                tools_cache=[],
            )
            session.add(row)
            await session.flush()
            await write_audit(session, action="mcp_server.created", target_type="mcp_server", target_id=server_id, diff={"name": row.name, "transport": row.transport, "trust": row.trust})
            return _serialize_mcp(row)

        out = await run_write_tx(get_session_factory(request), _w)
    except IntegrityError as exc:
        raise APIError(409, "mcp_server_name_exists", "MCP server name already exists") from exc
    await _manager_reload_best_effort(request)
    return out


@router.get("/api/mcp-servers/{server_id}")
async def get_mcp_server(request: Request, server_id: str) -> dict[str, Any]:
    row = await run_read_tx(get_session_factory(request), lambda s: s.get(MCPServer, server_id))
    if row is None:
        raise APIError(404, "mcp_server_not_found", "MCP server not found")
    return _serialize_mcp(row)


@router.patch("/api/mcp-servers/{server_id}")
async def patch_mcp_server(request: Request, server_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    sf = get_session_factory(request)
    row = await run_read_tx(sf, lambda s: s.get(MCPServer, server_id))
    if row is None:
        raise APIError(404, "mcp_server_not_found", "MCP server not found")
    merged_transport = payload.get("transport", row.transport)
    probe = {
        "name": payload.get("name", row.name),
        "transport": merged_transport,
        "command": payload.get("command", row.command),
        "url": payload.get("url", row.url),
        "args": payload.get("args", row.args or []),
        "env": payload.get("env") if "env" in payload else {},
        "headers": payload.get("headers") if "headers" in payload else {},
        "trust": payload.get("trust", row.trust),
    }
    if merged_transport == "stdio" and probe["command"] is None and "command" not in payload:
        probe["command"] = row.command
    data = _validate_mcp_fields(probe, partial=False)
    try:
        async def _w(session):
            target = await session.get(MCPServer, server_id)
            if target is None:
                raise APIError(404, "mcp_server_not_found", "MCP server not found")
            if "name" in payload and payload["name"] != target.name:
                dup = await session.scalar(select(MCPServer.id).where(MCPServer.name == data["name"], MCPServer.id != server_id))
                if dup is not None:
                    raise APIError(409, "mcp_server_name_exists", "MCP server name already exists")
                target.name = data["name"]
            target.transport = data["transport"]
            target.command = data.get("command") if data["transport"] == "stdio" else None
            target.url = data.get("url") if data["transport"] == "http" else None
            target.args = data.get("args") or []
            target.trust = data["trust"]
            if "enabled" in payload:
                target.enabled = bool(payload["enabled"])
            if "task_scoped" in payload:
                target.task_scoped = bool(payload["task_scoped"])
            if "env" in payload:
                env = dict(payload.get("env") or {})
                target.env_json = {k: v for k, v in env.items() if not _SECRET_ENV_RE.search(k)}
                target.env_ciphertext = _pack_secret_dict(env, f"mcp_server:{server_id}:env")
            if "headers" in payload:
                target.headers_ciphertext = _pack_secret_dict(dict(payload.get("headers") or {}), f"mcp_server:{server_id}:headers")
            await session.flush()
            await session.refresh(target)
            await write_audit(session, action="mcp_server.updated", target_type="mcp_server", target_id=server_id, diff={"fields": sorted(payload.keys())})
            return _serialize_mcp(target)

        out = await run_write_tx(sf, _w)
    except IntegrityError as exc:
        raise APIError(409, "mcp_server_name_exists", "MCP server name already exists") from exc
    await _manager_reload_best_effort(request)
    return out


@router.delete("/api/mcp-servers/{server_id}")
async def delete_mcp_server(request: Request, server_id: str) -> dict[str, Any]:
    sf = get_session_factory(request)
    mgr = getattr(request.app.state, "mcp_manager", None)
    if mgr is not None:
        try:
            await mgr.stop_server(server_id)
        except Exception:
            pass
    async def _w(session):
        row = await session.get(MCPServer, server_id)
        if row is None:
            raise APIError(404, "mcp_server_not_found", "MCP server not found")
        await session.delete(row)
        await write_audit(session, action="mcp_server.deleted", target_type="mcp_server", target_id=server_id, diff={"name": row.name})

    await run_write_tx(sf, _w)
    return {"deleted": True, "id": server_id}


@router.post("/api/mcp-servers/{server_id}/test")
async def test_saved_mcp_server(request: Request, server_id: str) -> dict[str, Any]:
    sf = get_session_factory(request)
    row = await run_read_tx(sf, lambda s: s.get(MCPServer, server_id))
    if row is None:
        raise APIError(404, "mcp_server_not_found", "MCP server not found")
    mgr = _get_mcp_manager(request)
    cfg = mgr._server_cfg_from_row(row)
    try:
        return await mgr.test_server(cfg)
    except ValueError as exc:
        raise APIError(400, "invalid_mcp_server", str(exc)) from exc


@router.post("/api/mcp-servers/{server_id}/restart")
async def restart_mcp_server(request: Request, server_id: str) -> dict[str, Any]:
    sf = get_session_factory(request)
    row = await run_read_tx(sf, lambda s: s.get(MCPServer, server_id))
    if row is None:
        raise APIError(404, "mcp_server_not_found", "MCP server not found")
    mgr = _get_mcp_manager(request)
    try:
        return await mgr.restart_server(server_id)
    except ValueError as exc:
        raise APIError(400, "invalid_mcp_server", str(exc)) from exc


async def _list_operator_tool_defs(request: Request) -> list[Any]:
    """Operator skill catalog listing that keeps quarantined/blocked tools visible."""
    runtime = _get_runtime(request)
    try:
        return await runtime.list_tool_defs(include_quarantined=True, apply_readiness=False)
    except TypeError:
        # Compatibility with minimal test doubles implementing older signature.
        return await runtime.list_tool_defs()


@router.get("/api/skills")
async def list_skills(
    request: Request,
    trust: str | None = None,
    category: str | None = None,
    q: str | None = None,
    pagination: tuple[int, int] = Depends(pagination_params),
) -> dict[str, Any]:
    limit, offset = pagination
    sf = get_session_factory(request)
    defs = await _list_operator_tool_defs(request)
    gov_rows = await run_read_tx(sf, lambda s: _all_governance(s))
    gov_map = {r.name: r for r in gov_rows}
    items: list[dict[str, Any]] = []
    for d in defs:
        g = gov_map.get(d.name)
        eff_trust = g.trust if g is not None else d.trust
        item = {
            "name": d.name,
            "description": d.description,
            "category": d.category,
            "safety_class": d.safety_class,
            "trust": eff_trust,
            "origin": d.server_ref or ("custom" if d.name.startswith("custom__") else "builtin"),
            "is_read_only": bool(d.is_read_only),
        }
        if trust and eff_trust != trust:
            continue
        if category and d.category != category:
            continue
        if q and q.lower() not in (d.name + " " + d.description).lower():
            continue
        items.append(item)
    items.sort(key=lambda x: x["name"])
    return {"items": items[offset : offset + limit], "total": len(items), "limit": limit, "offset": offset}


async def _all_governance(session) -> list[SkillGovernance]:
    return list((await session.execute(select(SkillGovernance))).scalars().all())


@router.post("/api/skills/review")
async def review_skills(request: Request) -> dict[str, Any]:
    sf = get_session_factory(request)
    defs = await _list_operator_tool_defs(request)
    gov_map = {r.name: r for r in await run_read_tx(sf, lambda s: _all_governance(s))}
    changes = [
        {"name": d.name, "change": "missing_governance", "default_trust": d.trust}
        for d in defs if d.name not in gov_map
    ]
    return {"changes": changes, "total_documented": len(gov_map)}


@router.post("/api/skills/document")
async def document_skills(request: Request) -> dict[str, Any]:
    sf = get_session_factory(request)
    defs = await _list_operator_tool_defs(request)

    async def _w(session):
        existing = {r.name: r for r in (await session.execute(select(SkillGovernance))).scalars().all()}
        count = 0
        for d in defs:
            if d.name not in existing:
                session.add(
                    SkillGovernance(
                        id=str(uuid.uuid4()),
                        name=d.name[:128],
                        trust=d.trust if d.trust in ("builtin", "reviewed", "unreviewed", "quarantined") else "unreviewed",
                        origin=d.server_ref or "builtin",
                        permissions=[],
                        source="builtin-catalog",
                    )
                )
                count += 1
        await session.flush()
        total = int(await session.scalar(select(func.count(SkillGovernance.id))) or 0)
        await write_audit(session, action="skills.documented", target_type="skill_governance", diff={"documented": count})
        return {"documented": count, "total": total}

    return await run_write_tx(sf, _w)


@router.post("/api/skills/{skill_name}/trust")
async def set_skill_trust(request: Request, skill_name: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    if len(skill_name) > 128:
        raise APIError(400, "invalid_skill_name", "skill_name too long")
    try:
        trust = SkillTrustIn.model_validate(payload).trust
    except ValidationError as exc:
        raise APIError(400, "invalid_trust", str(exc)) from exc
    if trust not in ("builtin", "reviewed", "unreviewed", "quarantined"):
        raise APIError(400, "invalid_trust", "trust must be builtin, reviewed, unreviewed, or quarantined")
    sf = get_session_factory(request)

    async def _w(session):
        row = (await session.execute(select(SkillGovernance).where(SkillGovernance.name == skill_name))).scalars().first()
        before = row.trust if row is not None else None
        if row is None:
            row = SkillGovernance(id=str(uuid.uuid4()), name=skill_name, trust=trust, origin="operator", permissions=[], source="operator")
            session.add(row)
        else:
            row.trust = trust
        await session.flush()
        await write_audit(session, action="skill.trust_changed", target_type="skill", target_id=skill_name, diff={"before": before, "after": trust})
        return {"name": skill_name, "trust": trust}

    return await run_write_tx(sf, _w)


def _validate_custom_tool(data: dict[str, Any]) -> dict[str, Any]:
    name = data.get("name")
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise APIError(400, "invalid_custom_tool_name", "name must match ^[A-Za-z0-9_]{1,64}$")
    description = data.get("description")
    if not isinstance(description, str) or not description.strip():
        raise APIError(400, "invalid_description", "description is required")
    exe = data.get("executable")
    if not isinstance(exe, str) or not (_EXE_BARE_RE.fullmatch(exe) or _EXE_PATH_RE.fullmatch(exe)):
        raise APIError(400, "invalid_executable", "executable must be a bare binary name or /bin, /usr/bin, /usr/local/bin path")
    schema = data.get("input_schema")
    if not isinstance(schema, dict):
        raise APIError(400, "invalid_input_schema", "input_schema must be an object")
    schema = dict(schema)
    schema.setdefault("type", "object")
    if schema["type"] != "object" or not isinstance(schema.get("properties", {}), dict):
        raise APIError(400, "invalid_input_schema", "input_schema.type must be object with properties object")
    schema.setdefault("properties", {})
    template = data.get("argv_template")
    if not isinstance(template, list) or any(not isinstance(t, str) or not t for t in template):
        raise APIError(400, "invalid_argv_template", "argv_template must be a list of non-empty strings")
    undeclared: set[str] = set()
    for tok in template:
        matches = _PLACEHOLDER_RE.findall(tok)
        undeclared.update(p for p in matches if p not in schema["properties"])
        stripped = _PLACEHOLDER_RE.sub("", tok)
        if "{" in stripped or "}" in stripped:
            raise APIError(400, "invalid_argv_template", f"Unmatched or invalid braces in token {tok!r}")
    if undeclared:
        raise APIError(400, "undeclared_argv_placeholder", "argv placeholders must be declared in input_schema.properties", {"undeclared": sorted(undeclared)})
    try:
        timeout_s = float(data.get("timeout_s", 120.0))
    except (TypeError, ValueError):
        raise APIError(400, "invalid_timeout", "timeout_s must be numeric") from None
    if not (1 <= timeout_s <= 600):
        raise APIError(400, "invalid_timeout", "timeout_s must be between 1 and 600")
    category = data.get("category", "custom")
    if not isinstance(category, str) or not category:
        raise APIError(400, "invalid_category", "category must be a non-empty string")
    return {
        "name": name,
        "description": description,
        "category": category,
        "executable": exe,
        "argv_template": list(template),
        "input_schema": schema,
        "timeout_s": timeout_s,
        "enabled": bool(data.get("enabled", True)),
    }


def _serialize_custom(row: CustomTool) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "description": row.description,
        "category": row.category,
        "executable": row.executable,
        "argv_template": row.argv_template or [],
        "input_schema": row.input_schema or {},
        "timeout_s": row.timeout_s,
        "enabled": bool(row.enabled),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


@router.get("/api/custom-tools")
async def list_custom_tools(
    request: Request,
    pagination: tuple[int, int] = Depends(pagination_params),
) -> dict[str, Any]:
    limit, offset = pagination
    sf = get_session_factory(request)
    async def _q(session):
        total = int(await session.scalar(select(func.count(CustomTool.id))) or 0)
        rows = list((await session.execute(select(CustomTool).order_by(CustomTool.name.asc()).limit(limit).offset(offset))).scalars())
        return rows, total

    rows, total = await run_read_tx(sf, _q)
    return paginated_envelope([_serialize_custom(r) for r in rows], total, limit, offset)


async def create_custom_tool_in_tx(session: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and persist a CustomTool inside an existing write transaction.

    Shared by POST /api/custom-tools and skill-library import delegation so custom
    tool validation, storage, and audit stay in one implementation.
    """
    clean = _validate_custom_tool(payload)
    dup = await session.scalar(select(CustomTool.id).where(CustomTool.name == clean["name"]))
    if dup is not None:
        raise APIError(409, "custom_tool_exists", "Custom tool name already exists")
    row = CustomTool(id=str(uuid.uuid4()), **clean)
    session.add(row)
    await session.flush()
    await write_audit(session, action="custom_tool.created", target_type="custom_tool", target_id=row.id, diff={"name": row.name, "executable": row.executable})
    return _serialize_custom(row)


@router.post("/api/custom-tools", status_code=201)
async def create_custom_tool(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    sf = get_session_factory(request)
    try:
        return await run_write_tx(sf, lambda s: create_custom_tool_in_tx(s, payload))
    except IntegrityError as exc:
        raise APIError(409, "custom_tool_exists", "Custom tool name already exists") from exc


@router.get("/api/custom-tools/{tool_id}")
async def get_custom_tool(request: Request, tool_id: str) -> dict[str, Any]:
    row = await run_read_tx(get_session_factory(request), lambda s: s.get(CustomTool, tool_id))
    if row is None:
        raise APIError(404, "custom_tool_not_found", "Custom tool not found")
    return _serialize_custom(row)


@router.patch("/api/custom-tools/{tool_id}")
async def patch_custom_tool(request: Request, tool_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    sf = get_session_factory(request)
    row = await run_read_tx(sf, lambda s: s.get(CustomTool, tool_id))
    if row is None:
        raise APIError(404, "custom_tool_not_found", "Custom tool not found")
    merged = {
        "name": row.name,
        "description": row.description,
        "category": row.category,
        "executable": row.executable,
        "argv_template": row.argv_template,
        "input_schema": row.input_schema,
        "timeout_s": row.timeout_s,
        "enabled": row.enabled,
    }
    merged.update(payload)
    clean = _validate_custom_tool(merged)

    async def _w(session):
        target = await session.get(CustomTool, tool_id)
        if target is None:
            raise APIError(404, "custom_tool_not_found", "Custom tool not found")
        if clean["name"] != target.name:
            dup = await session.scalar(select(CustomTool.id).where(CustomTool.name == clean["name"], CustomTool.id != tool_id))
            if dup is not None:
                raise APIError(409, "custom_tool_exists", "Custom tool name already exists")
        for k, v in clean.items():
            setattr(target, k, v)
        await session.flush()
        await session.refresh(target)
        await write_audit(session, action="custom_tool.updated", target_type="custom_tool", target_id=tool_id, diff={"fields": sorted(payload.keys())})
        return _serialize_custom(target)

    return await run_write_tx(sf, _w)


@router.delete("/api/custom-tools/{tool_id}")
async def delete_custom_tool(request: Request, tool_id: str) -> dict[str, Any]:
    sf = get_session_factory(request)
    async def _w(session):
        row = await session.get(CustomTool, tool_id)
        if row is None:
            raise APIError(404, "custom_tool_not_found", "Custom tool not found")
        await session.delete(row)
        await write_audit(session, action="custom_tool.deleted", target_type="custom_tool", target_id=tool_id, diff={"name": row.name})

    await run_write_tx(sf, _w)
    return {"deleted": True, "id": tool_id}


@router.post("/api/custom-tools/{tool_id}/test")
async def test_custom_tool(request: Request, tool_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    sf = get_session_factory(request)
    row = await run_read_tx(sf, lambda s: s.get(CustomTool, tool_id))
    if row is None:
        raise APIError(404, "custom_tool_not_found", "Custom tool not found")
    dry_run = payload.get("dry_run", True)
    confirmed = payload.get("confirmed", False)
    if not dry_run and not confirmed:
        raise APIError(400, "confirmation_required", "Set confirmed=true to execute a custom tool test")
    sample = dict(payload.get("sample_args") or {})
    props = (row.input_schema or {}).get("properties", {})
    for tok in row.argv_template or []:
        for key in _PLACEHOLDER_RE.findall(str(tok)):
            if key not in sample or sample[key] is None:
                spec = props.get(key, {}) if isinstance(props, dict) else {}
                if "default" in spec:
                    sample[key] = spec["default"]
                elif isinstance(spec.get("enum"), list) and spec["enum"]:
                    sample[key] = spec["enum"][0]
                else:
                    sample[key] = {"integer": 1, "number": 1, "boolean": True}.get(spec.get("type"), "example")
    argv = [row.executable] + substitute_argv_template(row.argv_template or [], sample)
    if dry_run:
        return {"ok": True, "dry_run": True, "argv": argv, "shell": False}
    runtime = _get_runtime(request, allow_local=True)
    ws_root = workspace_root_for(None, data_dir_for_session_factory(sf))
    er = await runtime.executor.run_argv(argv, cwd=ws_root, timeout_s=float(row.timeout_s or 120), shell=False)
    async def _audit(session):
        await write_audit(session, action="custom_tool.test_executed", target_type="custom_tool", target_id=tool_id, diff={"argv_count": len(argv), "exit_code": er.exit_code})

    await run_write_tx(sf, _audit)
    return {
        "ok": er.exit_code == 0 and not er.timed_out,
        "dry_run": False,
        "argv": argv,
        "shell": False,
        "exit_code": er.exit_code,
        "timed_out": er.timed_out,
        "stdout": er.stdout.decode("utf-8", errors="replace")[:20000],
        "stderr": er.stderr.decode("utf-8", errors="replace")[:20000],
        "duration_ms": er.duration_ms,
    }


def _serialize_te(row: ToolExecution, source: ToolExecution | None = None) -> dict[str, Any]:
    retrieval = row.tool_name == "read_artifact"
    return {
        "id": row.id,
        "tool_name": row.tool_name,
        "record_kind": "retrieval" if retrieval else "execution",
        "exit_status": row.exit_status,
        "exit_code": row.exit_code,
        "timed_out": bool(row.timed_out),
        "duration_ms": row.duration_ms,
        "blocked_by_scope": bool(row.blocked_by_scope),
        "diagnostics": redact_data(row.diagnostics_json or {}),
        "retrieval_status": (row.retrieval_status or row.exit_status) if retrieval else None,
        "source_tool_execution_id": row.source_tool_execution_id,
        "source_exit_status": source.exit_status if source is not None else None,
        "source_exit_code": source.exit_code if source is not None else None,
        "source_timed_out": bool(source.timed_out) if source is not None else None,
        "source_blocked_by_scope": bool(source.blocked_by_scope) if source is not None else None,
        "args_display": row.args_display,
        "target_summary": row.target_summary,
        "intent_id": row.intent_id,
        "engagement_id": row.engagement_id,
        "approval_id": row.approval_id,
        "artifact_id": row.artifact_id,
        "created_at": _iso(row.created_at),
    }


def _source_for_artifact(row: ToolExecution | None) -> dict[str, Any]:
    return {
        "source_tool_execution_id": row.id if row is not None else None,
        "source_exit_status": row.exit_status if row is not None else None,
        "source_exit_code": row.exit_code if row is not None else None,
        "source_timed_out": bool(row.timed_out) if row is not None else None,
        "source_blocked_by_scope": bool(row.blocked_by_scope) if row is not None else None,
    }


@router.get("/api/tool-executions")
async def list_tool_executions(
    request: Request,
    task_id: str | None = None,
    engagement_id: str | None = None,
    intent_id: str | None = None,
    tool_name: str | None = None,
    exit_status: str | None = None,
    status: str | None = None,
    source_exit_status: str | None = None,
    record_kind: str | None = None,
    blocked_by_scope: bool | None = None,
    pagination: tuple[int, int] = Depends(pagination_params),
) -> dict[str, Any]:
    limit, offset = pagination
    sf = get_session_factory(request)
    eid = task_id or engagement_id
    estatus = exit_status or status
    statuses = {"success", "error", "timeout", "blocked", "rejected", "interrupted"}
    if estatus and estatus not in statuses:
        raise APIError(400, "invalid_exit_status", "Unknown tool execution status")
    if source_exit_status and source_exit_status not in statuses:
        raise APIError(400, "invalid_source_exit_status", "Unknown source execution status")
    if record_kind and record_kind not in {"execution", "retrieval"}:
        raise APIError(400, "invalid_record_kind", "record_kind must be execution or retrieval")

    async def _q(session):
        conds = []
        if eid:
            conds.append(ToolExecution.engagement_id == eid)
        if intent_id:
            conds.append(ToolExecution.intent_id == intent_id)
        if tool_name:
            conds.append(ToolExecution.tool_name == tool_name)
        if estatus:
            conds.append(ToolExecution.exit_status == estatus)
        if source_exit_status:
            source = aliased(ToolExecution)
            conds.append(
                ToolExecution.source_tool_execution_id.in_(
                    select(source.id).where(source.exit_status == source_exit_status)
                )
            )
        if record_kind == "retrieval":
            conds.append(ToolExecution.tool_name == "read_artifact")
        elif record_kind == "execution":
            conds.append(ToolExecution.tool_name != "read_artifact")
        if blocked_by_scope is not None:
            conds.append(ToolExecution.blocked_by_scope == blocked_by_scope)
        total = int(await session.scalar(select(func.count(ToolExecution.id)).where(*conds)) or 0)
        rows = list((await session.execute(select(ToolExecution).where(*conds).order_by(ToolExecution.created_at.desc()).limit(limit).offset(offset))).scalars())
        source_ids = {row.source_tool_execution_id for row in rows if row.source_tool_execution_id}
        sources = {}
        if source_ids:
            sources = {
                row.id: row
                for row in (await session.execute(select(ToolExecution).where(ToolExecution.id.in_(source_ids)))).scalars()
            }
        return rows, total, sources

    rows, total, sources = await run_read_tx(sf, _q)
    return paginated_envelope([_serialize_te(r, sources.get(r.source_tool_execution_id)) for r in rows], total, limit, offset)


@router.get("/api/tool-executions/{exec_id}")
async def get_tool_execution(request: Request, exec_id: str) -> dict[str, Any]:
    sf = get_session_factory(request)
    session = sf()
    try:
        row = await session.get(ToolExecution, exec_id)
        if row is None:
            raise APIError(404, "tool_execution_not_found", "Tool execution not found")
        source = await session.get(ToolExecution, row.source_tool_execution_id) if row.source_tool_execution_id else None
        out = _serialize_te(row, source)
        out["args"] = redact_data(row.args or {})
        art = await session.get(Artifact, row.artifact_id) if row.artifact_id else None
        if art is not None:
            out["artifact"] = {
                "artifact_id": art.id,
                "sha256": art.sha256,
                "size_bytes": art.size_bytes,
                "download_url": f"/api/artifacts/{art.id}/raw",
            }
        else:
            out["artifact"] = None
        out["output_preview"] = None
        if row.artifact_id:
            try:
                raw = await read_artifact_bytes(session, row.artifact_id)
                out["output_preview"] = redact_text(raw.decode("utf-8", errors="replace"))[:16384]
            except Exception:
                pass
        out["output_download_url"] = f"/api/artifacts/{row.artifact_id}/raw" if row.artifact_id else None
        tids = (await session.execute(select(TrafficInteraction.id).where(TrafficInteraction.tool_execution_id == row.id))).scalars().all()
        out["traffic_ids"] = list(tids)
        return out
    finally:
        await session.close()


@router.get("/api/artifacts/{artifact_id}")
async def get_artifact_meta(request: Request, artifact_id: str) -> dict[str, Any]:
    async def _q(session):
        art = await session.get(Artifact, artifact_id)
        if art is None:
            return None, None
        source = (
            await session.execute(
                select(ToolExecution)
                .where(ToolExecution.artifact_id == artifact_id, ToolExecution.tool_name != "read_artifact")
                .order_by(ToolExecution.created_at.asc())
                .limit(1)
            )
        ).scalars().first()
        return art, source

    art, source = await run_read_tx(get_session_factory(request), _q)
    if art is None:
        raise APIError(404, "artifact_not_found", "Artifact not found")
    return {
        "id": art.id,
        "artifact_id": art.id,
        "kind": art.kind,
        "filename": art.filename,
        "mime_type": art.mime_type,
        "sha256": art.sha256,
        "size_bytes": art.size_bytes,
        "download_url": f"/api/artifacts/{art.id}/raw",
        "retrieval_status": "success",
        **_source_for_artifact(source),
    }


@router.get("/api/artifacts/{artifact_id}/raw")
async def get_artifact_raw(request: Request, artifact_id: str):
    from fastapi.responses import Response

    sf = get_session_factory(request)
    session = sf()
    try:
        art = await session.get(Artifact, artifact_id)
        if art is None:
            raise APIError(404, "artifact_not_found", "Artifact not found")
        source = (
            await session.execute(
                select(ToolExecution)
                .where(ToolExecution.artifact_id == artifact_id, ToolExecution.tool_name != "read_artifact")
                .order_by(ToolExecution.created_at.asc())
                .limit(1)
            )
        ).scalars().first()
        raw = await read_artifact_bytes(session, artifact_id)
    except KeyError as exc:
        raise APIError(404, "artifact_not_found", "Artifact blob not found") from exc
    finally:
        await session.close()
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", art.filename or f"artifact-{artifact_id}.bin")
    headers = {
        "Content-Disposition": f'attachment; filename="{safe_name}"',
        "X-Content-Type-Options": "nosniff",
        "X-Mendicant-Retrieval-Status": "success",
    }
    if source is not None:
        headers.update({
            "X-Mendicant-Source-Execution-Id": source.id,
            "X-Mendicant-Source-Exit-Status": source.exit_status,
            "X-Mendicant-Source-Timed-Out": "true" if source.timed_out else "false",
            "X-Mendicant-Source-Blocked-By-Scope": "true" if source.blocked_by_scope else "false",
        })
        if source.exit_code is not None:
            headers["X-Mendicant-Source-Exit-Code"] = str(source.exit_code)
    return Response(
        content=raw,
        media_type="application/octet-stream",
        headers=headers,
    )
