"""Atomic intent queue for the Mendicant Exploration Graph.

PRD 4.1 / 1.5:
- The Planner is the sole intent generator and enqueues prioritized work items.
- N concurrent workers claim work with a single atomic UPDATE ...
  WHERE id = (subquery) RETURNING statement, guaranteeing zero duplicate
  execution on SQLite without row-level lock syntax.
- FR-4.6: retraction marks the intent and its derived findings as retracted.
  Retracted rows remain in the audit trail but are filtered out of Planner
  and Report Writer queries through indexed predicates.

NFR (5.3): transactions stay short; never hold a connection across LLM or
MCP network calls. Claim -> execute -> complete/fail are separate transactions.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

import asyncio

from sqlalchemy import Select, func, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Evidence, Finding, Intent


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def pending_intents() -> Select[tuple[Intent]]:
    """Planner view: everything not retracted, newest first."""
    return select(Intent).where(Intent.status != "retracted").order_by(Intent.created_at.desc())


def active_findings() -> Select[tuple[Finding]]:
    """Planner/Report Writer view: findings excluding retracted rows (FR-4.6)."""
    return select(Finding).where(Finding.status != "retracted").order_by(Finding.created_at.desc())


def verified_findings() -> Select[tuple[Finding]]:
    """Report Writer view: verified findings only."""
    return select(Finding).where(Finding.status == "verified").order_by(Finding.created_at.desc())


async def enqueue_intent(
    session: AsyncSession,
    instruction: str,
    *,
    goal_id: Optional[str] = None,
    priority: int = 0,
    max_attempts: int = 1,
    skill_tags: Optional[list[str]] = None,
    allowed_mcp_categories: Optional[list[str]] = None,
) -> Intent:
    intent = Intent(
        goal_id=goal_id,
        instruction=instruction,
        priority=priority,
        max_attempts=max_attempts,
        skill_tags=skill_tags or [],
        allowed_mcp_categories=allowed_mcp_categories or [],
    )
    session.add(intent)
    # No refresh(): it would autobegin a transaction after the commit and
    # collide with session.begin() in claim/fail/retract. Server defaults
    # (created_at, id) come back via RETURNING at flush time.
    await session.commit()
    return intent


async def claim_intent(
    session: AsyncSession,
    worker_id: str,
    categories: Optional[list[str]] = None,
) -> Optional[Intent]:
    """Atomically claim the highest-priority queued intent, or return None.

    Uses one atomic UPDATE ... WHERE id = (SELECT ... LIMIT 1) AND status =
    'queued' RETURNING statement. SQLite's writer lock serializes the
    statement, so two concurrent workers can never claim the same intent
    without needing row-level lock clauses. Transient SQLITE_BUSY errors
    are retried after rolling back the failed transaction.

    categories (FR-2.4): when given, only intents whose allowed_mcp_categories
    overlap the worker's categories (via SQLite json_each), or which carry
    an empty category array, are claimable.
    """
    conditions = [Intent.status == "queued"]
    if categories:
        placeholders = ", ".join(f":cat_{i}" for i in range(len(categories)))
        params = {f"cat_{i}": c for i, c in enumerate(categories)}
        overlap_sql = text(
            f"(json_array_length(intents.allowed_mcp_categories) = 0 "
            f"OR EXISTS (SELECT 1 FROM json_each(intents.allowed_mcp_categories) "
            f"WHERE value IN ({placeholders})))"
        ).bindparams(**params)
        conditions.append(overlap_sql)

    subquery = (
        select(Intent.id)
        .where(*conditions)
        .order_by(Intent.priority.desc(), Intent.created_at.asc(), Intent.id.asc())
        .limit(1)
        .scalar_subquery()
    )
    stmt = (
        update(Intent)
        .where(Intent.id == subquery, Intent.status == "queued")
        .values(
            status="running",
            worker_id=worker_id,
            attempts=Intent.attempts + 1,
            started_at=_utcnow(),
        )
        .returning(Intent)
    )

    for attempt in range(5):
        try:
            if session.in_transaction():
                intent = (await session.execute(stmt)).scalar_one_or_none()
            else:
                async with session.begin():
                    intent = (await session.execute(stmt)).scalar_one_or_none()
            return intent
        except OperationalError as exc:
            await session.rollback()
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            if attempt == 4:
                raise
            await asyncio.sleep(0.05 * (2 ** attempt))
    return None


async def complete_intent(session: AsyncSession, intent_id: str) -> bool:
    result = await session.execute(
        update(Intent)
        .where(Intent.id == intent_id, Intent.status == "running")
        .values(status="completed", finished_at=_utcnow(), error=None)
    )
    await session.commit()
    return result.rowcount > 0


async def fail_intent(session: AsyncSession, intent_id: str, error: str) -> str:
    """Fail an intent. Requeues while attempts remain, else marks failed.

    Returns the resulting status ("queued" or "failed").
    """
    async with session.begin():
        intent = (await session.get(Intent, intent_id))
        if intent is None or intent.status != "running":
            return intent.status
        if intent.attempts < intent.max_attempts:
            intent.status = "queued"
            intent.worker_id = None
            intent.error = error
            return "queued"
        intent.status = "failed"
        intent.error = error
        intent.finished_at = _utcnow()
        return "failed"


async def retract_intent(session: AsyncSession, intent_id: str, reason: str) -> int:
    """FR-4.6: mark the intent and all derived findings as retracted.

    Retracted rows are kept for the audit trail. Returns the number of
    findings retracted. Planner/Report Writer queries must use
    active_findings()/verified_findings() so retracted rows stay excluded.
    """
    async with session.begin():
        intent = (await session.get(Intent, intent_id))
        intent.status = "retracted"
        intent.error = reason
        intent.finished_at = _utcnow()
        result = await session.execute(
            update(Finding)
            .where(Finding.intent_id == intent_id, Finding.status != "retracted")
            .values(status="retracted")
        )
    return result.rowcount


async def queue_counts(session: AsyncSession) -> dict[str, int]:
    """Live queue snapshot for the TUI metrics panel."""
    rows = (
        await session.execute(select(Intent.status, func.count()).group_by(Intent.status))
    ).all()
    return {status: count for status, count in rows}


async def record_finding(
    session: AsyncSession,
    *,
    intent_id: Optional[str],
    title: str,
    description: Optional[str] = None,
    severity: str = "info",
    node_id: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
    verified: bool = False,
    candidate: bool = False,
    engagement_id: Optional[str] = None,
) -> Finding:
    """Insert a finding row.

    FR-7.08/7.09: this repository primitive can never mark a finding
    verified. A model or tool assertion (verified=True) is refused; the
    only path to "verified" is agents.evidence.verify_finding with an
    explicit reviewer and supporting evidence. Worker-proposed findings
    land as "candidate" (candidate=True); direct observations land
    "pending".
    """
    if verified:
        raise ValueError(
            "record_finding cannot establish verified status (FR-7.08); "
            "use agents.evidence.verify_finding with reviewer + evidence references"
        )
    finding = Finding(
        intent_id=intent_id,
        node_id=node_id,
        title=title,
        description=description,
        severity=severity,
        status="candidate" if candidate else "pending",
        engagement_id=engagement_id,
        metadata_json=metadata or {},
    )
    session.add(finding)
    await session.commit()
    return finding


async def add_evidence(
    session: AsyncSession,
    *,
    tool_name: str,
    finding_id: Optional[str] = None,
    intent_id: Optional[str] = None,
    ref: Optional[str] = None,
    content_preview: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
) -> Evidence:
    evidence = Evidence(
        finding_id=finding_id,
        intent_id=intent_id,
        tool_name=tool_name,
        ref=ref,
        content_preview=content_preview,
        metadata_json=metadata or {},
    )
    session.add(evidence)
    await session.commit()
    return evidence
