"""LLM profile, active binding, call recording, and role prompt API routes."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from mendicant.api.deps import (
    get_session_factory,
    paginated_envelope,
    pagination_params,
    write_audit,
)
from mendicant.api.errors import APIError
from mendicant.api.schemas.llm import (
    ActiveLLMSettingsIn,
    LLMProfileFields,
    LLMProfilePatch,
    normalize_protocol,
    resolved_auth_method,
    validate_profile_combination,
)
from mendicant.db.models import (
    AppSetting,
    Engagement,
    LLMCallRecord,
    LLMProfile,
    LLMUsageEvent,
    RoleConfig,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.evidence.artifacts import read_artifact_bytes
from mendicant.llm.profiles import _url_matches, discover_models, test_llm_connection, test_model_capabilities
from mendicant.llm.prompts import ROLES, get_default_prompt, seed_role_configs
from mendicant.security.crypto import encrypt_value
from mendicant.security.redaction import register_secret_value
from mendicant.security.ssrf import UnsafeURLError, validate_outbound_url

logger = logging.getLogger("mendicant.api.routers.llm")

router = APIRouter()


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None and hasattr(value, "isoformat") else None


def _serialize_profile(row: LLMProfile) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "provider": row.provider,
        "provider_type": row.provider_type,
        "protocol": _safe_canonical_protocol(row.protocol),
        "model": row.model,
        "base_url": row.base_url,
        "temperature": row.temperature,
        "max_tokens": row.max_tokens,
        "timeout_s": row.timeout_s,
        "max_concurrent": row.max_concurrent,
        "context_window_k": row.context_window_k,
        "has_api_key": bool(row.api_key_ciphertext),
        "api_key_last4": row.api_key_last4,
        "key_hint": row.api_key_last4,
        "api_key_env": row.api_key_env,
        "auth_method": _effective_row_auth(row),
        "reasoning_effort": row.reasoning_effort,
        "reasoning_budget_tokens": row.reasoning_budget_tokens,
        "extra_params": row.extra_params or {},
        "is_default": bool(row.is_default),
        "is_planner_default": bool(row.is_planner_default),
        "is_worker_default": bool(row.is_worker_default),
        "enabled": bool(row.enabled),
        "health": row.health,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _validate_base_url(url: str) -> None:
    try:
        validate_outbound_url(url, allow_private=True, allow_loopback=True, resolve_dns=False)
    except UnsafeURLError as exc:
        raise APIError(400, "unsafe_base_url", str(exc)) from exc


def _safe_canonical_protocol(value: str | None) -> str:
    try:
        return normalize_protocol(value)
    except ValueError:
        return str(value or "")


def _effective_row_auth(row: LLMProfile) -> str:
    if row.auth_method in ("none", "api_key", "env"):
        return row.auth_method
    if row.api_key_env:
        return "env"
    if row.api_key_ciphertext:
        return "api_key"
    return "none"


def _safe_validation_error(exc: ValidationError) -> APIError:
    safe_errors = [
        {
            "loc": [str(x) for x in e.get("loc", ())],
            "msg": str(e.get("msg", "")),
            "type": str(e.get("type", "value_error")),
        }
        for e in exc.errors()
    ]
    return APIError(400, "invalid_profile", "Invalid LLM profile fields", {"errors": safe_errors})


def _row_profile_view(row: LLMProfile) -> dict[str, Any]:
    return {
        "name": row.name,
        "provider": row.provider,
        "provider_type": row.provider_type,
        "protocol": row.protocol,
        "base_url": row.base_url,
        "model": row.model,
        "temperature": row.temperature,
        "max_tokens": row.max_tokens,
        "context_window_k": row.context_window_k,
        "timeout_s": row.timeout_s,
        "max_concurrent": row.max_concurrent,
        "reasoning_effort": row.reasoning_effort,
        "reasoning_budget_tokens": row.reasoning_budget_tokens,
        "extra_params": dict(row.extra_params or {}),
        "enabled": row.enabled,
    }


async def _reload_pool_best_effort(request: Request) -> None:
    pool = getattr(request.app.state, "llm_pool", None)
    if pool is not None and hasattr(pool, "reload_from_db"):
        try:
            await pool.reload_from_db()
        except Exception as exc:
            logger.warning("pool reload after profile mutation failed: %s", exc)


async def _clear_default_flags(session, data: dict[str, Any]) -> None:
    for flag in ("is_default", "is_planner_default", "is_worker_default"):
        if data.get(flag):
            await session.execute(update(LLMProfile).where(getattr(LLMProfile, flag).is_(True)).values(**{flag: False}))


@router.get("/api/llm-profiles")
async def list_profiles(
    request: Request,
    pagination: tuple[int, int] = Depends(pagination_params),
) -> dict[str, Any]:
    limit, offset = pagination
    sf = get_session_factory(request)

    async def _q(session):
        rows = list((await session.execute(select(LLMProfile).order_by(LLMProfile.created_at.asc(), LLMProfile.id.asc()))).scalars())
        return rows

    rows = await run_read_tx(sf, _q)
    total = len(rows)
    page = rows[offset : offset + limit]
    return paginated_envelope([_serialize_profile(r) for r in page], total, limit, offset)


@router.post("/api/llm-profiles", status_code=201)
async def create_profile(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        model = LLMProfileFields.model_validate(payload)
        data = model.model_dump()
        proto, default_ptype = model.resolved_protocol_and_type()
        data["protocol"] = proto
        data["provider_type"] = data.get("provider_type") or default_ptype
        am = resolved_auth_method(data)
        data["auth_method"] = am
        validate_profile_combination(data, existing_auth=bool(data.get("api_key")))
    except ValidationError as exc:
        raise _safe_validation_error(exc) from exc
    except ValueError as exc:
        raise APIError(400, "invalid_profile", str(exc)) from exc

    _validate_base_url(str(data["base_url"]))
    profile_id = str(uuid.uuid4())
    api_key = data.pop("api_key", None)
    data.pop("clear_api_key", None)
    ciphertext = nonce = last4 = None
    if am == "api_key" and api_key:
        ciphertext, nonce = encrypt_value(str(api_key), aad=f"llm_profile:{profile_id}:api_key")
        last4 = str(api_key)[-4:] if len(str(api_key)) >= 12 else "****"
        register_secret_value(str(api_key))
        data["api_key_env"] = None
        data["auth_method"] = "api_key"
    elif am == "env":
        data["auth_method"] = "env"
    else:
        data["auth_method"] = "none"
        data["api_key_env"] = None
    try:
        async def _w(session):
            await _clear_default_flags(session, data)
            row = LLMProfile(
                id=profile_id,
                api_key_ciphertext=ciphertext,
                api_key_nonce=nonce,
                api_key_last4=last4,
                **data,
            )
            session.add(row)
            await session.flush()
            diff = {k: v for k, v in data.items()}
            if api_key:
                diff["api_key"] = "<set>"
            await write_audit(
                session,
                action="llm_profile.created",
                target_type="llm_profile",
                target_id=profile_id,
                diff=diff,
            )
            return _serialize_profile(row)

        out = await run_write_tx(get_session_factory(request), _w)
    except IntegrityError as exc:
        raise APIError(409, "profile_name_exists", "An LLM profile with this name already exists") from exc
    await _reload_pool_best_effort(request)
    return out


@router.post("/api/llm-profiles/test")
async def test_unsaved_profile(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    if payload.get("base_url"):
        _validate_base_url(str(payload["base_url"]))
    try:
        return await test_llm_connection(
            get_session_factory(request),
            profile_data=payload,
            profile_id=str(payload["profile_id"]) if payload.get("profile_id") else None,
            fetch_models=bool(payload.get("fetch_models")),
        )
    except UnsafeURLError as exc:
        raise APIError(400, "unsafe_base_url", str(exc)) from exc
    except ValueError as exc:
        raise APIError(400, "invalid_profile", str(exc)) from exc


@router.post("/api/llm-profiles/models")
async def discover_models_route(request: Request, payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    body = dict(payload or {})
    if body.get("base_url"):
        _validate_base_url(str(body["base_url"]))
    try:
        return await discover_models(
            get_session_factory(request),
            profile_data=body,
            profile_id=str(body["profile_id"]) if body.get("profile_id") else None,
        )
    except UnsafeURLError as exc:
        raise APIError(400, "unsafe_base_url", str(exc)) from exc
    except ValueError as exc:
        raise APIError(400, "invalid_profile", str(exc)) from exc


@router.post("/api/llm-profiles/capabilities")
async def test_capabilities_route(request: Request, payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    body = dict(payload or {})
    if body.get("base_url"):
        _validate_base_url(str(body["base_url"]))
    try:
        return await test_model_capabilities(
            get_session_factory(request),
            profile_data=body,
            profile_id=str(body["profile_id"]) if body.get("profile_id") else None,
        )
    except UnsafeURLError as exc:
        raise APIError(400, "unsafe_base_url", str(exc)) from exc
    except ValueError as exc:
        raise APIError(400, "invalid_profile", str(exc)) from exc


@router.post("/api/settings/llm/apply")
async def apply_llm_settings(request: Request) -> dict[str, Any]:
    """Reload LLM profile pool from DB (PRD 6.1 apply alias)."""
    pool = getattr(request.app.state, "llm_pool", None)
    loaded = None
    if pool is not None and hasattr(pool, "reload_from_db"):
        await pool.reload_from_db()
        slots = getattr(pool, "_slots", None)
        if isinstance(slots, (dict, list)):
            loaded = len(slots)
    else:
        await _reload_pool_best_effort(request)
    return {"ok": True, "applied": True, "loaded_profiles": loaded}


@router.post("/api/settings/llm/active")
async def set_active_llm_settings(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        body = ActiveLLMSettingsIn.model_validate(payload)
    except ValidationError as exc:
        raise APIError(400, "invalid_profile_binding", str(exc)) from exc
    sf = get_session_factory(request)
    async def _w(session):
        for key, flag in (
            ("default_profile_id", "is_default"),
            ("planner_profile_id", "is_planner_default"),
            ("worker_profile_id", "is_worker_default"),
        ):
            if key not in payload:
                continue
            pid = getattr(body, key)
            await session.execute(update(LLMProfile).values(**{flag: False}))
            if pid is not None:
                target = await session.get(LLMProfile, pid)
                if target is None or not target.enabled:
                    raise APIError(400, "invalid_profile_binding", f"Profile {pid} is missing or disabled")
                target_flag = getattr(LLMProfile, flag)
                await session.execute(update(LLMProfile).where(LLMProfile.id != pid).values(**{flag: False}))
                target.__setattr__(flag, True)
                _ = target_flag
            setting_key = "global_llm_profile_id" if key == "default_profile_id" else None
            if setting_key:
                stmt = sqlite_insert(AppSetting).values(key=setting_key, value_json={"v": pid}, is_secret=False)
                stmt = stmt.on_conflict_do_update(index_elements=["key"], set_={"value_json": {"v": pid}})
                await session.execute(stmt)
        await write_audit(session, action="llm.settings_active_updated", target_type="llm_settings", diff=payload)

    await run_write_tx(sf, _w)
    await _reload_pool_best_effort(request)
    return await _current_active_settings(sf)


async def _current_active_settings(sf) -> dict[str, Any]:
    async def _q(session):
        profiles = list((await session.execute(select(LLMProfile).where(LLMProfile.enabled.is_(True)))).scalars())
        setting = await session.get(AppSetting, "global_llm_profile_id")
        default_pid = next((p.id for p in profiles if p.is_default), None)
        if default_pid is None and setting is not None and isinstance(setting.value_json, dict):
            default_pid = setting.value_json.get("v")
        return {
            "default_profile_id": default_pid,
            "planner_profile_id": next((p.id for p in profiles if p.is_planner_default), None),
            "worker_profile_id": next((p.id for p in profiles if p.is_worker_default), None),
        }

    return await run_read_tx(sf, _q)


@router.get("/api/llm-calls")
async def list_llm_calls(
    request: Request,
    engagement_id: str | None = None,
    task_id: str | None = None,
    role: str | None = None,
    status: str | None = None,
    model: str | None = None,
    pagination: tuple[int, int] = Depends(pagination_params),
) -> dict[str, Any]:
    limit, offset = pagination
    sf = get_session_factory(request)
    eid = engagement_id or task_id

    async def _q(session):
        conds = []
        if eid:
            conds.append(LLMCallRecord.engagement_id == eid)
        if role:
            conds.append(LLMCallRecord.role == role)
        if status:
            conds.append(LLMCallRecord.status == status)
        if model:
            conds.append(LLMCallRecord.model.like(f"%{model}%"))
        total = int(await session.scalar(select(func.count(LLMCallRecord.id)).where(*conds)) or 0)
        rows = list(
            (
                await session.execute(
                    select(LLMCallRecord).where(*conds).order_by(LLMCallRecord.created_at.desc(), LLMCallRecord.id.desc()).limit(limit).offset(offset)
                )
            ).scalars()
        )
        ids = [r.id for r in rows]
        usage_map: dict[str, LLMUsageEvent] = {}
        if ids:
            urows = (await session.execute(select(LLMUsageEvent).where(LLMUsageEvent.llm_call_id.in_(ids)))).scalars().all()
            for u in urows:
                usage_map[u.llm_call_id] = u
        return rows, usage_map, total

    rows, usage_map, total = await run_read_tx(sf, _q)
    items = []
    for r in rows:
        u = usage_map.get(r.id)
        items.append(
            {
                "id": r.id,
                "role": r.role,
                "model": r.model,
                "llm_profile_id": r.llm_profile_id,
                "engagement_id": r.engagement_id,
                "session_id": r.session_id,
                "intent_id": r.intent_id,
                "status": r.status,
                "latency_ms": r.latency_ms,
                "created_at": _iso(r.created_at),
                "input_tokens": u.input_tokens if u else 0,
                "output_tokens": u.output_tokens if u else 0,
                "cached_tokens": u.cached_tokens if u else 0,
                "cache_read_tokens": u.cache_read_tokens if u else 0,
                "cost_usd": u.cost_usd if u else None,
            }
        )
    return paginated_envelope(items, total, limit, offset)


@router.get("/api/llm-calls/{call_id}")
async def get_llm_call(request: Request, call_id: str) -> dict[str, Any]:
    sf = get_session_factory(request)
    session = sf()
    try:
        row = await session.get(LLMCallRecord, call_id)
        if row is None:
            raise APIError(404, "llm_call_not_found", "LLM call record not found")
        u = (
            await session.execute(select(LLMUsageEvent).where(LLMUsageEvent.llm_call_id == call_id).limit(1))
        ).scalars().first()
        request_json = response_json = None
        warnings: list[str] = []
        if row.request_artifact_id:
            try:
                import json

                request_json = json.loads(await read_artifact_bytes(session, row.request_artifact_id))
            except Exception as exc:
                warnings.append(f"request artifact unreadable: {type(exc).__name__}")
        if row.response_artifact_id:
            try:
                import json

                response_json = json.loads(await read_artifact_bytes(session, row.response_artifact_id))
            except Exception as exc:
                warnings.append(f"response artifact unreadable: {type(exc).__name__}")
        return {
            "id": row.id,
            "role": row.role,
            "model": row.model,
            "llm_profile_id": row.llm_profile_id,
            "engagement_id": row.engagement_id,
            "session_id": row.session_id,
            "intent_id": row.intent_id,
            "correlation_id": row.correlation_id,
            "status": row.status,
            "latency_ms": row.latency_ms,
            "created_at": _iso(row.created_at),
            "tool_calls": row.tool_calls,
            "request_artifact_id": row.request_artifact_id,
            "response_artifact_id": row.response_artifact_id,
            "input_tokens": u.input_tokens if u else 0,
            "output_tokens": u.output_tokens if u else 0,
            "cached_tokens": u.cached_tokens if u else 0,
            "cache_read_tokens": u.cache_read_tokens if u else 0,
            "cost_usd": u.cost_usd if u else None,
            "request": request_json,
            "response": response_json,
            "warnings": warnings,
        }
    finally:
        await session.close()


def _serialize_role(row: RoleConfig) -> dict[str, Any]:
    return {
        "role": row.role,
        "system_prompt": row.system_prompt,
        "prompt_is_custom": bool(row.prompt_is_custom),
        "llm_profile_id": row.llm_profile_id,
        "max_steps": row.max_steps,
        "temperature": row.temperature,
        "extra": row.extra or {},
        "estimated_tokens": len(row.system_prompt or "") // 4,
        "updated_at": _iso(row.updated_at),
    }


@router.get("/api/roles")
async def list_roles(request: Request) -> dict[str, Any]:
    sf = get_session_factory(request)
    await seed_role_configs(sf)
    rows = await run_read_tx(sf, lambda s: _read_roles(s))
    return {"items": [_serialize_role(r) for r in rows], "total": len(rows)}


async def _read_roles(session) -> list[RoleConfig]:
    by_role = {r.role: r for r in (await session.execute(select(RoleConfig))).scalars().all()}
    return [by_role[role] for role in ROLES if role in by_role]


@router.get("/api/roles/{role}")
async def get_role(request: Request, role: str) -> dict[str, Any]:
    if role not in ROLES:
        raise APIError(404, "role_not_found", f"Unknown role: {role}")
    sf = get_session_factory(request)
    await seed_role_configs(sf)
    row = await run_read_tx(sf, lambda s: s.get(RoleConfig, role))
    return _serialize_role(row)


@router.patch("/api/roles/{role}")
async def patch_role(request: Request, role: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    if role not in ROLES:
        raise APIError(404, "role_not_found", f"Unknown role: {role}")
    sf = get_session_factory(request)
    await seed_role_configs(sf)
    if "system_prompt" in payload and (
        not isinstance(payload["system_prompt"], str) or not (1 <= len(payload["system_prompt"].strip()) <= 50000)
    ):
        raise APIError(400, "invalid_role_prompt", "system_prompt must be 1..50000 characters")
    if "max_steps" in payload and payload["max_steps"] is not None and not (1 <= int(payload["max_steps"]) <= 200):
        raise APIError(400, "invalid_role", "max_steps must be 1..200")
    if "temperature" in payload and payload["temperature"] is not None and not (0 <= float(payload["temperature"]) <= 2):
        raise APIError(400, "invalid_role", "temperature must be 0..2")

    async def _w(session):
        row = await session.get(RoleConfig, role)
        diff: dict[str, Any] = {}
        if "system_prompt" in payload:
            row.system_prompt = payload["system_prompt"]
            row.prompt_is_custom = True
            diff["system_prompt"] = True
        if "llm_profile_id" in payload:
            pid = payload["llm_profile_id"]
            if pid is not None:
                prof = await session.get(LLMProfile, pid)
                if prof is None:
                    raise APIError(400, "invalid_profile_binding", f"Profile {pid} does not exist")
            row.llm_profile_id = pid
            diff["llm_profile_id"] = pid
        for key in ("max_steps", "temperature"):
            if key in payload:
                setattr(row, key, payload[key])
                diff[key] = payload[key]
        if "extra" in payload and isinstance(payload["extra"], dict):
            row.extra = payload["extra"]
            diff["extra"] = True
        await session.flush()
        await session.refresh(row)
        await write_audit(session, action="role.updated", target_type="role", target_id=role, diff=diff)
        return _serialize_role(row)

    out = await run_write_tx(sf, _w)
    await _reload_pool_best_effort(request)
    return out


@router.post("/api/roles/{role}/reset")
async def reset_role(request: Request, role: str) -> dict[str, Any]:
    if role not in ROLES:
        raise APIError(404, "role_not_found", f"Unknown role: {role}")
    sf = get_session_factory(request)
    await seed_role_configs(sf)

    async def _w(session):
        row = await session.get(RoleConfig, role)
        row.system_prompt = get_default_prompt(role)
        row.prompt_is_custom = False
        await session.flush()
        await session.refresh(row)
        await write_audit(session, action="role.reset", target_type="role", target_id=role, diff={"reset": True})
        return _serialize_role(row)

    return await run_write_tx(sf, _w)


@router.get("/api/llm-profiles/{profile_id}")
async def get_profile(request: Request, profile_id: str) -> dict[str, Any]:
    row = await run_read_tx(get_session_factory(request), lambda s: s.get(LLMProfile, profile_id))
    if row is None:
        raise APIError(404, "profile_not_found", "LLM profile not found")
    return _serialize_profile(row)


@router.patch("/api/llm-profiles/{profile_id}")
async def patch_profile(request: Request, profile_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    sf = get_session_factory(request)
    row = await run_read_tx(sf, lambda s: s.get(LLMProfile, profile_id))
    if row is None:
        raise APIError(404, "profile_not_found", "LLM profile not found")
    try:
        patch_model = LLMProfilePatch.model_validate(payload)
        updates_in = patch_model.model_dump(exclude_unset=True)
        view = _row_profile_view(row)
        view.update(updates_in)
        auth_m = updates_in.get("auth_method")
        if auth_m == "api_key" and "api_key_env" not in updates_in:
            view["api_key_env"] = None
        view["auth_method"] = auth_m
        view["api_key"] = updates_in.get("api_key") if isinstance(updates_in.get("api_key"), str) else None
        if updates_in.get("clear_api_key"):
            view["api_key_env"] = updates_in.get("api_key_env") if "api_key_env" in updates_in else None
        existing_auth = (
            bool(row.api_key_ciphertext)
            and not updates_in.get("clear_api_key")
            and auth_m not in ("none", "env")
        )
        validate_profile_combination(view, existing_auth=existing_auth)
    except ValidationError as exc:
        raise _safe_validation_error(exc) from exc
    except ValueError as exc:
        raise APIError(400, "invalid_profile", str(exc)) from exc

    if "base_url" in updates_in and updates_in["base_url"] is not None:
        _validate_base_url(str(updates_in["base_url"]))

    allowed = {
        "name", "provider", "provider_type", "protocol", "model", "base_url", "temperature",
        "max_tokens", "context_window_k", "timeout_s", "max_concurrent", "reasoning_effort",
        "reasoning_budget_tokens", "extra_params", "is_default", "is_planner_default",
        "is_worker_default", "enabled",
    }
    updates = {k: v for k, v in updates_in.items() if k in allowed}
    if "protocol" in updates:
        updates["protocol"] = normalize_protocol(updates["protocol"])
    if "provider_type" in updates and updates["provider_type"] is None:
        updates.pop("provider_type")

    try:
        async def _w(session):
            target = await session.get(LLMProfile, profile_id)
            if target is None:
                raise APIError(404, "profile_not_found", "LLM profile not found")
            if "base_url" in updates and not _url_matches(target.base_url, updates["base_url"]):
                if (target.api_key_ciphertext or target.api_key_env) and not (
                    updates_in.get("api_key") or updates_in.get("api_key_env") or auth_m == "none"
                    or (updates_in.get("clear_api_key") and not target.api_key_env)
                ):
                    raise APIError(400, "credential_confirmation_required",
                                   "Destination changed. Re-enter credentials or select no authentication.")
            if "name" in updates:
                dup = await session.scalar(select(LLMProfile.id).where(LLMProfile.name == updates["name"], LLMProfile.id != profile_id))
                if dup is not None:
                    raise APIError(409, "profile_name_exists", "An LLM profile with this name already exists")
            await _clear_default_flags(session, updates)
            for k, v in updates.items():
                setattr(target, k, v)

            diff: dict[str, Any] = {k: v for k, v in updates.items()}
            clear_stored = bool(updates_in.get("clear_api_key"))
            new_key = updates_in.get("api_key") if isinstance(updates_in.get("api_key"), str) else None

            if clear_stored or auth_m == "none":
                target.api_key_ciphertext = None
                target.api_key_nonce = None
                target.api_key_last4 = None
                diff["api_key"] = "<cleared>"
            if new_key:
                ct, nonce = encrypt_value(new_key, aad=f"llm_profile:{profile_id}:api_key")
                target.api_key_ciphertext = ct
                target.api_key_nonce = nonce
                target.api_key_last4 = new_key[-4:] if len(new_key) >= 12 else "****"
                register_secret_value(new_key)
                target.api_key_env = None
                diff["api_key"] = "<set>"
            if "api_key_env" in updates_in and not new_key:
                env_val = updates_in.get("api_key_env")
                target.api_key_env = env_val if env_val else None
                if target.api_key_env:
                    target.api_key_ciphertext = None
                    target.api_key_nonce = None
                    target.api_key_last4 = None
            if target.api_key_env and target.api_key_ciphertext:
                target.api_key_ciphertext = None
                target.api_key_nonce = None
                target.api_key_last4 = None
            target.auth_method = (
                "env" if target.api_key_env else ("api_key" if target.api_key_ciphertext else "none")
            )

            await session.flush()
            await session.refresh(target)
            await write_audit(session, action="llm_profile.updated", target_type="llm_profile", target_id=profile_id, diff=diff)
            return _serialize_profile(target)

        out = await run_write_tx(sf, _w)
    except IntegrityError as exc:
        raise APIError(409, "profile_name_exists", "An LLM profile with this name already exists") from exc
    await _reload_pool_best_effort(request)
    return out


@router.delete("/api/llm-profiles/{profile_id}")
async def delete_profile(
    request: Request,
    profile_id: str,
    payload: dict[str, Any] | None = Body(default=None),
) -> dict[str, Any]:
    sf = get_session_factory(request)
    reassign_to = (payload or {}).get("reassign_to_profile_id")
    if reassign_to is not None and reassign_to == profile_id:
        raise APIError(400, "invalid_reassignment", "reassign_to_profile_id cannot equal deleted profile")
    body_row = await run_read_tx(sf, lambda s: s.get(LLMProfile, profile_id))
    if body_row is None:
        raise APIError(404, "profile_not_found", "LLM profile not found")
    if reassign_to is not None:
        target = await run_read_tx(sf, lambda s: s.get(LLMProfile, reassign_to))
        if target is None:
            raise APIError(400, "invalid_reassignment", "reassign_to_profile_id profile not found")

    async def _w(session):
        role_rows = (await session.execute(select(RoleConfig).where(RoleConfig.llm_profile_id == profile_id))).scalars().all()
        engagements = list((await session.execute(select(Engagement).where(Engagement.archived_at.is_(None)))).scalars())
        bound_tasks: list[Engagement] = []
        bindings: list[str] = [f"role:{r.role}" for r in role_rows]
        for eng in engagements:
            cfg = eng.config_json or {}
            rb = cfg.get("role_bindings") if isinstance(cfg, dict) else None
            if isinstance(rb, dict) and profile_id in rb.values():
                bound_tasks.append(eng)
                bindings.append(f"task:{eng.id}")
        if bindings and reassign_to is None:
            raise APIError(409, "profile_in_use", "Profile is bound to roles or tasks", {"bindings": bindings})
        for r in role_rows:
            r.llm_profile_id = reassign_to
        for eng in bound_tasks:
            cfg = dict(eng.config_json or {})
            rb = {k: (reassign_to if v == profile_id else v) for k, v in dict(cfg.get("role_bindings") or {}).items()}
            cfg["role_bindings"] = rb
            eng.config_json = cfg
        target = await session.get(LLMProfile, profile_id)
        await session.delete(target)
        await write_audit(
            session,
            action="llm_profile.deleted",
            target_type="llm_profile",
            target_id=profile_id,
            diff={"reassign_to_profile_id": reassign_to},
        )

    await run_write_tx(sf, _w)
    await _reload_pool_best_effort(request)
    return {"deleted": True, "id": profile_id}


@router.post("/api/llm-profiles/{profile_id}/test")
async def test_saved_profile(request: Request, profile_id: str, payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    sf = get_session_factory(request)
    row = await run_read_tx(sf, lambda s: s.get(LLMProfile, profile_id))
    if row is None:
        raise APIError(404, "profile_not_found", "LLM profile not found")
    body = dict(payload or {})
    try:
        return await test_llm_connection(
            sf,
            profile_data=body,
            profile_id=profile_id,
            fetch_models=bool(body.get("fetch_models")),
        )
    except UnsafeURLError as exc:
        raise APIError(400, "unsafe_base_url", str(exc)) from exc
    except ValueError as exc:
        raise APIError(400, "invalid_profile", str(exc)) from exc


@router.post("/api/llm-profiles/{profile_id}/models")
async def discover_saved_profile_models(request: Request, profile_id: str, payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    sf = get_session_factory(request)
    row = await run_read_tx(sf, lambda s: s.get(LLMProfile, profile_id))
    if row is None:
        raise APIError(404, "profile_not_found", "LLM profile not found")
    body = dict(payload or {})
    if body.get("base_url"):
        _validate_base_url(str(body["base_url"]))
    try:
        return await discover_models(sf, profile_data=body, profile_id=profile_id)
    except UnsafeURLError as exc:
        raise APIError(400, "unsafe_base_url", str(exc)) from exc
    except ValueError as exc:
        raise APIError(400, "invalid_profile", str(exc)) from exc


@router.post("/api/llm-profiles/{profile_id}/capabilities")
async def test_saved_profile_capabilities(request: Request, profile_id: str, payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    sf = get_session_factory(request)
    row = await run_read_tx(sf, lambda s: s.get(LLMProfile, profile_id))
    if row is None:
        raise APIError(404, "profile_not_found", "LLM profile not found")
    body = dict(payload or {})
    try:
        return await test_model_capabilities(sf, profile_data=body, profile_id=profile_id)
    except UnsafeURLError as exc:
        raise APIError(400, "unsafe_base_url", str(exc)) from exc
    except ValueError as exc:
        raise APIError(400, "invalid_profile", str(exc)) from exc
