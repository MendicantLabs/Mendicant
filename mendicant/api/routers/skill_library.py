"""Operator-managed instructional skill library routes (/api/skill-library).

Instructional skills are reference material only in this release: they are never
registered in the executable tool catalog and never injected into agent prompts.
Executable custom tools detected during import are delegated to the existing
custom tool validation and persistence path.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any

from fastapi import APIRouter, Body, Depends, File, Form, Request, UploadFile
from pydantic import BaseModel, ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.api.deps import (
    get_session_factory,
    paginated_envelope,
    pagination_params,
    write_audit,
)
from mendicant.api.errors import APIError
from mendicant.api.routers.mcp_tools import _get_runtime, create_custom_tool_in_tx
from mendicant.api.schemas.skill_library import (
    InstructionalSkillCreate,
    InstructionalSkillPatch,
    SkillImportBody,
)
from mendicant.db.models import CustomTool, InstructionalSkill, MCPServer
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.skills_library import (
    LIBRARY_TRUSTS,
    MAX_SKILL_BYTES,
    decode_skill_bytes,
    normalize_format_hint,
    parse_skill_import,
    reject_credentials,
    validate_skill_key,
)

router = APIRouter()


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None and hasattr(value, "isoformat") else None


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _validate_model(model_cls: type[BaseModel], payload: Any) -> BaseModel:
    try:
        return model_cls.model_validate(payload)
    except ValidationError as exc:
        errs = []
        for err in exc.errors()[:5]:
            errs.append({"loc": [str(p) for p in err.get("loc", ())], "msg": str(err.get("msg", "invalid value"))})
        raise APIError(400, "invalid_skill", "Invalid skill fields", {"errors": errs}) from exc


def _serialize(row: InstructionalSkill) -> dict[str, Any]:
    return {
        "id": row.id,
        "skill_key": row.skill_key,
        "name": row.name,
        "description": row.description or "",
        "content": row.content,
        "format": row.format,
        "origin": row.origin or "operator",
        "source_filename": row.source_filename or "",
        "version": row.version or "",
        "trust": row.trust,
        "enabled": bool(row.enabled),
        "kind": "instructional_skill",
        "size_bytes": len((row.content or "").encode("utf-8")),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


async def _existing_tool_names(request: Request) -> set[str]:
    try:
        defs = await _get_runtime(request).list_tool_defs(include_quarantined=True, apply_readiness=False)
    except TypeError:
        defs = await _get_runtime(request).list_tool_defs()
    names: set[str] = set()
    for d in defs:
        n = getattr(d, "name", None)
        if isinstance(n, str) and n:
            names.add(n.lower())
    return names


async def _check_library_collisions(
    session: AsyncSession,
    *,
    skill_key: str,
    name: str,
    tool_names_lower: set[str],
    exclude_id: str | None = None,
) -> None:
    dup_conds = [or_(InstructionalSkill.skill_key == skill_key, func.lower(InstructionalSkill.name) == name.lower())]
    if exclude_id is not None:
        dup_conds.append(InstructionalSkill.id != exclude_id)
    existing = (
        await session.execute(
            select(InstructionalSkill.id).where(*dup_conds).limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise APIError(409, "skill_already_exists", "Skill identifier or name already exists in the skill library")

    custom_names = {str(r[0]).lower() for r in (await session.execute(select(CustomTool.name))).all() if r[0]}
    mcp_names = {str(r[0]).lower() for r in (await session.execute(select(MCPServer.name))).all() if r[0]}
    kl = skill_key.lower()
    nl = name.lower()
    if (
        kl in tool_names_lower
        or nl in tool_names_lower
        or kl in custom_names
        or nl in custom_names
        or kl in mcp_names
        or nl in mcp_names
        or f"custom__{kl}" in tool_names_lower
    ):
        raise APIError(
            409,
            "skill_tool_collision",
            "Skill identifier or name collides with a builtin, custom, or MCP tool/integration entry",
        )


@router.get("/api/skill-library")
async def list_instructional_skills(
    request: Request,
    q: str | None = None,
    trust: str | None = None,
    enabled: bool | None = None,
    page: tuple[int, int] = Depends(pagination_params),
) -> dict[str, Any]:
    if trust is not None and trust and trust not in LIBRARY_TRUSTS:
        raise APIError(400, "invalid_skill_trust", "Trust filter must be unreviewed, reviewed, or quarantined")
    limit, offset = page
    sf = get_session_factory(request)

    async def _q(session: AsyncSession):
        conds = []
        if trust:
            conds.append(InstructionalSkill.trust == trust)
        if enabled is not None:
            conds.append(InstructionalSkill.enabled.is_(enabled))
        if q and q.strip():
            needle = f"%{q.strip()[:200]}%"
            conds.append(
                or_(
                    InstructionalSkill.name.ilike(needle),
                    InstructionalSkill.description.ilike(needle),
                    InstructionalSkill.skill_key.ilike(needle),
                )
            )
        total = int(await session.scalar(select(func.count()).select_from(InstructionalSkill).where(*conds)) or 0)
        rows = list(
            (
                await session.execute(
                    select(InstructionalSkill)
                    .where(*conds)
                    .order_by(InstructionalSkill.updated_at.desc(), InstructionalSkill.name.asc())
                    .limit(limit)
                    .offset(offset)
                )
            ).scalars().all()
        )
        return rows, total

    rows, total = await run_read_tx(sf, _q)
    return paginated_envelope([_serialize(r) for r in rows], total, limit, offset)


async def _persist_new_skill_tx(
    session: AsyncSession,
    *,
    skill_key: str,
    name: str,
    description: str,
    content: str,
    fmt: str,
    version: str,
    origin: str,
    source_filename: str,
    tool_names_lower: set[str],
    audit_action: str,
) -> InstructionalSkill:
    await _check_library_collisions(session, skill_key=skill_key, name=name, tool_names_lower=tool_names_lower)
    row = InstructionalSkill(
        id=str(uuid.uuid4()),
        skill_key=skill_key,
        name=name[:200],
        description=description or "",
        content=content,
        format=fmt,
        origin=origin[:256],
        source_filename=source_filename[:256],
        version=version or "",
        trust="unreviewed",
        enabled=False,
    )
    session.add(row)
    await session.flush()
    await write_audit(
        session,
        action=audit_action,
        target_type="instructional_skill",
        target_id=row.id,
        diff={
            "skill_key": row.skill_key,
            "name": row.name,
            "format": row.format,
            "origin": row.origin,
            "trust": row.trust,
            "enabled": row.enabled,
            "size_bytes": len(content.encode("utf-8")),
            "content_sha256": _sha(content),
        },
    )
    return row


@router.post("/api/skill-library", status_code=201)
async def create_instructional_skill(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    body = _validate_model(InstructionalSkillCreate, payload)
    assert isinstance(body, InstructionalSkillCreate)
    fmt = normalize_format_hint(body.format)
    key = validate_skill_key(body.skill_key or body.name)
    name = body.name.strip()
    if not name:
        raise APIError(400, "skill_name_required", "Skill name must not be blank")
    content = body.content.strip()
    if not content:
        raise APIError(400, "empty_skill_content", "Instructional skill content must not be empty")
    reject_credentials(f"{name}\n{body.description}\n{content}")
    tool_names = await _existing_tool_names(request)
    sf = get_session_factory(request)

    async def _w(session: AsyncSession) -> dict[str, Any]:
        row = await _persist_new_skill_tx(
            session,
            skill_key=key,
            name=name,
            description=body.description.strip(),
            content=content,
            fmt=fmt,
            version=body.version.strip(),
            origin="operator",
            source_filename="",
            tool_names_lower=tool_names,
            audit_action="skill_library.created",
        )
        return _serialize(row)

    try:
        return await run_write_tx(sf, _w)
    except IntegrityError as exc:
        raise APIError(409, "skill_already_exists", "Skill identifier already exists") from exc


@router.post("/api/skill-library/import", status_code=201)
async def import_instructional_skill_text(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    body = _validate_model(SkillImportBody, payload)
    assert isinstance(body, SkillImportBody)
    parsed = parse_skill_import(
        body.content,
        filename=body.filename or "",
        format_hint=body.format,
        override_name=body.name,
        override_key=body.skill_key,
    )
    sf = get_session_factory(request)
    if parsed.is_custom_tool:
        try:
            async def _wct(session: AsyncSession) -> dict[str, Any]:
                out = await create_custom_tool_in_tx(session, parsed.custom_tool_payload)
                await write_audit(
                    session,
                    action="skill_library.import_delegated_custom_tool",
                    target_type="custom_tool",
                    target_id=out["id"],
                    diff={"name": out["name"], "format": parsed.format},
                )
                return out

            tool_out = await run_write_tx(sf, _wct)
        except IntegrityError as exc:
            raise APIError(409, "custom_tool_exists", "Custom tool name already exists") from exc
        return {
            "kind": "custom_tool",
            "custom_tool": tool_out,
            "message": "Imported definition was recognized as a custom tool and stored via the custom tool registry.",
        }

    tool_names = await _existing_tool_names(request)
    origin = f"file:{PurePosixPath((body.filename or '').replace(chr(92), '/')).name}"[:256] if body.filename else "pasted-import"

    async def _w(session: AsyncSession) -> dict[str, Any]:
        row = await _persist_new_skill_tx(
            session,
            skill_key=parsed.skill_key,
            name=parsed.name,
            description=parsed.description,
            content=parsed.content,
            fmt=parsed.format,
            version=parsed.version,
            origin=origin,
            source_filename=body.filename or "",
            tool_names_lower=tool_names,
            audit_action="skill_library.imported",
        )
        return _serialize(row)

    try:
        skill_out = await run_write_tx(sf, _w)
    except IntegrityError as exc:
        raise APIError(409, "skill_already_exists", "Skill identifier already exists") from exc
    return {"kind": "instructional_skill", "skill": skill_out}


@router.post("/api/skill-library/import-file", status_code=201)
async def import_instructional_skill_file(
    request: Request,
    file: UploadFile = File(...),
    format: str | None = Form(default=None),
    name: str | None = Form(default=None),
    skill_key: str | None = Form(default=None),
) -> dict[str, Any]:
    raw = await file.read(MAX_SKILL_BYTES + 1)
    filename = file.filename or ""
    text = decode_skill_bytes(raw)
    parsed = parse_skill_import(
        text,
        filename=filename,
        format_hint=format,
        override_name=name,
        override_key=skill_key,
    )
    sf = get_session_factory(request)
    if parsed.is_custom_tool:
        try:
            async def _wct(session: AsyncSession) -> dict[str, Any]:
                out = await create_custom_tool_in_tx(session, parsed.custom_tool_payload)
                await write_audit(
                    session,
                    action="skill_library.import_delegated_custom_tool",
                    target_type="custom_tool",
                    target_id=out["id"],
                    diff={"name": out["name"], "format": parsed.format},
                )
                return out

            tool_out = await run_write_tx(sf, _wct)
        except IntegrityError as exc:
            raise APIError(409, "custom_tool_exists", "Custom tool name already exists") from exc
        return {
            "kind": "custom_tool",
            "custom_tool": tool_out,
            "message": "Imported definition was recognized as a custom tool and stored via the custom tool registry.",
        }

    tool_names = await _existing_tool_names(request)
    clean_base = PurePosixPath(filename.replace("\\", "/")).name[:200]
    origin = f"file:{clean_base}"[:256] if clean_base else "file-upload"

    async def _w(session: AsyncSession) -> dict[str, Any]:
        row = await _persist_new_skill_tx(
            session,
            skill_key=parsed.skill_key,
            name=parsed.name,
            description=parsed.description,
            content=parsed.content,
            fmt=parsed.format,
            version=parsed.version,
            origin=origin,
            source_filename=clean_base,
            tool_names_lower=tool_names,
            audit_action="skill_library.imported",
        )
        return _serialize(row)

    try:
        skill_out = await run_write_tx(sf, _w)
    except IntegrityError as exc:
        raise APIError(409, "skill_already_exists", "Skill identifier already exists") from exc
    return {"kind": "instructional_skill", "skill": skill_out}


@router.get("/api/skill-library/{skill_id}")
async def get_instructional_skill(request: Request, skill_id: str) -> dict[str, Any]:
    row = await run_read_tx(get_session_factory(request), lambda s: s.get(InstructionalSkill, skill_id))
    if row is None:
        raise APIError(404, "skill_not_found", "Instructional skill not found")
    return _serialize(row)


@router.patch("/api/skill-library/{skill_id}")
async def patch_instructional_skill(
    request: Request, skill_id: str, payload: dict[str, Any] = Body(...)
) -> dict[str, Any]:
    body = _validate_model(InstructionalSkillPatch, payload)
    assert isinstance(body, InstructionalSkillPatch)
    changes = body.model_dump(exclude_unset=True)
    if "name" in changes and isinstance(changes["name"], str):
        changes["name"] = changes["name"].strip()
    if not changes:
        row = await run_read_tx(get_session_factory(request), lambda s: s.get(InstructionalSkill, skill_id))
        if row is None:
            raise APIError(404, "skill_not_found", "Instructional skill not found")
        return _serialize(row)

    if "trust" in changes:
        if changes["trust"] not in LIBRARY_TRUSTS:
            raise APIError(400, "invalid_skill_trust", "Operator trust classification must be unreviewed, reviewed, or quarantined (builtin is reserved)")
    if "enabled" in changes and not isinstance(changes["enabled"], bool):
        raise APIError(400, "invalid_skill", "enabled must be a boolean")
    for req_field in ("name", "content"):
        if req_field in changes and (changes[req_field] is None or not str(changes[req_field]).strip()):
            raise APIError(400, "invalid_skill", f"{req_field} must be a non-empty string")
    if "content" in changes:
        content_bytes = changes["content"].encode("utf-8")
        if len(content_bytes) > MAX_SKILL_BYTES:
            raise APIError(413, "skill_too_large", "Skill content exceeds the maximum size of 1 MiB")
    for k in ("description", "version"):
        if k in changes and changes[k] is None:
            changes[k] = ""

    sf = get_session_factory(request)

    async def _w(session: AsyncSession) -> dict[str, Any]:
        row = await session.get(InstructionalSkill, skill_id)
        if row is None:
            raise APIError(404, "skill_not_found", "Instructional skill not found")
        old_desc, old_content = row.description, row.content
        new_name = changes.get("name", row.name) if "name" in changes else row.name
        new_desc = changes.get("description", row.description) if "description" in changes else row.description
        new_content = changes.get("content", row.content).strip() if "content" in changes else row.content
        reject_credentials(f"{new_name}\n{new_desc}\n{new_content}")
        meta_diff: dict[str, Any] = {}
        before_meta: dict[str, Any] = {}
        after_meta: dict[str, Any] = {}
        for col in ("name", "version", "trust", "enabled"):
            if col in changes and getattr(row, col) != changes[col]:
                before_meta[col] = getattr(row, col)
                after_meta[col] = changes[col]
                setattr(row, col, changes[col])
        if new_desc != old_desc:
            row.description = new_desc
            meta_diff["description_changed"] = True
        if new_content != old_content:
            row.content = new_content
            meta_diff["content_before_sha256"] = _sha(old_content)
            meta_diff["content_after_sha256"] = _sha(new_content)
            meta_diff["content_size_bytes"] = len(new_content.encode("utf-8"))
        row.updated_at = datetime.now(timezone.utc)
        await session.flush()
        action = "skill_library.trust_changed" if "trust" in before_meta else "skill_library.updated"
        diff = {"before": before_meta, "after": after_meta, **meta_diff}
        await write_audit(session, action=action, target_type="instructional_skill", target_id=row.id, diff=diff)
        return _serialize(row)

    return await run_write_tx(sf, _w)


@router.delete("/api/skill-library/{skill_id}")
async def delete_instructional_skill(request: Request, skill_id: str) -> dict[str, Any]:
    sf = get_session_factory(request)

    async def _w(session: AsyncSession) -> dict[str, Any]:
        row = await session.get(InstructionalSkill, skill_id)
        if row is None:
            raise APIError(404, "skill_not_found", "Instructional skill not found")
        meta = {"skill_key": row.skill_key, "name": row.name, "trust": row.trust, "origin": row.origin}
        await write_audit(session, action="skill_library.deleted", target_type="instructional_skill", target_id=row.id, diff=meta)
        await session.delete(row)
        await session.flush()
        return {"deleted": True, "id": skill_id}

    return await run_write_tx(sf, _w)
