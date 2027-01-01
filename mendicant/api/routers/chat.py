"""Chat sessions, non-blocking messages, run cancellation, and steering routes."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Body, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from mendicant.api.deps import get_session_factory, paginated_envelope, write_audit
from mendicant.api.errors import APIError
from mendicant.api.schemas.chat import ChatMessageCreate
from mendicant.db.models import (
    AppSetting,
    ChatMessage,
    ChatRun,
    ChatSession,
    Engagement,
    LLMProfile,
    SteeringAction,
    WorkerStep,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.chat import require_main_agent_session

router = APIRouter()

VALID_MODES = ("recon", "guided", "auto")
ACTIVE_RUN_STATUSES = ("queued", "running")


class SessionCreateBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    engagement_id: str | None = None
    title: str | None = "New chat"
    mode: str | None = None
    autonomy_acknowledged: StrictBool = False
    llm_profile_id: str | None = None
    scope: dict[str, Any] | None = None


class SessionPatchBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str | None = None
    mode: str | None = None
    archived: StrictBool | None = None
    autonomy_acknowledged: StrictBool | None = None
    llm_profile_id: str | None = None


class SteeringConfirmBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    action_id: str | None = None
    steering_action_id: str | None = None
    approve: StrictBool | None = None
    confirm: StrictBool | None = None
    decision: str | None = None


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None and hasattr(value, "isoformat") else None


def get_chat_manager(request: Request):
    mgr = getattr(request.app.state, "chat_manager", None)
    if mgr is None:
        from mendicant.engine.chat import ChatManager

        tm = getattr(request.app.state, "task_manager", None)
        waker = getattr(tm, "notify_task", None)
        mgr = ChatManager(
            get_session_factory(request),
            pool=getattr(request.app.state, "llm_pool", None),
            tool_runtime=getattr(request.app.state, "tool_runtime", None),
            mcp_manager=getattr(request.app.state, "mcp_manager", None),
            task_waker=waker,
        )
        request.app.state.chat_manager = mgr
    return mgr


def _serialize_session(row: ChatSession, active_run_id: str | None = None) -> dict[str, Any]:
    return {
        "id": row.id,
        "session_id": row.id,
        "engagement_id": row.engagement_id,
        "kind": row.kind,
        "participant_role": row.participant_role,
        "participant_subject_id": row.participant_subject_id,
        "participant_incarnation_id": row.participant_incarnation_id,
        "title": row.title,
        "mode": row.mode,
        "llm_profile_id": row.llm_profile_id,
        "sandbox_id": row.sandbox_id,
        "archived": bool(row.archived),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "active_run_id": active_run_id,
    }


def _serialize_message(row: ChatMessage) -> dict[str, Any]:
    return {
        "id": row.id,
        "session_id": row.session_id,
        "run_id": row.run_id,
        "role": row.role,
        "content": row.content,
        "payload": row.payload if isinstance(row.payload, dict) else {},
        "created_at": _iso(row.created_at),
    }


def _validate_title(value: Any) -> str:
    if not isinstance(value, str) or not (1 <= len(value) <= 256) or not value.strip():
        raise APIError(400, "invalid_title", "title must be a string of 1..256 characters")
    return value


def _validate_mode(value: Any) -> str:
    if not isinstance(value, str) or value not in VALID_MODES:
        raise APIError(
            400,
            "invalid_mode",
            "mode must be one of recon, guided, auto",
        )
    return value


@router.get("/api/chat/sessions")
async def list_chat_sessions(
    request: Request,
    engagement_id: str | None = None,
    kind: str | None = None,
    archived: bool = False,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    sf = get_session_factory(request)

    async def _q(session):
        conds = [ChatSession.archived.is_(bool(archived))]
        if engagement_id is not None:
            if engagement_id in ("standalone", "None"):
                conds.append(ChatSession.engagement_id.is_(None))
            else:
                conds.append(ChatSession.engagement_id == engagement_id)
        if kind is not None:
            conds.append(ChatSession.kind == kind)
        total = int(
            await session.scalar(select(func.count(ChatSession.id)).where(*conds)) or 0
        )
        rows = list(
            (
                await session.execute(
                    select(ChatSession)
                    .where(*conds)
                    .order_by(ChatSession.updated_at.desc(), ChatSession.id.desc())
                    .offset(offset)
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        page_ids = [r.id for r in rows]
        active_map: dict[str, str] = {}
        if page_ids:
            act_rows = (
                await session.execute(
                    select(ChatRun.session_id, ChatRun.id).where(
                        ChatRun.session_id.in_(page_ids),
                        ChatRun.status.in_(ACTIVE_RUN_STATUSES),
                    )
                )
            ).all()
            for sid, rid in act_rows:
                active_map.setdefault(sid, rid)
        return [_serialize_session(r, active_map.get(r.id)) for r in rows], total

    items, total = await run_read_tx(sf, _q)
    return paginated_envelope(items, total, limit, offset)


@router.post("/api/chat/sessions", status_code=200)
async def create_chat_session(
    request: Request, payload: SessionCreateBody | None = Body(default=None)
) -> dict[str, Any]:
    body = payload.model_dump() if payload is not None else {}
    sf = get_session_factory(request)
    eid = body.get("engagement_id")
    if eid is not None and (not isinstance(eid, str) or not eid.strip()):
        raise APIError(400, "invalid_engagement_id", "engagement_id must be a string ID")
    title = _validate_title(body.get("title", "New chat"))
    mode = _validate_mode(body["mode"]) if body.get("mode") is not None else (
        "recon" if eid is None else "guided"
    )
    if mode == "auto" and body.get("autonomy_acknowledged") is not True:
        raise APIError(
            400,
            "autonomy_ack_required",
            "autonomy_acknowledged=true is required to enable auto mode",
        )
    profile_id = body.get("llm_profile_id")
    session_id = str(uuid.uuid4())

    async def _tx(session):
        if eid is not None:
            eng = await session.get(Engagement, eid)
            if eng is None:
                raise APIError(404, "task_not_found", "Engagement not found")
        if profile_id is not None:
            prof = await session.get(LLMProfile, profile_id)
            if prof is None:
                raise APIError(400, "invalid_llm_profile", "LLM profile does not exist")
        row = ChatSession(
            id=session_id,
            engagement_id=eid,
            kind="task" if eid is not None else "standalone",
            title=title,
            mode=mode,
            llm_profile_id=profile_id,
            archived=False,
        )
        session.add(row)
        await session.flush()
        await write_audit(
            session,
            action="chat.session_created",
            target_type="chat_session",
            target_id=session_id,
            diff={
                "engagement_id": eid,
                "kind": row.kind,
                "mode": mode,
                "autonomy_acknowledged": bool(body.get("autonomy_acknowledged")),
            },
        )
        return _serialize_session(row, None)

    return await run_write_tx(sf, _tx)


@router.get("/api/chat/sessions/{session_id}")
async def get_chat_session(request: Request, session_id: str) -> dict[str, Any]:
    sf = get_session_factory(request)

    async def _q(session):
        row = await session.get(ChatSession, session_id)
        if row is None:
            raise APIError(404, "chat_session_not_found", "Chat session not found")
        active_id = (
            await session.execute(
                select(ChatRun.id).where(
                    ChatRun.session_id == session_id,
                    ChatRun.status.in_(ACTIVE_RUN_STATUSES),
                )
            )
        ).scalar_one_or_none()
        return _serialize_session(row, active_id)

    return await run_read_tx(sf, _q)


@router.patch("/api/chat/sessions/{session_id}")
async def patch_chat_session(
    request: Request,
    session_id: str,
    payload: SessionPatchBody | None = Body(default=None),
) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True) if payload is not None else {}
    sf = get_session_factory(request)

    async def _tx(session):
        row = await session.get(ChatSession, session_id)
        if row is None:
            raise APIError(404, "chat_session_not_found", "Chat session not found")
        diff: dict[str, Any] = {}
        if "title" in body and body["title"] is not None:
            new_title = _validate_title(body["title"])
            diff["title"] = {"before": row.title, "after": new_title}
            row.title = new_title
        if "mode" in body and body["mode"] is not None:
            new_mode = _validate_mode(body["mode"])
            if new_mode == "auto" and body.get("autonomy_acknowledged") is not True:
                raise APIError(
                    400,
                    "autonomy_ack_required",
                    "autonomy_acknowledged=true is required to enable auto mode",
                )
            diff["mode"] = {"before": row.mode, "after": new_mode}
            row.mode = new_mode
        if "llm_profile_id" in body:
            pid = body["llm_profile_id"]
            if pid is not None:
                prof = await session.get(LLMProfile, pid)
                if prof is None:
                    raise APIError(400, "invalid_llm_profile", "LLM profile does not exist")
            diff["llm_profile_id"] = {"before": row.llm_profile_id, "after": pid}
            row.llm_profile_id = pid
        if "archived" in body and body["archived"] is not None:
            diff["archived"] = {"before": bool(row.archived), "after": bool(body["archived"])}
            row.archived = bool(body["archived"])
        row.updated_at = datetime.now(timezone.utc)
        await session.flush()
        if diff:
            await write_audit(
                session,
                action="chat.session_updated",
                target_type="chat_session",
                target_id=session_id,
                diff=diff,
            )
        return _serialize_session(row, None)

    return await run_write_tx(sf, _tx)


@router.delete("/api/chat/sessions/{session_id}")
async def delete_chat_session(
    request: Request,
    session_id: str,
    delete_standalone_findings: bool = False,
) -> dict[str, Any]:
    # Findings are preserved by default per PRD (delete_standalone_findings default False);
    # standalone graph findings are never cascade-deleted implicitly by session cleanup.
    _ = delete_standalone_findings
    sf = get_session_factory(request)
    cm = get_chat_manager(request)

    active_id = None
    entry = cm._active.get(session_id)
    if entry is not None:
        active_id = entry.get("run_id")

    async def _active_id_q(session):
        return await session.scalar(
            select(ChatRun.id).where(
                ChatRun.session_id == session_id,
                ChatRun.status.in_(ACTIVE_RUN_STATUSES),
            )
        )

    active_id = active_id or await run_read_tx(sf, _active_id_q)
    if active_id is not None:
        raise APIError(
            409,
            "chat_run_active",
            "Cannot delete a chat session with an active run",
            {"active_run_id": active_id},
        )

    async def _tx(session):
        sess = await session.get(ChatSession, session_id)
        if sess is None:
            raise APIError(404, "chat_session_not_found", "Chat session not found")
        await session.execute(delete(ChatMessage).where(ChatMessage.session_id == session_id))
        await session.execute(delete(ChatRun).where(ChatRun.session_id == session_id))
        await session.execute(
            delete(SteeringAction).where(SteeringAction.session_id == session_id)
        )
        await session.execute(
            delete(WorkerStep).where(WorkerStep.session_id == session_id)
        )
        await session.execute(
            delete(AppSetting).where(AppSetting.key == f"chat_scope:{session_id}")
        )
        await session.execute(delete(ChatSession).where(ChatSession.id == session_id))
        await write_audit(
            session,
            action="chat.session_deleted",
            target_type="chat_session",
            target_id=session_id,
            diff={"engagement_id": sess.engagement_id, "kind": sess.kind},
        )
        return True

    try:
        await run_write_tx(sf, _tx)
    except IntegrityError as exc:
        raise APIError(
            409,
            "chat_run_active",
            "Session is busy and cannot be deleted right now",
        ) from exc

    await cm.forget_session(session_id)
    return {"deleted": True, "id": session_id}


@router.get("/api/chat/sessions/{session_id}/messages")
async def list_chat_messages(
    request: Request,
    session_id: str,
    before_id: int | None = None,
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    sf = get_session_factory(request)

    async def _q(session):
        sess = await session.get(ChatSession, session_id)
        if sess is None:
            raise APIError(404, "chat_session_not_found", "Chat session not found")
        conds = [ChatMessage.session_id == session_id]
        if before_id is not None:
            conds.append(ChatMessage.id < before_id)
        rows = list(
            (
                await session.execute(
                    select(ChatMessage)
                    .where(*conds)
                    .order_by(ChatMessage.id.desc())
                    .limit(limit + 1)
                )
            )
            .scalars()
            .all()
        )
        has_more = len(rows) > limit
        page = rows[:limit]
        return [_serialize_message(r) for r in page], has_more

    items, has_more = await run_read_tx(sf, _q)
    info = await get_chat_manager(request).active_run_info(session_id)
    active = info.get("active_run")
    if active is not None:
        active = dict(active)
        active["partial_text"] = info.get("partial_text", "")
        active["pending_approval_ids"] = info.get("pending_approval_ids", [])
    return {
        "items": items,
        "messages": items,
        "active_run": active,
        "has_more": has_more,
        "limit": limit,
        "session_id": session_id,
    }


@router.post("/api/chat/sessions/{session_id}/messages")
async def post_chat_message(
    request: Request, session_id: str, body: ChatMessageCreate
) -> JSONResponse:
    sf = get_session_factory(request)

    async def _validate_participant_route(session):
        row = await session.get(ChatSession, session_id)
        if row is None:
            raise APIError(404, "chat_session_not_found", "Chat session not found")
        require_main_agent_session(row)

    await run_read_tx(sf, _validate_participant_route)
    res = await get_chat_manager(request).enqueue_message(
        session_id,
        content=body.content,
        steer_mode=body.steer_mode,
        steer_active_run=body.steer_active_run,
        image_artifact_ids=body.image_artifact_ids,
    )
    actor = getattr(request.state, "user", {}).get("username", "admin")

    async def _audit_msg(session):
        await write_audit(
            session,
            action="chat.message_enqueued",
            actor=actor,
            target_type="chat_session",
            target_id=session_id,
            diff={
                "session_id": session_id,
                "run_id": res.get("run_id") or res.get("id"),
                "content_chars": len(body.content or ""),
                "steer_mode": bool(body.steer_mode),
                "image_count": len(body.image_artifact_ids or []),
            },
        )

    try:
        await run_write_tx(sf, _audit_msg)
    except Exception:  # noqa: BLE001 - message already enqueued
        import logging

        logging.getLogger(__name__).warning("audit failed for chat.message_enqueued", exc_info=True)
    return JSONResponse(status_code=202, content=res)


@router.get("/api/chat/sessions/{session_id}/active-run")
async def get_chat_active_run(request: Request, session_id: str) -> dict[str, Any]:
    return await get_chat_manager(request).active_run_info(session_id)


@router.post("/api/chat/runs/{run_id}/cancel")
async def cancel_chat_run(
    request: Request, run_id: str, payload: dict[str, Any] | None = Body(default=None)
) -> dict[str, Any]:
    _ = payload
    out = await get_chat_manager(request).cancel_run(run_id)
    sf = get_session_factory(request)
    actor = getattr(request.state, "user", {}).get("username", "admin")

    async def _audit_cancel_run(session):
        await write_audit(
            session,
            action="chat.run_cancel_requested",
            actor=actor,
            target_type="chat_run",
            target_id=run_id,
            diff={"run_id": run_id, "status": out.get("status")},
        )

    try:
        await run_write_tx(sf, _audit_cancel_run)
    except Exception:  # noqa: BLE001 - cancel already applied
        import logging

        logging.getLogger(__name__).warning("audit failed for chat.run_cancel_requested", exc_info=True)
    return out


@router.post("/api/chat/sessions/{session_id}/steering/confirm")
async def confirm_chat_steering(
    request: Request,
    session_id: str,
    payload: SteeringConfirmBody | None = Body(default=None),
) -> dict[str, Any]:
    from mendicant.engine.steering import SteeringEngine

    body = payload.model_dump(exclude_unset=True) if payload is not None else {}
    action_id = body.get("action_id") or body.get("steering_action_id")
    if not action_id or not isinstance(action_id, str):
        raise APIError(400, "invalid_steering_action", "action_id is required")
    if body.get("approve") is not None:
        approve_val = body["approve"]
    elif body.get("confirm") is not None:
        approve_val = body["confirm"]
    elif "decision" in body and body["decision"] is not None:
        approve_val = str(body["decision"]).strip().lower() in (
            "apply",
            "approve",
            "confirm",
            "approved",
            "yes",
        )
    else:
        approve_val = True

    engine = SteeringEngine(
        get_session_factory(request), chat_manager=get_chat_manager(request)
    )
    return await engine.confirm(
        session_id,
        action_id=action_id,
        approve=approve_val,
        decided_by="operator",
    )


__all__ = ["router", "get_chat_manager"]
