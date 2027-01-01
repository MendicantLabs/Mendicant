"""Traffic action shortcuts: send-to-chat and create candidate finding (W2-C)."""

from __future__ import annotations

import ipaddress
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.agents.evidence import EvidenceError, WrongEngagementError
from mendicant.api.deps import client_ip, get_session_factory, write_audit
from mendicant.api.errors import APIError
from mendicant.db.models import (
    FINDING_SEVERITIES,
    Artifact,
    AssetNode,
    ChatSession,
    Engagement,
    EngagementAsset,
    Evidence,
    TrafficInteraction,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.evidence.artifacts import read_artifact_bytes
from mendicant.evidence.service import propose_candidate_finding
from mendicant.engine.chat import require_main_agent_session
from mendicant.graphs.asset import upsert_asset
from mendicant.security.redaction import redact_text
from mendicant.tools.executors import data_dir_for_session_factory

router = APIRouter()


def _get_chat_manager(request: Request):
    existing = getattr(request.app.state, "chat_manager", None)
    if existing is not None:
        return existing
    from mendicant.engine.chat import ChatManager

    mgr = ChatManager(
        get_session_factory(request),
        pool=getattr(request.app.state, "llm_pool", None),
        tool_runtime=getattr(request.app.state, "tool_runtime", None),
        mcp_manager=getattr(request.app.state, "mcp_manager", None),
    )
    request.app.state.chat_manager = mgr
    return mgr


def _actor_for(request: Request) -> str:
    user = getattr(request.state, "user", None) or {}
    name = user.get("username") if isinstance(user, dict) else None
    return str(name or "admin")


def _preview(raw: bytes, limit: int = 2000) -> str:
    return redact_text(raw.decode("utf-8", errors="replace")[:limit])


@router.post("/api/traffic/{traffic_id}/send-to-chat")
async def send_traffic_to_chat(
    traffic_id: int,
    request: Request,
    payload: dict | None = Body(default=None),
) -> JSONResponse:
    payload = payload or {}
    chat_session_id = str(payload.get("chat_session_id") or "").strip()
    if not chat_session_id:
        raise APIError(400, "chat_session_required", "chat_session_id is required")
    sf = get_session_factory(request)
    artifact_root = data_dir_for_session_factory(sf) / "artifacts"

    async def _load(session: AsyncSession):
        traffic = await session.get(TrafficInteraction, traffic_id)
        if traffic is None:
            raise APIError(404, "traffic_not_found", "Traffic interaction not found")
        chat_session = await session.get(ChatSession, chat_session_id)
        if chat_session is None or bool(chat_session.archived):
            raise APIError(404, "chat_session_not_found", "Chat session not found")
        require_main_agent_session(chat_session)
        res_snippet = ""
        if traffic.res_body_artifact_id:
            try:
                res_snippet = _preview(await read_artifact_bytes(session, traffic.res_body_artifact_id, artifact_root=artifact_root), 1500)
            except Exception:  # noqa: BLE001 - snippet optional, summary still valid
                res_snippet = ""
        return {
            "method": traffic.method,
            "scheme": traffic.scheme,
            "host": traffic.host,
            "port": traffic.port,
            "path": traffic.path,
            "status_code": traffic.status_code,
            "engagement_id": traffic.engagement_id,
            "snippet": res_snippet,
        }

    info = await run_read_tx(sf, _load)
    url_text = f"{info['scheme']}://{info['host']}:{info['port']}{info['path']}"
    context_text = (
        f"[Traffic context #{traffic_id}] {info['method']} {url_text} -> HTTP {info['status_code']}\n"
        f"traffic_id={traffic_id} host={info['host']} status={info['status_code']} task={info['engagement_id'] or 'unattributed'}\n"
    )
    if info["snippet"]:
        context_text += f"Response body snippet (redacted):\n{info['snippet']}\n"
    context_text = context_text[:20000]

    steer_active_run = bool(payload.get("steer_active_run", False))
    chat_mgr = _get_chat_manager(request)
    # APIError (including 409 chat_run_active when steer_active_run=False) propagates
    # directly to the application error envelope handler.
    result = await chat_mgr.enqueue_message(
        chat_session_id,
        content=context_text,
        steer_active_run=steer_active_run,
    )
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
        result = result[1]
    result = result if isinstance(result, dict) else {}
    run_id = result.get("run_id")
    if run_id is None and isinstance(result.get("run"), dict):
        run_id = result["run"].get("id")
    if run_id is None and isinstance(result.get("id"), str):
        run_id = result.get("id")
    message_id = result.get("message_id")

    async def _audit_tx(session: AsyncSession) -> None:
        await write_audit(
            session,
            action="traffic.sent_to_chat",
            actor=_actor_for(request),
            target_type="traffic_interaction",
            target_id=str(traffic_id),
            remote_ip=client_ip(request),
            diff={
                "chat_session_id": chat_session_id,
                "run_id": str(run_id) if run_id is not None else None,
                "steer_active_run": steer_active_run,
            },
        )

    await run_write_tx(sf, _audit_tx)
    return JSONResponse(
        status_code=202,
        content={
            "chat_session_id": chat_session_id,
            "run_id": run_id,
            "message_id": message_id,
            "traffic_id": traffic_id,
        },
    )


@router.post("/api/traffic/{traffic_id}/finding")
async def create_finding_from_traffic(
    traffic_id: int,
    request: Request,
    payload: dict | None = Body(default=None),
) -> dict[str, Any]:
    payload = payload or {}
    severity = payload.get("severity") or "medium"
    if severity not in FINDING_SEVERITIES:
        raise APIError(400, "invalid_severity", f"Invalid finding severity '{severity}'")
    title_in = payload.get("title")
    if title_in is not None and (not isinstance(title_in, str) or len(title_in.strip()) > 512):
        raise APIError(400, "invalid_title", "title must be a string of at most 512 characters")
    raw_assets = payload.get("asset_ids")
    if raw_assets is not None and not isinstance(raw_assets, list):
        raise APIError(400, "invalid_asset_ids", "asset_ids must be a list of asset IDs")

    sf = get_session_factory(request)
    artifact_root = data_dir_for_session_factory(sf) / "artifacts"

    async def _tx(session: AsyncSession) -> dict[str, Any]:
        traffic = await session.get(TrafficInteraction, traffic_id)
        if traffic is None:
            raise APIError(404, "traffic_not_found", "Traffic interaction not found")
        eng_id = traffic.engagement_id
        eng = await session.get(Engagement, eng_id) if eng_id else None

        asset_ids: list[str] = []
        if raw_assets:
            asset_ids.extend(str(a) for a in raw_assets if a)
        if not asset_ids and traffic.host:
            is_ip = True
            try:
                ipaddress.ip_address(traffic.host)
            except ValueError:
                is_ip = False
            node = await upsert_asset(
                session,
                "ip" if is_ip else "domain",
                traffic.host,
                company=eng.company if eng else "",
                in_scope=bool(eng_id),
                engagement_id=eng_id,
                anchor_to_engagement=bool(eng_id),
            )
            asset_ids.append(node.id)

        if raw_assets and eng_id is not None:
            try:
                for aid in dict.fromkeys(asset_ids):
                    node = await session.get(AssetNode, aid)
                    if node is None:
                        raise EvidenceError("one or more anchored assets do not exist")
                    memberships = list(
                        (
                            await session.execute(
                                select(EngagementAsset).where(
                                    EngagementAsset.asset_node_id == aid
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    own = any(m.engagement_id == eng_id for m in memberships)
                    other_engs = {
                        m.engagement_id for m in memberships if m.engagement_id != eng_id
                    }
                    if not own and other_engs:
                        raise APIError(
                            409,
                            "cross_engagement_asset",
                            "Asset belongs to another engagement and cannot be linked here",
                            {"asset_id": aid},
                        )
                    if not own and not other_engs:
                        await session.execute(
                            sqlite_insert(EngagementAsset)
                            .values(
                                engagement_id=eng_id,
                                asset_node_id=aid,
                                source="operator",
                                in_scope=True,
                                first_seen_at=datetime.now(timezone.utc),
                            )
                            .on_conflict_do_nothing()
                        )
            except EvidenceError as exc:
                raise APIError(400, "invalid_finding", str(exc)) from exc

        ev_ids: list[str] = []
        art_id = traffic.res_body_artifact_id or traffic.req_body_artifact_id
        if art_id is not None:
            art = await session.get(Artifact, art_id)
            if art is not None:
                try:
                    preview = _preview(await read_artifact_bytes(session, art.id, artifact_root=artifact_root))
                except Exception:  # noqa: BLE001 - preview best-effort
                    preview = ""
                ev = Evidence(
                    id=str(uuid.uuid4()),
                    engagement_id=eng_id,
                    tool_name="http_request",
                    source=f"traffic_interaction:{traffic_id}"[:256],
                    acquired_at=traffic.created_at or datetime.now(timezone.utc),
                    sha256=art.sha256,
                    artifact_id=art.id,
                    traffic_interaction_id=traffic_id,
                    content_preview=preview,
                    retention="standard",
                    metadata_json={"traffic_id": traffic_id, "method": traffic.method, "host": traffic.host, "path": traffic.path},
                )
                session.add(ev)
                await session.flush()
                ev_ids.append(ev.id)

        title = (title_in or "").strip() or f"{traffic.method} {traffic.path} (HTTP {traffic.status_code})"
        description = payload.get("description")
        if description is not None and not isinstance(description, str):
            description = None
        if description is None:
            description = f"Candidate finding from HTTP traffic interaction {traffic_id} ({traffic.method} {traffic.scheme}://{traffic.host}:{traffic.port}{traffic.path})."

        try:
            finding = await propose_candidate_finding(
                session,
                engagement_id=eng_id,
                title=title,
                severity=severity,
                description=description,
                asset_ids=asset_ids or None,
                evidence_ids=ev_ids or None,
                actor=_actor_for(request),
            )
        except WrongEngagementError as exc:
            raise APIError(409, "wrong_engagement", str(exc)) from exc
        except EvidenceError as exc:
            raise APIError(400, "invalid_finding", str(exc)) from exc
        except ValueError as exc:
            raise APIError(400, "invalid_finding", str(exc)) from exc

        await write_audit(
            session,
            action="traffic.finding_created",
            actor=_actor_for(request),
            target_type="finding",
            target_id=finding.id,
            remote_ip=client_ip(request),
            diff={"traffic_id": traffic_id, "finding_id": finding.id, "evidence_ids": ev_ids},
        )
        return {
            "finding_id": finding.id,
            "id": finding.id,
            "status": finding.status,
            "evidence_ids": ev_ids,
        }

    return await run_write_tx(sf, _tx)


@router.post("/api/traffic/{traffic_id}/replay")
async def replay_traffic(
    traffic_id: int,
    request: Request,
    body: dict[str, Any] | None = Body(default=None),
) -> dict[str, Any]:
    """Replay a recorded flow through the scope policy gate (never follows redirects blindly)."""
    import time as _time

    import httpx

    from mendicant.agents.scope import EngagementScope
    from mendicant.evidence.artifacts import save_artifact
    from mendicant.tools.policy_gate import PolicyContext, PolicyGate

    body = body or {}
    if not isinstance(body, dict):
        raise APIError(400, "invalid_body", "Request body must be a JSON object")
    sf = get_session_factory(request)

    async def _load(s):
        t = await s.get(TrafficInteraction, traffic_id)
        if t is None:
            raise APIError(404, "traffic_not_found", "Traffic interaction not found")
        eng = await s.get(Engagement, t.engagement_id) if t.engagement_id else None
        req_body = None
        if t.req_body_artifact_id:
            try:
                req_body = await read_artifact_bytes(s, t.req_body_artifact_id)
            except Exception:
                req_body = None
        return t, eng, req_body

    t, eng, req_body = await run_read_tx(sf, _load)
    method = (t.method or "GET").upper()
    path = t.path if t.path.startswith("/") else "/" + t.path
    url = f"{t.scheme}://{t.host}:{t.port}{path}"

    if eng is not None:
        scope = EngagementScope.from_dict(eng.scope_json or {})
        ctx = PolicyContext(
            engagement_id=eng.id,
            scope=scope,
            mode=eng.mode if eng.mode in ("recon", "guided", "auto") else "guided",
            revision=int(eng.policy_revision or 1),
        )
    else:
        if body.get("scope_acknowledged") is not True:
            raise APIError(400, "scope_confirmation_required", "Standalone traffic replay requires scope_acknowledged=true")
        scope = EngagementScope.from_dict(_target_scope_only(t.host))
        ctx = PolicyContext(engagement_id=None, scope=scope, mode="guided", revision=1)

    pg = PolicyGate(sf)
    decision = await pg.evaluate(tool_name="http_request", args={"url": url, "method": method}, category="traffic-assessment", context=ctx)
    if getattr(decision, "blocked_by_scope", False) or (not decision.allowed and decision.reason == "out_of_scope"):
        async def _ab(s):
            await write_audit(
                s,
                action="traffic.replay_blocked",
                target_type="traffic",
                target_id=str(traffic_id),
                remote_ip=client_ip(request),
                diff={"url": url, "method": method},
            )
        await run_write_tx(sf, _ab)
        raise APIError(403, "replay_out_of_scope", "Replay target is blocked by engagement scope policy")
    if (not decision.allowed or decision.requires_approval) and body.get("confirmed") is not True:
        raise APIError(409, "replay_requires_confirmation", "Replay requires confirmation by policy; pass confirmed=true", {"reason": decision.reason})

    hop_headers = {"host", "connection", "content-length", "transfer-encoding", "keep-alive", "proxy-connection", "upgrade"}
    headers = {str(k): str(v) for k, v in (t.req_headers or {}).items() if str(k).lower() not in hop_headers}

    t0 = _time.monotonic()
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=20.0, follow_redirects=False) as client:
            resp = await client.request(method, url, headers=headers, content=req_body)
    except httpx.HTTPError as exc:
        raise APIError(502, "replay_failed", f"Replay transport error: {type(exc).__name__}") from exc
    elapsed = round((_time.monotonic() - t0) * 1000.0, 2)
    raw = resp.content[: 2 * 1024 * 1024]
    preview = redact_text(raw.decode("utf-8", errors="replace"))[:2000]

    async def _save(s):
        art = await save_artifact(
            s,
            raw,
            engagement_id=t.engagement_id,
            kind="tool_output",
            filename=f"replay-{traffic_id}-{int(_time.time())}.body",
            mime_type=resp.headers.get("content-type", "application/octet-stream"),
        )
        await write_audit(
            s,
            action="traffic.replay",
            target_type="traffic",
            target_id=str(traffic_id),
            remote_ip=client_ip(request),
            diff={"url": url, "method": method, "status_code": resp.status_code, "artifact_id": art.id},
        )
        return art.id

    aid = await run_write_tx(sf, _save)
    return {
        "url": url,
        "method": method,
        "status_code": resp.status_code,
        "duration_ms": elapsed,
        "size_bytes": len(raw),
        "body_preview": preview,
        "artifact_id": aid,
        "download_url": f"/api/artifacts/{aid}/raw",
    }


def _target_scope_only(host: str) -> dict[str, Any]:
    try:
        ipaddress.ip_address(host)
        return {"allowed_networks": [host], "allowed_domains": [], "allowed_ports": []}
    except ValueError:
        return {"allowed_networks": [], "allowed_domains": [host], "allowed_ports": []}
