"""Atomic SQLite intent claiming, completion/failure CAS, and runtime leases."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.db.models import Intent, IntentAsset, RuntimeLease
from mendicant.db.recovery import RECOVERY_NOTE
from mendicant.db.tx import run_write_tx
from mendicant.events.outbox import record_event

CLAIM_LEASE_SECONDS = 120.0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _category_overlap(categories: list[str] | None):
    if not categories:
        return None
    placeholders = ", ".join(f":cat_{i}" for i in range(len(categories)))
    params = {f"cat_{i}": str(c) for i, c in enumerate(categories)}
    return text(
        f"(COALESCE(json_array_length(intents.allowed_mcp_categories), 0) = 0 "
        f"OR EXISTS (SELECT 1 FROM json_each(COALESCE(intents.allowed_mcp_categories, '[]')) "
        f"WHERE value IN ({placeholders})))"
    ).bindparams(**params)


async def claim_next_intent(
    session_factory,
    engagement_id: str,
    worker_id: str,
    categories: list[str] | None = None,
) -> Intent | None:
    now = _utcnow()
    lease_until = now + timedelta(seconds=CLAIM_LEASE_SECONDS)

    async def _tx(session: AsyncSession) -> Intent | None:
        conditions = [
            Intent.engagement_id == engagement_id,
            Intent.status == "queued",
        ]
        overlap = _category_overlap(categories)
        if overlap is not None:
            conditions.append(overlap)
        subq = (
            select(Intent.id)
            .where(*conditions)
            .order_by(Intent.priority.desc(), Intent.created_at.asc(), Intent.id.asc())
            .limit(1)
            .scalar_subquery()
        )
        stmt = (
            update(Intent)
            .where(Intent.id == subq, Intent.status == "queued")
            .values(
                status="running",
                worker_id=worker_id,
                attempts=Intent.attempts + 1,
                state_version=Intent.state_version + 1,
                started_at=func.coalesce(Intent.started_at, now),
                heartbeat_at=now,
                lease_expires_at=lease_until,
                finished_at=None,
                error=None,
            )
            .returning(Intent.id)
        )
        claimed_id = (await session.execute(stmt)).scalar_one_or_none()
        if claimed_id is None:
            return None
        row = (
            await session.execute(
                select(Intent).where(Intent.id == claimed_id).execution_options(populate_existing=True)
            )
        ).scalar_one()
        await record_event(
            session,
            "intent.claimed",
            engagement_id=engagement_id,
            actor=worker_id,
            payload={"intent_id": claimed_id, "worker_id": worker_id, "priority": row.priority},
        )
        _ = (row.id, row.status, row.worker_id, row.attempts, row.state_version, row.lease_expires_at)
        return row

    return await run_write_tx(session_factory, _tx)


async def complete_intent(session: AsyncSession, intent_id: str, summary: str | None = None) -> bool:
    now = _utcnow()
    result = await session.execute(
        update(Intent)
        .where(Intent.id == intent_id, Intent.status == "running")
        .values(
            status="completed",
            finished_at=now,
            completed_summary=summary,
            error=None,
            state_version=Intent.state_version + 1,
            lease_expires_at=None,
            heartbeat_at=now,
        )
        .returning(Intent.engagement_id)
    )
    updated_row = result.first()
    if updated_row is None:
        return False
    eid = updated_row[0]
    await record_event(
        session,
        "intent.completed",
        engagement_id=eid,
        payload={"intent_id": intent_id, "summary": (summary or "")[:500]},
    )
    return True


async def fail_intent(
    session: AsyncSession,
    intent_id: str,
    error: str,
    *,
    retryable: bool | None = None,
) -> str:
    row = await session.get(Intent, intent_id)
    if row is None:
        return "missing"
    if row.status != "running":
        return str(row.status)
    can_retry = (retryable is not False) and (row.attempts or 0) < (row.max_attempts or 1)
    new_status = "queued" if can_retry else "failed"
    now = _utcnow()
    values: dict[str, Any] = {
        "status": new_status,
        "error": error,
        "state_version": Intent.state_version + 1,
        "lease_expires_at": None,
        "heartbeat_at": now,
    }
    if can_retry:
        values.update({"worker_id": None, "finished_at": None})
    else:
        values.update({"finished_at": now})
    res = await session.execute(
        update(Intent)
        .where(Intent.id == intent_id, Intent.status == "running")
        .values(**values)
        .returning(Intent.engagement_id)
    )
    failed_row = res.first()
    if failed_row is None:
        current = (await session.execute(select(Intent.status).where(Intent.id == intent_id))).scalar_one_or_none()
        return str(current or new_status)
    eid = failed_row[0]
    await record_event(
        session,
        "intent.enqueued" if can_retry else "intent.failed",
        engagement_id=eid,
        payload={
            "intent_id": intent_id,
            "status": new_status,
            "retryable": can_retry,
            "error": (error or "")[:500],
        },
    )
    return new_status


async def recover_running_intents(session_factory, *, engagement_id: str | None = None) -> int:
    now = _utcnow()

    async def _tx(session: AsyncSession) -> int:
        conds = [Intent.status == "running"]
        if engagement_id is not None:
            conds.append(Intent.engagement_id == engagement_id)
        rows = list(
            (
                await session.execute(
                    update(Intent)
                    .where(*conds)
                    .values(
                        status="interrupted",
                        error=RECOVERY_NOTE,
                        finished_at=now,
                        state_version=Intent.state_version + 1,
                        lease_expires_at=None,
                    )
                    .returning(Intent.id, Intent.engagement_id)
                )
            ).all()
        )
        for intent_id, eid in rows:
            await record_event(
                session,
                "intent.interrupted",
                engagement_id=eid,
                payload={"intent_id": intent_id, "error": RECOVERY_NOTE, "reason": "process_restarted"},
            )
        return len(rows)

    return await run_write_tx(session_factory, _tx)


async def acquire_runtime_lease(
    session_factory,
    lease_kind: str,
    holder_id: str,
    limit: int,
    ttl_s: float = 120.0,
    engagement_id: str | None = None,
) -> RuntimeLease | None:
    if limit < 1:
        return None
    now = _utcnow()
    expires_at = now + timedelta(seconds=ttl_s)

    async def _tx(session: AsyncSession) -> RuntimeLease | None:
        # First statement is a write, acquiring SQLite's writer lock before COUNT.
        await session.execute(
            delete(RuntimeLease).where(
                RuntimeLease.lease_kind == lease_kind,
                RuntimeLease.expires_at < now,
            )
        )
        count_conds = [RuntimeLease.lease_kind == lease_kind]
        if engagement_id is not None:
            count_conds.append(RuntimeLease.engagement_id == engagement_id)
        active = (
            await session.execute(select(func.count()).select_from(RuntimeLease).where(*count_conds))
        ).scalar_one()
        if active >= limit:
            return None
        row = RuntimeLease(
            id=str(uuid.uuid4()),
            lease_kind=lease_kind,
            holder_id=holder_id,
            engagement_id=engagement_id,
            expires_at=expires_at,
            created_at=now,
        )
        session.add(row)
        await session.flush()
        _ = (row.id, row.lease_kind, row.holder_id, row.expires_at)
        return row

    return await run_write_tx(session_factory, _tx)


async def release_runtime_lease(session_factory, lease_id: str) -> bool:
    async def _tx(session: AsyncSession) -> bool:
        res = await session.execute(delete(RuntimeLease).where(RuntimeLease.id == lease_id))
        return bool(res.rowcount)

    return await run_write_tx(session_factory, _tx)


async def heartbeat_runtime_lease(
    session_factory, lease_id: str, ttl_s: float = 120.0
) -> None:
    expires_at = _utcnow() + timedelta(seconds=ttl_s)

    async def _tx(session: AsyncSession) -> None:
        await session.execute(
            update(RuntimeLease).where(RuntimeLease.id == lease_id).values(expires_at=expires_at)
        )

    await run_write_tx(session_factory, _tx)


async def requeue_intent_as_new(session: AsyncSession, intent_id: str) -> Intent:
    """Create a brand-new queued copy of an intent without mutating the original."""
    from mendicant.graphs.exploration import link_lineage

    old = await session.get(Intent, intent_id)
    if old is None:
        raise LookupError(f"intent {intent_id} not found")
    meta = dict(old.metadata_json or {})
    meta["manual_retry_of"] = old.id
    new = Intent(
        goal_id=old.goal_id,
        engagement_id=old.engagement_id,
        instruction=old.instruction,
        status="queued",
        priority=old.priority,
        attempts=0,
        max_attempts=old.max_attempts,
        skill_tags=list(old.skill_tags or []),
        allowed_mcp_categories=list(old.allowed_mcp_categories or []),
        metadata_json=meta,
        correlation_id=str(uuid.uuid4()),
        state_version=0,
    )
    session.add(new)
    await session.flush()
    links = (
        await session.execute(select(IntentAsset).where(IntentAsset.intent_id == old.id))
    ).scalars().all()
    for link in links:
        session.add(IntentAsset(intent_id=new.id, asset_node_id=link.asset_node_id))
    if old.engagement_id is not None:
        await link_lineage(
            session, old.engagement_id, "intent", old.id, "intent", new.id, "spawns"
        )
    await record_event(
        session,
        "intent.enqueued",
        engagement_id=old.engagement_id,
        payload={"intent_id": new.id, "manual_retry_of": old.id, "status": "queued"},
    )
    _ = (new.id, new.status, new.metadata_json)
    return new


