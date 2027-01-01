"""Approval inbox and persistent trusted-rule REST routes."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.api.deps import (
    get_session_factory,
    paginated_envelope,
    pagination_params,
    write_audit,
)
from mendicant.api.errors import APIError
from mendicant.api.schemas.approvals import ApproveBody, RejectBody
from mendicant.db.models import Intent, ToolApproval, TrustedRule
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.tools.approvals import AlreadyDecidedError, get_approval_service, static_risk_summary

router = APIRouter()


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _rule_dict(row: TrustedRule) -> dict[str, Any]:
    return {
        "id": row.id,
        "engagement_id": row.engagement_id,
        "task_id": row.engagement_id,
        "tool_name": row.tool_name,
        "rule_type": row.rule_type,
        "rule_value": row.rule_value,
        "created_by": row.created_by,
        "created_at": _iso(row.created_at),
    }


async def _approval_dicts(session: AsyncSession, rows: list[ToolApproval]) -> list[dict[str, Any]]:
    intent_ids = {r.intent_id for r in rows if r.intent_id}
    worker_by_intent: dict[str, str | None] = {}
    if intent_ids:
        irows = (await session.execute(select(Intent.id, Intent.worker_id).where(Intent.id.in_(intent_ids)))).all()
        worker_by_intent = {r[0]: r[1] for r in irows}
    out = []
    for r in rows:
        meta = dict(r.metadata_json or {})
        out.append(
            {
                "id": r.id,
                "tool_name": r.tool_name,
                "args": r.args,
                "args_sha256": r.args_sha256,
                "policy_revision": r.policy_revision,
                "category": meta.get("category") or r.safety_class,
                "safety_class": r.safety_class,
                "intent_id": r.intent_id,
                "worker_id": worker_by_intent.get(r.intent_id) if r.intent_id else None,
                "summary_of_risk": meta.get("summary_of_risk") or static_risk_summary(r.tool_name, r.args),
                "status": r.status,
                "decided_by": r.decided_by,
                "decided_at": _iso(r.decided_at),
                "decided_via": r.decided_via,
                "expires_at": _iso(r.expires_at),
                "created_at": _iso(r.created_at),
                "engagement_id": r.engagement_id,
                "task_id": r.engagement_id,
                "metadata": meta,
            }
        )
    return out


async def _fetch_approval_dict(session: AsyncSession, approval_id: str) -> dict[str, Any]:
    row = await session.get(ToolApproval, approval_id)
    if row is None:
        raise APIError(404, "approval_not_found", "Approval not found")
    return (await _approval_dicts(session, [row]))[0]


def _map_decided_error(exc: AlreadyDecidedError) -> APIError:
    if exc.current_status == "missing":
        return APIError(404, "approval_not_found", "Approval not found", {"current_status": "missing"})
    return APIError(
        409,
        "already_decided",
        "Approval has already been decided",
        {"already_decided": True, "current_status": exc.current_status},
    )


@router.get("/api/approvals/trusted-rules")
async def list_trusted_rules(
    task_id: str | None = None,
    page: tuple[int, int] = Depends(pagination_params),
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    limit, offset = page

    async def _q(session: AsyncSession):
        conds = [TrustedRule.engagement_id == task_id] if task_id else []
        total = (await session.execute(select(func.count()).select_from(TrustedRule).where(*conds))).scalar_one()
        rows = (
            await session.execute(
                select(TrustedRule).where(*conds).order_by(TrustedRule.created_at.desc()).limit(limit).offset(offset)
            )
        ).scalars().all()
        return [_rule_dict(r) for r in rows], int(total)

    items, total = await run_read_tx(session_factory, _q)
    return paginated_envelope(items, total, limit, offset)


@router.delete("/api/approvals/trusted-rules/{rule_id}")
async def delete_trusted_rule(
    rule_id: str,
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    async def _tx(session: AsyncSession) -> bool:
        row = await session.get(TrustedRule, rule_id)
        if row is None:
            return False
        info = {"rule_type": row.rule_type, "rule_value": row.rule_value, "engagement_id": row.engagement_id}
        await session.delete(row)
        await write_audit(
            session,
            action="trusted_rule.deleted",
            target_type="trusted_rule",
            target_id=rule_id,
            diff=info,
        )
        return True

    ok = await run_write_tx(session_factory, _tx)
    if not ok:
        raise APIError(404, "trusted_rule_not_found", "Trusted rule not found")
    return {"deleted": True}


@router.get("/api/approvals")
async def list_approvals(
    status: str | None = None,
    task_id: str | None = None,
    page: tuple[int, int] = Depends(pagination_params),
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    limit, offset = page

    async def _q(session: AsyncSession):
        conds = []
        if status:
            statuses = [s.strip() for s in status.split(",") if s.strip()]
            if len(statuses) == 1:
                conds.append(ToolApproval.status == statuses[0])
            elif statuses:
                conds.append(ToolApproval.status.in_(statuses))
        if task_id:
            conds.append(ToolApproval.engagement_id == task_id)
        total = (
            await session.execute(select(func.count()).select_from(ToolApproval).where(*conds))
        ).scalar_one()
        pending_count = (
            await session.execute(
                select(func.count()).select_from(ToolApproval).where(ToolApproval.status == "pending")
            )
        ).scalar_one()
        rows = list(
            (
                await session.execute(
                    select(ToolApproval)
                    .where(*conds)
                    .order_by(ToolApproval.created_at.desc(), ToolApproval.id.asc())
                    .limit(limit)
                    .offset(offset)
                )
            ).scalars().all()
        )
        items = await _approval_dicts(session, rows)
        return items, int(total), int(pending_count)

    items, total, pending_count = await run_read_tx(session_factory, _q)
    return {**paginated_envelope(items, total, limit, offset), "pending_count": pending_count}


@router.post("/api/approvals/{approval_id}/approve")
async def approve_approval(
    approval_id: str,
    body: ApproveBody,
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    service = get_approval_service(session_factory)
    try:
        await service.approve(
            approval_id,
            edited_args=body.edited_args,
            trust_scope=body.trust_scope,
        )
    except AlreadyDecidedError as exc:
        raise _map_decided_error(exc) from exc

    async def _q(session: AsyncSession):
        return await _fetch_approval_dict(session, approval_id)

    return await run_read_tx(session_factory, _q)


@router.post("/api/approvals/{approval_id}/reject")
async def reject_approval(
    approval_id: str,
    body: RejectBody | None = None,
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    service = get_approval_service(session_factory)
    try:
        await service.reject(approval_id, reason=(body.reason if body else None))
    except AlreadyDecidedError as exc:
        raise _map_decided_error(exc) from exc

    async def _q(session: AsyncSession):
        return await _fetch_approval_dict(session, approval_id)

    return await run_read_tx(session_factory, _q)


@router.get("/api/approvals/{approval_id}")
async def get_approval(
    approval_id: str,
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    async def _q(session: AsyncSession):
        return await _fetch_approval_dict(session, approval_id)

    return await run_read_tx(session_factory, _q)
