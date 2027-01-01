"""Findings, verification, evidence links/raw download, and export routes."""

from __future__ import annotations

import csv
import io
import re
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import PlainTextResponse, Response

from mendicant.agents.evidence import (
    EvidenceError,
    ProvenanceError,
    UnsupportedClaimError,
    WrongEngagementError,
    retract_finding,
    verify_finding,
)
from mendicant.agents.scope import EngagementScope
from mendicant.api.deps import (
    get_session_factory,
    paginated_envelope,
    pagination_params,
    write_audit,
    client_ip,
)
from mendicant.api.errors import APIError
from mendicant.api.schemas.findings import (
    EvidenceLinkBody,
    FindingPatch,
    FindingDispositionBody,
    FindingRetractBody,
    FindingVerifyBody,
)
from mendicant.db.models import (
    Artifact,
    AssetNode,
    AuditLog,
    Engagement,
    Evidence,
    Finding,
    FindingAsset,
    FindingEvidence,
    FindingRetest,
    TrafficInteraction,
    VerificationRecord,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.events.outbox import record_event
from mendicant.evidence.artifacts import read_artifact_bytes, save_artifact
from mendicant.evidence.service import (
    link_evidence_to_finding,
    propose_candidate_finding,
    unlink_evidence_from_finding,
    update_finding,
)
from mendicant.security.redaction import redact_text

router = APIRouter()

_SEVERITIES = ("critical", "high", "medium", "low", "info")
_STATUSES = ("verified", "candidate", "pending", "retracted")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _escape_like(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _finding_conditions(params: Any) -> list[Any]:
    conds = []
    severity = params.get("severity")
    if severity:
        sev_list = [s.strip() for s in str(severity).split(",") if s.strip()]
        if len(sev_list) == 1:
            conds.append(Finding.severity == sev_list[0])
        elif sev_list:
            conds.append(Finding.severity.in_(sev_list))
    status = params.get("status")
    if status:
        st_list = [s.strip() for s in str(status).split(",") if s.strip()]
        if len(st_list) == 1:
            conds.append(Finding.status == st_list[0])
        elif st_list:
            conds.append(Finding.status.in_(st_list))
    if params.get("retest_status"):
        conds.append(Finding.retest_status == params.get("retest_status"))
    if params.get("vuln_type"):
        conds.append(Finding.vuln_type == params.get("vuln_type"))
    task_id = params.get("task_id")
    if task_id == "standalone":
        conds.append(Finding.engagement_id.is_(None))
    elif task_id:
        conds.append(Finding.engagement_id == task_id)
    if params.get("asset_id"):
        conds.append(
            Finding.id.in_(
                select(FindingAsset.finding_id).where(FindingAsset.asset_node_id == params.get("asset_id"))
            )
        )
    q = params.get("q")
    if q:
        like = f"%{_escape_like(str(q))}%"
        conds.append(or_(Finding.title.ilike(like, escape="\\"), Finding.description.ilike(like, escape="\\")))
    return conds


def _summary_row(f: Finding, asset_ids: list[str]) -> dict[str, Any]:
    return {
        "id": f.id,
        "title": f.title,
        "description": f.description,
        "severity": f.severity,
        "status": f.status,
        "engagement_id": f.engagement_id,
        "task_id": f.engagement_id,
        "vuln_type": f.vuln_type,
        "retest_status": f.retest_status,
        "verified_by": f.verified_by,
        "verified_at": _iso(f.verified_at),
        "retracted_at": _iso(f.retracted_at),
        "created_at": _iso(f.created_at),
        "updated_at": _iso(f.updated_at),
        "cvss_score": f.cvss_score,
        "asset_ids": list(asset_ids),
        "metadata": f.metadata_json,
    }


async def _asset_ids_for_findings(session: AsyncSession, finding_ids: list[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {fid: [] for fid in finding_ids}
    if not finding_ids:
        return out
    rows = (
        await session.execute(
            select(FindingAsset.finding_id, FindingAsset.asset_node_id).where(FindingAsset.finding_id.in_(finding_ids))
        )
    ).all()
    for fid, aid in rows:
        out.setdefault(fid, []).append(aid)
    return out


async def _finding_detail(session: AsyncSession, finding: Finding) -> dict[str, Any]:
    fid = finding.id
    asset_map = await _asset_ids_for_findings(session, [fid])
    data = _summary_row(finding, asset_map.get(fid, []))
    asset_ids = data["asset_ids"]
    assets = (
        list((await session.execute(select(AssetNode).where(AssetNode.id.in_(asset_ids)))).scalars().all())
        if asset_ids else []
    )
    vrecs = list(
        (
            await session.execute(
                select(VerificationRecord).where(VerificationRecord.finding_id == fid).order_by(VerificationRecord.created_at.desc())
            )
        ).scalars().all()
    )
    m2m_ids = list(
        (await session.execute(select(FindingEvidence.evidence_id).where(FindingEvidence.finding_id == fid))).scalars().all()
    )
    ev_conds = [Evidence.finding_id == fid]
    if m2m_ids:
        ev_conds[0] = or_(Evidence.finding_id == fid, Evidence.id.in_(m2m_ids))
    evs = list((await session.execute(select(Evidence).where(*ev_conds).order_by(Evidence.created_at.asc()))).scalars().all())
    traffic_ids = {e.traffic_interaction_id for e in evs if e.traffic_interaction_id is not None}
    traffic_rows = (
        list((await session.execute(select(TrafficInteraction).where(TrafficInteraction.id.in_(traffic_ids)))).scalars().all())
        if traffic_ids else []
    )
    retests = list(
        (
            await session.execute(
                select(FindingRetest).where(FindingRetest.finding_id == fid).order_by(FindingRetest.created_at.desc())
            )
        ).scalars().all()
    )
    audits = list(
        (
            await session.execute(
                select(AuditLog).where(AuditLog.target_id == fid).order_by(AuditLog.id.desc()).limit(50)
            )
        ).scalars().all()
    )
    data.update(
        {
            "reproduction_steps": finding.reproduction_steps,
            "remediation": finding.remediation,
            "standalone_note": finding.standalone_note,
            "node_id": finding.node_id,
            "intent_id": finding.intent_id,
            "retracted_by": finding.retracted_by,
            "retraction_reason": finding.retraction_reason,
            "supersedes_id": finding.supersedes_id,
            "verification_records": [
                {
                    "id": v.id, "reviewer": v.reviewer, "method": v.method,
                    "evidence_ids": v.evidence_ids, "claim_sha256": v.claim_sha256,
                    "created_at": _iso(v.created_at),
                }
                for v in vrecs
            ],
            "evidence": [
                {
                    "id": e.id, "tool_name": e.tool_name, "source": e.source,
                    "acquired_at": _iso(e.acquired_at), "sha256": e.sha256,
                    "artifact_id": e.artifact_id, "traffic_interaction_id": e.traffic_interaction_id,
                    "content_preview": e.content_preview, "contains_sensitive": bool(e.contains_sensitive),
                    "download_url": f"/api/evidence/{e.id}/raw", "created_at": _iso(e.created_at),
                    "engagement_id": e.engagement_id, "intent_id": e.intent_id,
                }
                for e in evs
            ],
            "traffic": [
                {
                    "id": t.id, "method": t.method, "scheme": t.scheme, "host": t.host,
                    "port": t.port, "path": t.path, "status_code": t.status_code,
                    "url": f"{t.scheme}://{t.host}:{t.port}{t.path}",
                    "created_at": _iso(t.created_at),
                }
                for t in traffic_rows
            ],
            "assets": [{"id": a.id, "node_type": a.node_type, "value": a.value, "in_scope": bool(a.in_scope)} for a in assets],
            "retests": [
                {
                    "id": r.id, "status": r.status, "conclusion": r.conclusion,
                    "context_note": r.context_note, "notes": r.notes,
                    "evidence_ids": r.evidence_ids, "created_at": _iso(r.created_at),
                    "finished_at": _iso(r.finished_at),
                }
                for r in retests
            ],
            "audit": [
                {
                    "id": a.id, "action": a.action, "actor": a.actor,
                    "diff": a.diff_json, "created_at": _iso(a.created_at),
                }
                for a in audits
            ],
        }
    )
    return data


async def _query_filtered_rows(session: AsyncSession, params: Any, *, limit: int | None = None, offset: int = 0) -> tuple[list[Finding], int]:
    conds = _finding_conditions(params)
    total = int((await session.execute(select(func.count()).select_from(Finding).where(*conds))).scalar_one())
    stmt = select(Finding).where(*conds).order_by(Finding.created_at.desc(), Finding.id.asc()).offset(max(0, offset))
    if limit is not None:
        stmt = stmt.limit(limit)
    rows = list((await session.execute(stmt)).scalars().all())
    return rows, total


async def _filtered_summary(session: AsyncSession, conds: list[Any], total: int) -> dict[str, Any]:
    by_status = {k: 0 for k in _STATUSES}
    by_sev = {k: 0 for k in _SEVERITIES}
    srows = (await session.execute(select(Finding.status, func.count()).where(*conds).group_by(Finding.status))).all()
    for st, cnt in srows:
        by_status[st] = int(cnt)
    vrows = (await session.execute(select(Finding.severity, func.count()).where(*conds).group_by(Finding.severity))).all()
    for sev, cnt in vrows:
        by_sev[sev] = int(cnt)
    return {"total": int(total), "by_status": by_status, "by_severity": by_sev}


@router.get("/api/findings/export.csv")
async def export_findings_csv(
    request: Request,
    redact_secrets: bool = True,
    session_factory=Depends(get_session_factory),
):
    fields = (
        "id", "title", "severity", "status", "engagement_id", "vuln_type",
        "retest_status", "description", "reproduction_steps", "remediation",
        "verified_by", "created_at",
    )

    async def _tx(session: AsyncSession):
        rows, _total = await _query_filtered_rows(session, request.query_params, limit=50000, offset=0)
        if not redact_secrets:
            await write_audit(
                session, action="finding.export_unredacted", target_type="finding",
                diff={"count": len(rows), "format": "csv"},
            )
        return rows

    rows = await run_write_tx(session_factory, _tx)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(fields), lineterminator="\n")
    writer.writeheader()
    for f in rows:
        rec = {k: getattr(f, k, None) for k in fields}
        rec["created_at"] = _iso(f.created_at)
        for k, v in list(rec.items()):
            if isinstance(v, str) and redact_secrets:
                rec[k] = redact_text(v)
        writer.writerow(rec)
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="findings.csv"'},
    )


@router.get("/api/findings/export.json")
async def export_findings_json(
    request: Request,
    redact_secrets: bool = True,
    session_factory=Depends(get_session_factory),
):
    async def _tx(session: AsyncSession):
        rows, _total = await _query_filtered_rows(session, request.query_params, limit=50000, offset=0)
        if not redact_secrets:
            await write_audit(
                session, action="finding.export_unredacted", target_type="finding",
                diff={"count": len(rows), "format": "json"},
            )
        out = []
        for f in rows:
            rec = _summary_row(f, [])
            rec.update({"reproduction_steps": f.reproduction_steps, "remediation": f.remediation})
            if redact_secrets:
                for k, v in list(rec.items()):
                    if isinstance(v, str):
                        rec[k] = redact_text(v)
            out.append(rec)
        return out

    items = await run_write_tx(session_factory, _tx)
    from fastapi.responses import JSONResponse

    return JSONResponse(content=items, headers={"Content-Disposition": 'attachment; filename="findings.json"'})


@router.get("/api/findings")
async def list_findings(
    request: Request,
    group_by: str = "none",
    page: tuple[int, int] = Depends(pagination_params),
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    limit, offset = page

    async def _q(session: AsyncSession):
        conds = _finding_conditions(request.query_params)
        rows, total = await _query_filtered_rows(session, request.query_params, limit=limit, offset=offset)
        asset_map = await _asset_ids_for_findings(session, [f.id for f in rows])
        items = [_summary_row(f, asset_map.get(f.id, [])) for f in rows]
        summary = await _filtered_summary(session, conds, total)
        response: dict[str, Any] = {**paginated_envelope(items, total, limit, offset), "summary": summary}
        if group_by in ("task", "asset"):
            all_rows, _ = await _query_filtered_rows(session, request.query_params, limit=10000, offset=0)
            all_map = await _asset_ids_for_findings(session, [f.id for f in all_rows])
            task_names: dict[str, str] = {}
            buckets: dict[str, dict[str, Any]] = {}
            if group_by == "task":
                eids = {f.engagement_id for f in all_rows if f.engagement_id}
                if eids:
                    erows = (await session.execute(select(Engagement.id, Engagement.name).where(Engagement.id.in_(eids)))).all()
                    task_names = {r[0]: r[1] for r in erows}
                for f in all_rows:
                    key = f.engagement_id or "standalone"
                    label = task_names.get(f.engagement_id, "Unassigned / standalone") if f.engagement_id else "Unassigned / standalone"
                    b = buckets.setdefault(key, {"key": key, "label": label, "count": 0, "items": []})
                    b["count"] += 1
                    if len(b["items"]) < 50:
                        b["items"].append(_summary_row(f, all_map.get(f.id, [])))
            else:
                fids = [f.id for f in all_rows]
                pair_rows = (
                    await session.execute(
                        select(FindingAsset.finding_id, AssetNode.id, AssetNode.value)
                        .join(AssetNode, AssetNode.id == FindingAsset.asset_node_id)
                        .where(FindingAsset.finding_id.in_(fids))
                    )
                ).all() if fids else []
                first_asset: dict[str, tuple[str, str]] = {}
                for fid, aid, val in pair_rows:
                    first_asset.setdefault(fid, (aid, val))
                for f in all_rows:
                    pair = first_asset.get(f.id)
                    key = pair[0] if pair else "unanchored"
                    label = pair[1] if pair else "unanchored"
                    b = buckets.setdefault(key, {"key": key, "label": label, "count": 0, "items": []})
                    b["count"] += 1
                    if len(b["items"]) < 50:
                        b["items"].append(_summary_row(f, all_map.get(f.id, [])))
            response["groups"] = sorted(buckets.values(), key=lambda g: (-g["count"], g["label"]))
        return response

    return await run_read_tx(session_factory, _q)


@router.post("/api/findings")
async def create_finding_route(body: dict, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    title = str(body.get("title") or "")
    severity = str(body.get("severity") or "info")

    async def _tx(session: AsyncSession):
        try:
            f = await propose_candidate_finding(
                session,
                engagement_id=body.get("engagement_id") or body.get("task_id"),
                title=title,
                severity=severity,
                description=body.get("description"),
                asset_ids=body.get("asset_ids"),
                evidence_ids=body.get("evidence_ids"),
                intent_id=body.get("intent_id"),
                reproduction_steps=body.get("reproduction_steps"),
                vuln_type=body.get("vuln_type"),
                remediation=body.get("remediation"),
                cvss_score=body.get("cvss_score"),
                standalone_note=body.get("standalone_note"),
                actor="admin",
            )
        except WrongEngagementError as exc:
            raise APIError(409, "wrong_engagement", str(exc)) from exc
        except EvidenceError as exc:
            raise APIError(400, "invalid_finding", str(exc)) from exc
        except ValueError as exc:
            raise APIError(400, "invalid_finding", str(exc)) from exc
        await write_audit(session, action="finding.created", target_type="finding", target_id=f.id, diff={"title": f.title, "status": f.status})
        return await _finding_detail(session, f)

    return await run_write_tx(session_factory, _tx)


@router.get("/api/findings/{finding_id}")
async def get_finding(finding_id: str, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    async def _q(session: AsyncSession):
        f = await session.get(Finding, finding_id)
        if f is None:
            raise APIError(404, "finding_not_found", "Finding not found")
        return await _finding_detail(session, f)

    return await run_read_tx(session_factory, _q)


@router.patch("/api/findings/{finding_id}")
async def patch_finding(finding_id: str, body: FindingPatch, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    raw = body.model_dump(exclude_unset=True)
    target_eng = raw.pop("engagement_id", "__unset__")
    confirm_scope = bool(raw.pop("confirm_scope", False))

    async def _tx(session: AsyncSession):
        f = await session.get(Finding, finding_id)
        if f is None:
            raise APIError(404, "finding_not_found", "Finding not found")
        old_eng = f.engagement_id
        moved = target_eng != "__unset__" and target_eng != old_eng
        if moved and target_eng is not None:
            target_task = await session.get(Engagement, target_eng)
            if target_task is None:
                raise APIError(404, "task_not_found", "Target task not found")
            if not confirm_scope:
                raise APIError(400, "scope_confirmation_required", "confirm_scope=true is required to assign to a task")
            sc_dict = dict(target_task.scope_json or {})
            if sc_dict:
                try:
                    sc = EngagementScope.from_dict(sc_dict)
                    asset_ids = (await session.execute(select(FindingAsset.asset_node_id).where(FindingAsset.finding_id == f.id))).scalars().all()
                    # Scope mismatch is permitted once operator explicitly confirms scope above.
                    _ = (sc, asset_ids)
                except ValueError as exc:
                    raise APIError(400, "invalid_scope", str(exc)) from exc
        try:
            updated = await update_finding(session, finding_id, raw, actor="admin")
        except ValueError as exc:
            raise APIError(400, "invalid_finding", str(exc)) from exc
        if moved:
            updated.engagement_id = target_eng
            if updated.status == "verified" and target_eng != old_eng:
                updated.status = "candidate"
                updated.verified_by = None
                updated.verified_at = None
                updated.verification_id = None
            await session.flush()
            await write_audit(
                session, action="finding.assigned", target_type="finding", target_id=finding_id,
                diff={"from_engagement_id": old_eng, "to_engagement_id": target_eng},
            )
        if raw:
            await write_audit(
                session, action="finding.updated", target_type="finding", target_id=finding_id,
                diff={"changed_fields": sorted(raw.keys()), "status": updated.status},
            )
        await session.flush()
        await record_event(
            session, "finding.updated", engagement_id=updated.engagement_id,
            payload={"finding_id": finding_id, "status": updated.status, "task_id": updated.engagement_id},
        )
        await session.refresh(updated)
        return await _finding_detail(session, updated)

    return await run_write_tx(session_factory, _tx)


@router.post("/api/findings/{finding_id}/retest-disposition")
async def set_finding_retest_disposition(
    finding_id: str,
    request: Request,
    body: FindingDispositionBody,
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    """Manual retest disposition override: sets retest_status only and audits reason."""
    reason = body.reason.strip()
    if not reason:
        raise APIError(400, "invalid_disposition", "reason is required for manual disposition override")

    async def _tx(session: AsyncSession):
        f = await session.get(Finding, finding_id)
        if f is None:
            raise APIError(404, "finding_not_found", "Finding not found")
        before = f.retest_status
        f.retest_status = body.retest_status
        user = getattr(request.state, "user", None) or {}
        actor = str(user.get("username") or "admin")[:128]
        await write_audit(
            session,
            action="finding.retest_disposition",
            actor=actor,
            target_type="finding",
            target_id=f.id,
            remote_ip=client_ip(request),
            diff={"before": before, "after": body.retest_status, "reason": reason, "manual": True},
        )
        await record_event(
            session,
            "finding.updated",
            engagement_id=f.engagement_id,
            payload={"finding_id": f.id, "retest_status": body.retest_status, "manual_disposition": True},
        )
        await session.flush()
        await session.refresh(f)
        return await _finding_detail(session, f)

    return await run_write_tx(session_factory, _tx)


@router.post("/api/findings/{finding_id}/verify")
async def verify_finding_route(finding_id: str, body: FindingVerifyBody, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    async def _tx(session: AsyncSession):
        f = await session.get(Finding, finding_id)
        if f is None:
            raise APIError(404, "finding_not_found", "Finding not found")
        reviewer = f"{body.method}:{(body.reviewer_note or 'admin')[:110]}"
        try:
            vrec = await verify_finding(
                session,
                finding_id=finding_id,
                reviewer=reviewer,
                method=body.method,
                evidence_ids=list(body.evidence_ids or []),
            )
            for eid in body.evidence_ids or []:
                await link_evidence_to_finding(session, finding_id, eid)
        except WrongEngagementError as exc:
            raise APIError(409, "wrong_engagement", str(exc)) from exc
        except (UnsupportedClaimError, ProvenanceError, EvidenceError) as exc:
            raise APIError(400, "unsupported_claim", str(exc)) from exc
        await record_event(
            session, "finding.verified", engagement_id=f.engagement_id,
            payload={"finding_id": finding_id, "verification_id": vrec.id, "method": body.method},
        )
        await write_audit(
            session, action="finding.verified", target_type="finding", target_id=finding_id,
            diff={"verification_id": vrec.id, "method": body.method, "evidence_count": len(body.evidence_ids or [])},
        )
        await session.refresh(f)
        detail = await _finding_detail(session, f)
        vdict = {
            "id": vrec.id, "reviewer": vrec.reviewer, "method": vrec.method,
            "evidence_ids": vrec.evidence_ids, "claim_sha256": vrec.claim_sha256,
            "created_at": _iso(vrec.created_at),
        }
        return {"finding": detail, "verification_record": vdict, "status": f.status}

    return await run_write_tx(session_factory, _tx)


@router.post("/api/findings/{finding_id}/retract")
async def retract_finding_route(finding_id: str, body: FindingRetractBody, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    reason = (body.reason or "").strip()
    if not reason:
        raise APIError(400, "reason_required", "Retraction reason is required")

    async def _tx(session: AsyncSession):
        f = await session.get(Finding, finding_id)
        if f is None:
            raise APIError(404, "finding_not_found", "Finding not found")
        try:
            updated = await retract_finding(session, finding_id=finding_id, author="admin", reason=reason)
        except WrongEngagementError as exc:
            raise APIError(409, "wrong_engagement", str(exc)) from exc
        except EvidenceError as exc:
            raise APIError(400, "retract_failed", str(exc)) from exc
        await record_event(
            session, "finding.retracted", engagement_id=updated.engagement_id,
            payload={"finding_id": finding_id, "reason": reason, "task_id": updated.engagement_id},
        )
        await write_audit(session, action="finding.retracted", target_type="finding", target_id=finding_id, diff={"reason": reason})
        await session.refresh(updated)
        return await _finding_detail(session, updated)

    return await run_write_tx(session_factory, _tx)


@router.post("/api/findings/{finding_id}/evidence-links")
async def add_evidence_link(finding_id: str, body: EvidenceLinkBody, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    if (body.evidence_id is None) == (body.traffic_id is None):
        raise APIError(400, "invalid_evidence_link", "Provide exactly one of evidence_id or traffic_id")

    async def _tx(session: AsyncSession):
        f = await session.get(Finding, finding_id)
        if f is None:
            raise APIError(404, "finding_not_found", "Finding not found")
        try:
            if body.evidence_id is not None:
                ev = await session.get(Evidence, body.evidence_id)
                if ev is None:
                    raise APIError(404, "evidence_not_found", "Evidence not found")
                await link_evidence_to_finding(session, finding_id, body.evidence_id)
                ev_id = ev.id
            else:
                traffic = await session.get(TrafficInteraction, body.traffic_id)
                if traffic is None:
                    raise APIError(404, "traffic_not_found", "Traffic interaction not found")
                eng_id = traffic.engagement_id or f.engagement_id
                if traffic.engagement_id and f.engagement_id and traffic.engagement_id != f.engagement_id:
                    raise APIError(409, "wrong_engagement", "Traffic belongs to another engagement")
                body_art_id = traffic.res_body_artifact_id or traffic.req_body_artifact_id
                sha256 = None
                art = await session.get(Artifact, body_art_id) if body_art_id else None
                if art is not None:
                    sha256 = art.sha256
                    body_art_id = art.id
                else:
                    body_art_id = None
                if sha256 is None:
                    url_text = f"{traffic.method} {traffic.scheme}://{traffic.host}:{traffic.port}{traffic.path} -> {traffic.status_code}"
                    art = await save_artifact(session, url_text, engagement_id=eng_id, kind="evidence", mime_type="text/plain")
                    body_art_id = art.id
                    sha256 = art.sha256
                ev = Evidence(
                    id=str(uuid.uuid4()),
                    finding_id=finding_id,
                    engagement_id=eng_id,
                    traffic_interaction_id=traffic.id,
                    artifact_id=body_art_id,
                    sha256=sha256,
                    source=f"traffic:{traffic.id}",
                    acquired_at=traffic.created_at or datetime.utcnow(),
                    tool_name="http_traffic",
                    content_preview=f"{traffic.method} {traffic.scheme}://{traffic.host}:{traffic.port}{traffic.path}",
                    retention="standard",
                    metadata_json={},
                )
                session.add(ev)
                await session.flush()
                await link_evidence_to_finding(session, finding_id, ev.id)
                ev_id = ev.id
        except WrongEngagementError as exc:
            raise APIError(409, "wrong_engagement", str(exc)) from exc
        await record_event(
            session, "finding.evidence_linked", engagement_id=f.engagement_id,
            payload={"finding_id": finding_id, "evidence_id": ev_id},
        )
        await write_audit(session, action="finding.evidence_linked", target_type="finding", target_id=finding_id, diff={"evidence_id": ev_id})
        return {"linked": True, "evidence_id": ev_id}

    return await run_write_tx(session_factory, _tx)


@router.delete("/api/findings/{finding_id}/evidence-links/{evidence_id}")
async def remove_evidence_link(finding_id: str, evidence_id: str, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    async def _tx(session: AsyncSession):
        ok = await unlink_evidence_from_finding(session, finding_id, evidence_id)
        if not ok:
            raise APIError(404, "link_not_found", "Evidence link not found")
        await write_audit(session, action="finding.evidence_unlinked", target_type="finding", target_id=finding_id, diff={"evidence_id": evidence_id})
        return {"unlinked": True}

    return await run_write_tx(session_factory, _tx)


@router.get("/api/evidence/{evidence_id}")
async def get_evidence_metadata(evidence_id: str, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    async def _q(session: AsyncSession):
        ev = await session.get(Evidence, evidence_id)
        if ev is None:
            raise APIError(404, "evidence_not_found", "Evidence not found")
        art = await session.get(Artifact, ev.artifact_id) if ev.artifact_id else None
        return {
            "id": ev.id, "finding_id": ev.finding_id, "intent_id": ev.intent_id,
            "engagement_id": ev.engagement_id, "tool_name": ev.tool_name, "source": ev.source,
            "acquired_at": _iso(ev.acquired_at), "sha256": ev.sha256, "retention": ev.retention,
            "artifact_id": ev.artifact_id, "traffic_interaction_id": ev.traffic_interaction_id,
            "content_preview": ev.content_preview, "contains_sensitive": bool(ev.contains_sensitive),
            "created_at": _iso(ev.created_at), "download_url": f"/api/evidence/{ev.id}/raw",
            "artifact": (
                {"id": art.id, "filename": art.filename, "mime_type": art.mime_type, "size_bytes": art.size_bytes, "sha256": art.sha256}
                if art else None
            ),
        }

    return await run_read_tx(session_factory, _q)


@router.get("/api/evidence/{evidence_id}/raw")
async def get_evidence_raw(
    evidence_id: str,
    request: Request,
    preview: int = 0,
    session_factory=Depends(get_session_factory),
):
    async def _q(session: AsyncSession) -> tuple[bytes, str]:
        ev = await session.get(Evidence, evidence_id)
        if ev is None:
            raise APIError(404, "evidence_not_found", "Evidence not found")
        if ev.artifact_id:
            try:
                raw = await read_artifact_bytes(session, ev.artifact_id)
            except KeyError as exc:
                raise APIError(404, "artifact_not_found", "Evidence artifact not found") from exc
        else:
            raw = (ev.content_preview or "").encode("utf-8")
        safe_id = re.sub(r"[^A-Za-z0-9._-]", "_", ev.id)[:64] or "item"
        return raw, safe_id

    raw, safe_id = await run_read_tx(session_factory, _q)
    total = len(raw)
    headers = {
        "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff",
    }
    range_header = request.headers.get("range")
    start = 0
    end = total - 1
    status_code = 200
    if range_header:
        m = _RANGE_RE.match(range_header.strip())
        invalid = False
        if m is None or (m.group(1) == "" and m.group(2) == "") or total == 0:
            invalid = True
        else:
            if m.group(1) == "":
                suffix = int(m.group(2))
                if suffix <= 0:
                    invalid = True
                else:
                    start = max(0, total - suffix)
                    end = total - 1
            else:
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else total - 1
                if start >= total or start > end or end < 0:
                    invalid = True
                end = min(end, total - 1)
        if invalid:
            return Response(
                status_code=416,
                content=b"",
                headers={"Content-Range": f"bytes */{total}", "Accept-Ranges": "bytes", "X-Content-Type-Options": "nosniff"},
            )
        headers["Content-Range"] = f"bytes {start}-{end}/{total}"
        headers["Content-Length"] = str(end - start + 1)
        status_code = 206

    chunk = raw[start : end + 1] if total else b""
    if preview:
        headers["Content-Disposition"] = 'inline; filename="preview.txt"'
        return PlainTextResponse(
            content=chunk.decode("utf-8", errors="replace"),
            status_code=status_code,
            media_type="text/plain",
            headers=headers,
        )
    headers["Content-Disposition"] = f'attachment; filename="evidence-{safe_id}.bin"'
    headers["Content-Type"] = "application/octet-stream"
    return Response(content=chunk, status_code=status_code, media_type="application/octet-stream", headers=headers)
