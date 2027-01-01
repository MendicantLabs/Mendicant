"""M1 evidence and finding domain service (flushes only; caller commits)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.agents.evidence import (
    EvidenceError,
    ProvenanceError,
    UnsupportedClaimError,
    WrongEngagementError,
    retract_finding,
    verify_finding,
)
from mendicant.db.models import (
    FINDING_SEVERITIES,
    AssetNode,
    Engagement,
    Evidence,
    Finding,
    FindingAsset,
    FindingEvidence,
    Intent,
)
from mendicant.events.outbox import record_event
from mendicant.evidence.artifacts import save_artifact
from mendicant.graphs.exploration import anchor_exploration, link_lineage

__all__ = [
    "EvidenceError",
    "ProvenanceError",
    "UnsupportedClaimError",
    "WrongEngagementError",
    "verify_finding",
    "retract_finding",
    "link_evidence_to_finding",
    "unlink_evidence_from_finding",
    "create_evidence_record",
    "propose_candidate_finding",
    "update_finding",
]


async def link_evidence_to_finding(session: AsyncSession, finding_id: str, evidence_id: str) -> None:
    finding = await session.get(Finding, finding_id)
    if finding is None:
        raise EvidenceError(f"finding {finding_id!r} not found")
    ev = await session.get(Evidence, evidence_id)
    if ev is None:
        raise EvidenceError(f"evidence {evidence_id!r} not found")
    if finding.engagement_id is not None and ev.engagement_id is not None and finding.engagement_id != ev.engagement_id:
        raise WrongEngagementError("evidence and finding belong to different engagements")
    await session.execute(
        sqlite_insert(FindingEvidence)
        .values(finding_id=finding_id, evidence_id=evidence_id)
        .on_conflict_do_nothing()
    )
    if ev.finding_id is None:
        ev.finding_id = finding_id
    await session.flush()


async def unlink_evidence_from_finding(session: AsyncSession, finding_id: str, evidence_id: str) -> bool:
    res = await session.execute(
        delete(FindingEvidence).where(
            FindingEvidence.finding_id == finding_id,
            FindingEvidence.evidence_id == evidence_id,
        )
    )
    await session.flush()
    return bool(res.rowcount)


async def create_evidence_record(
    session: AsyncSession,
    *,
    tool_name: str,
    content: bytes | str,
    engagement_id: str | None = None,
    finding_id: str | None = None,
    intent_id: str | None = None,
    source: str = "tool",
    acquired_at: datetime | None = None,
    contains_sensitive: bool = False,
    artifact_root=None,
) -> Evidence:
    if finding_id is not None:
        finding = await session.get(Finding, finding_id)
        if finding is None:
            raise EvidenceError(f"finding {finding_id!r} not found")
        if finding.engagement_id is not None and engagement_id is not None and finding.engagement_id != engagement_id:
            raise WrongEngagementError("evidence and finding belong to different engagements")
    if intent_id is not None:
        intent = await session.get(Intent, intent_id)
        if intent is None:
            raise EvidenceError(f"intent {intent_id!r} not found")
        if intent.engagement_id is not None and engagement_id is not None and intent.engagement_id != engagement_id:
            raise WrongEngagementError("evidence and intent belong to different engagements")

    artifact = await save_artifact(
        session,
        content,
        engagement_id=engagement_id,
        kind="evidence",
        mime_type="text/plain",
        contains_sensitive=contains_sensitive,
        artifact_root=artifact_root,
    )
    raw_bytes = content.encode("utf-8") if isinstance(content, str) else bytes(content)
    preview = raw_bytes.decode("utf-8", errors="replace")[:2000]
    ev = Evidence(
        engagement_id=engagement_id,
        finding_id=finding_id,
        intent_id=intent_id,
        tool_name=(tool_name or "tool")[:128],
        source=(source or tool_name or "tool")[:256],
        acquired_at=acquired_at or datetime.now(timezone.utc),
        sha256=artifact.sha256,
        retention="standard",
        content_preview=preview,
        metadata_json={},
        artifact_id=artifact.id,
        contains_sensitive=bool(contains_sensitive),
    )
    session.add(ev)
    await session.flush()
    if finding_id is not None:
        await session.execute(
            sqlite_insert(FindingEvidence)
            .values(finding_id=finding_id, evidence_id=ev.id)
            .on_conflict_do_nothing()
        )
    _ = (ev.id, ev.sha256, ev.artifact_id, ev.acquired_at)
    return ev


async def propose_candidate_finding(
    session: AsyncSession,
    *,
    engagement_id: str | None,
    title: str,
    severity: str,
    description: str | None = None,
    asset_ids: list[str] | None = None,
    evidence_ids: list[str] | None = None,
    intent_id: str | None = None,
    reproduction_steps: str | None = None,
    vuln_type: str | None = None,
    remediation: str | None = None,
    cvss_score: float | None = None,
    standalone_note: str | None = None,
    actor: str = "agent",
) -> Finding:
    clean_title = (title or "").strip()
    if not clean_title or len(clean_title) > 512:
        raise ValueError("finding title must be 1..512 characters")
    if severity not in FINDING_SEVERITIES:
        raise ValueError(f"invalid severity: {severity!r}")
    if cvss_score is not None and not (0.0 <= float(cvss_score) <= 10.0):
        raise ValueError("cvss_score must be between 0 and 10")
    if engagement_id is not None and await session.get(Engagement, engagement_id) is None:
        raise EvidenceError(f"engagement {engagement_id!r} not found")
    if intent_id is not None:
        intent = await session.get(Intent, intent_id)
        if intent is None:
            raise EvidenceError(f"intent {intent_id!r} not found")
        if intent.engagement_id != engagement_id:
            raise WrongEngagementError("finding intent belongs to another engagement")

    finding = Finding(
        engagement_id=engagement_id,
        intent_id=intent_id,
        title=clean_title,
        description=description,
        severity=severity,
        status="candidate",
        reproduction_steps=reproduction_steps,
        remediation=remediation,
        vuln_type=vuln_type,
        cvss_score=float(cvss_score) if cvss_score is not None else None,
        standalone_note=standalone_note,
        metadata_json={},
    )
    session.add(finding)
    await session.flush()

    unique_assets = list(dict.fromkeys(asset_ids or []))
    if unique_assets:
        found = set(
            (await session.execute(select(AssetNode.id).where(AssetNode.id.in_(unique_assets)))).scalars().all()
        )
        if set(unique_assets) - found:
            raise EvidenceError("one or more anchored assets do not exist")
        if engagement_id is not None:
            await anchor_exploration(session, "finding", finding.id, unique_assets, engagement_id)
        else:
            for aid in unique_assets:
                await session.execute(
                    sqlite_insert(FindingAsset)
                    .values(finding_id=finding.id, asset_node_id=aid)
                    .on_conflict_do_nothing()
                )
        finding.node_id = unique_assets[0]

    for eid in dict.fromkeys(evidence_ids or []):
        await link_evidence_to_finding(session, finding.id, eid)

    if intent_id is not None and engagement_id is not None:
        await link_lineage(session, engagement_id, "intent", intent_id, "finding", finding.id, "yields")

    await record_event(
        session,
        "finding.proposed",
        engagement_id=engagement_id,
        actor=actor,
        payload={
            "finding_id": finding.id,
            "title": finding.title,
            "severity": finding.severity,
            "intent_id": intent_id,
            "task_id": engagement_id,
        },
    )
    _ = (finding.id, finding.status, finding.title)
    return finding


async def update_finding(
    session: AsyncSession,
    finding_id: str,
    changes: dict[str, Any],
    *,
    actor: str = "admin",
) -> Finding:
    finding = await session.get(Finding, finding_id)
    if finding is None:
        raise EvidenceError(f"finding {finding_id!r} not found")

    allowed = (
        "title",
        "description",
        "reproduction_steps",
        "remediation",
        "severity",
        "vuln_type",
        "cvss_score",
    )
    claim_changed = False
    for key in allowed:
        if key not in changes:
            continue
        value = changes[key]
        if key == "title":
            value = (value or "").strip()
            if not value or len(value) > 512:
                raise ValueError("title must be 1..512 characters")
        if key == "severity" and value not in FINDING_SEVERITIES:
            raise ValueError(f"invalid severity {value!r}")
        if key == "cvss_score" and value is not None and not (0.0 <= float(value) <= 10.0):
            raise ValueError("cvss_score must be between 0 and 10")
        if key in ("title", "description", "severity") and value != getattr(finding, key):
            claim_changed = True
        setattr(finding, key, float(value) if key == "cvss_score" and value is not None else value)

    meta_changes = changes.get("metadata_json", changes.get("metadata"))
    meta = dict(finding.metadata_json or {})
    if isinstance(meta_changes, dict):
        meta.update(meta_changes)

    if finding.status == "verified" and claim_changed:
        finding.status = "candidate"
        finding.verified_by = None
        finding.verified_at = None
        finding.verification_id = None
        meta["verification_reset_reason"] = "claim_edited_after_verification"

    if meta != (finding.metadata_json or {}):
        finding.metadata_json = meta
    await session.flush()
    await session.refresh(finding)
    _ = (finding.status, finding.title, finding.verified_at)
    return finding
