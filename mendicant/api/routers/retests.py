"""One-click finding retest API routes (PRD 6.9, Section 8)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select

import logging

from mendicant.api.deps import client_ip, get_session_factory, write_audit
from mendicant.api.errors import APIError
from mendicant.db.models import Engagement, Finding, FindingRetest
from mendicant.db.tx import run_read_tx, run_write_tx

logger = logging.getLogger(__name__)

router = APIRouter()


def _get_retest_manager(request: Request):
    rm = getattr(request.app.state, "retest_manager", None)
    if rm is None:
        from mendicant.retest.runner import RetestManager

        rm = RetestManager(
            get_session_factory(request),
            pool=getattr(request.app.state, "llm_pool", None),
            tool_runtime=getattr(request.app.state, "tool_runtime", None),
        )
        request.app.state.retest_manager = rm
    return rm


def _session_url(session_id: str | None, engagement_id: str | None) -> str | None:
    if not session_id:
        return None
    if not engagement_id:
        return f"/tasks?session={session_id}"
    return f"/tasks/{engagement_id}?chat=open&session={session_id}"


def _serialize(row: FindingRetest) -> dict[str, Any]:
    return {
        "id": row.id,
        "retest_id": row.id,
        "finding_id": row.finding_id,
        "status": row.status,
        "conclusion": row.conclusion,
        "context_note": row.context_note,
        "constraints": row.constraints_text,
        "notes": row.notes,
        "session_id": row.session_id,
        "run_id": row.run_id,
        "llm_profile_id": row.llm_profile_id,
        "evidence_ids": list(row.evidence_ids or []),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
    }


@router.post("/api/findings/{finding_id}/retest", status_code=202)
async def start_finding_retest(
    finding_id: str,
    request: Request,
    body: dict[str, Any] | None = Body(default=None),
) -> JSONResponse:
    rm = _get_retest_manager(request)
    # Retest manager returns serialized row dict (already JSON-safe).
    data, _created = await rm.start_retest(finding_id, body)
    return JSONResponse(status_code=202, content=data)


@router.get("/api/findings/{finding_id}/retests")
async def list_finding_retests(
    finding_id: str,
    request: Request,
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    async def _q(session):
        f = await session.get(Finding, finding_id)
        if f is None:
            raise APIError(404, "finding_not_found", "Finding not found")
        rows = list(
            (
                await session.execute(
                    select(FindingRetest)
                    .where(FindingRetest.finding_id == finding_id)
                    .order_by(FindingRetest.created_at.desc(), FindingRetest.id.desc())
                    .limit(200)
                )
            ).scalars().all()
        )
        items = [_serialize(r) for r in rows]
        for item in items:
            item["session_url"] = _session_url(item["session_id"], f.engagement_id)
        return {"items": items, "total": len(items), "retest_status": f.retest_status}

    return await run_read_tx(session_factory, _q)


@router.get("/api/retests/{retest_id}")
async def get_retest(retest_id: str, request: Request) -> dict[str, Any]:
    rm = _get_retest_manager(request)
    data = await rm.get_retest_detail(retest_id)
    data["session_url"] = _session_url(data.get("session_id"), data.get("engagement_id"))
    data["deep_link"] = data["session_url"]
    return data


@router.post("/api/retests/{retest_id}/cancel")
async def cancel_retest(retest_id: str, request: Request) -> dict[str, Any]:
    rm = _get_retest_manager(request)
    data = await rm.cancel_retest(retest_id)
    sf = get_session_factory(request)
    actor = getattr(request.state, "user", {}).get("username", "admin")
    remote = client_ip(request)
    corr = getattr(request.state, "correlation_id", None)

    async def _audit_cancel(session):
        await write_audit(
            session,
            action="finding.retest_cancelled",
            actor=actor,
            target_type="retest",
            target_id=retest_id,
            remote_ip=remote,
            diff={"status": data.get("status"), "finding_id": data.get("finding_id")},
            correlation_id=corr,
        )

    try:
        await run_write_tx(sf, _audit_cancel)
    except Exception:  # noqa: BLE001 - cancel already applied
        logger.warning("failed to write retest.cancelled audit row", exc_info=True)
    return {"retest_id": retest_id, "status": data["status"], "cancelled": data["status"] == "cancelled", "retest": data}


@router.get("/api/tasks/{task_id}/retests")
async def list_task_retests(
    task_id: str,
    request: Request,
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    """Convenience listing for Task Detail Retests tab (PRD FR-UI-04)."""
    from mendicant.db.models import Finding as _F

    async def _q(session):
        eng = await session.get(Engagement, task_id)
        if eng is None:
            raise APIError(404, "task_not_found", "Task not found")
        rows = list(
            (
                await session.execute(
                    select(FindingRetest, _F.title)
                    .join(_F, _F.id == FindingRetest.finding_id)
                    .where(_F.engagement_id == task_id)
                    .order_by(FindingRetest.created_at.desc(), FindingRetest.id.desc())
                    .limit(200)
                )
            ).all()
        )
        items = []
        for r, title in rows:
            d = _serialize(r)
            d["finding_title"] = title
            d["session_url"] = _session_url(r.session_id, task_id)
            items.append(d)
        return {"items": items, "total": len(items)}

    return await run_read_tx(session_factory, _q)
