"""Incarnation-bound worker directive delivery at safe execution checkpoints."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, func, or_, select, update

from mendicant.db.models import (
    Engagement,
    OversightConversation,
    OversightMessage,
    WorkerDirective,
    WorkerRuntime,
)
from mendicant.db.tx import run_write_tx
from mendicant.events.outbox import record_event
from mendicant.security.redaction import redact_text

DIRECTIVE_QUEUE_LIMIT = 20
_OFFLINE_RUNTIME_STATES = {"stopped", "disconnected", "failed", "error"}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def worker_delivery(
    task: Engagement, runtime: WorkerRuntime | None
) -> tuple[str, str | None, str | None]:
    """Return conversation mode, initial directive state, and target incarnation."""
    if task.status in {"draft", "starting"}:
        return "directive", "recorded", None
    if task.status in {"running", "paused"}:
        if runtime is None:
            return "directive", "recorded", None
        if runtime.status not in _OFFLINE_RUNTIME_STATES:
            return "directive", "queued", runtime.incarnation_id
    return "read_only", None, None


async def validate_worker_directive_write_tx(
    session: Any, directive: WorkerDirective
) -> str:
    """Recheck routing and the queue bound after the first database write.

    SQLite may allow another writer to commit between this transaction's initial
    reads and its first insert. This conditional write runs on the latest committed
    state while the write lock is held, preventing stale targets and excess rows.
    """
    unfinished = select(func.count()).select_from(WorkerDirective).where(
        WorkerDirective.engagement_id == directive.engagement_id,
        WorkerDirective.worker_id == directive.worker_id,
        WorkerDirective.state.in_(["recorded", "queued", "consumed"]),
    )
    allowed_task_states = (
        {"running", "paused"}
        if directive.state == "queued"
        else {"draft", "starting", "running", "paused"}
    )
    conditions = [
        WorkerDirective.id == directive.id,
        WorkerDirective.state == directive.state,
        unfinished.scalar_subquery() <= DIRECTIVE_QUEUE_LIMIT,
        select(Engagement.id)
        .where(Engagement.id == directive.engagement_id, Engagement.status.in_(allowed_task_states))
        .exists(),
    ]
    if directive.state == "queued":
        conditions.append(
            select(WorkerRuntime.engagement_id)
            .where(
                WorkerRuntime.engagement_id == directive.engagement_id,
                WorkerRuntime.worker_id == directive.worker_id,
                WorkerRuntime.incarnation_id == directive.target_incarnation_id,
                WorkerRuntime.status.not_in(_OFFLINE_RUNTIME_STATES),
            )
            .exists()
        )
    result = await session.execute(
        update(WorkerDirective)
        .where(*conditions)
        .values(updated_at=_utcnow())
        .returning(WorkerDirective.id)
    )
    if result.first() is not None:
        return "ok"
    if int(await session.scalar(unfinished) or 0) > DIRECTIVE_QUEUE_LIMIT:
        return "queue_full"
    return "routing_changed"


async def claim_worker_directive(
    session_factory: Any, engagement_id: str, worker_id: str, incarnation_id: str
) -> dict[str, Any] | None:
    """Atomically dequeue the oldest eligible directive for this exact incarnation."""

    async def _tx(session) -> dict[str, Any] | None:
        task = await session.get(Engagement, engagement_id)
        if task is None or task.status != "running" or task.policy_stopped:
            return None
        runtime = await session.get(WorkerRuntime, (engagement_id, worker_id))
        if runtime is None or runtime.incarnation_id != incarnation_id:
            return None
        eligibility = or_(
            and_(
                WorkerDirective.state == "recorded",
                WorkerDirective.target_incarnation_id.is_(None),
            ),
            and_(
                WorkerDirective.state == "queued",
                WorkerDirective.target_incarnation_id == incarnation_id,
            ),
        )
        directive_id = await session.scalar(
            select(WorkerDirective.id)
            .where(
                WorkerDirective.engagement_id == engagement_id,
                WorkerDirective.worker_id == worker_id,
                eligibility,
            )
            .order_by(WorkerDirective.created_at.asc(), WorkerDirective.id.asc())
            .limit(1)
        )
        if directive_id is None:
            return None
        now = _utcnow()
        result = await session.execute(
            update(WorkerDirective)
            .where(WorkerDirective.id == directive_id, eligibility)
            .values(
                state="consumed",
                target_incarnation_id=incarnation_id,
                consumed_incarnation_id=incarnation_id,
                status_detail=None,
                consumed_at=now,
                updated_at=now,
            )
            .returning(
                WorkerDirective.id,
                WorkerDirective.conversation_id,
                WorkerDirective.operator_message_id,
                WorkerDirective.content,
            )
        )
        row = result.first()
        if row is None:
            return None
        await session.execute(
            update(OversightMessage)
            .where(
                OversightMessage.id == row.operator_message_id,
                OversightMessage.delivery_status.in_(["recorded", "queued"]),
            )
            .values(delivery_status="consumed", status_detail=None, updated_at=now)
        )
        await record_event(
            session,
            "oversight.directive_consumed",
            engagement_id=engagement_id,
            actor=f"worker:{worker_id}"[:64],
            payload={
                "directive_id": row.id,
                "worker_id": worker_id,
                "incarnation_id": incarnation_id,
                "operator_message_id": row.operator_message_id,
            },
        )
        return {
            "id": row.id,
            "conversation_id": row.conversation_id,
            "operator_message_id": row.operator_message_id,
            "content": redact_text(row.content or "")[:4000],
            "incarnation_id": incarnation_id,
        }

    return await run_write_tx(session_factory, _tx)


async def finish_worker_directive(
    session_factory: Any,
    engagement_id: str,
    worker_id: str,
    incarnation_id: str,
    directive_id: str,
    *,
    outcome: str,
    final_text: str = "",
) -> bool:
    """Persist a truthful terminal delivery state after the model call finishes."""

    async def _tx(session) -> bool:
        directive = await session.get(WorkerDirective, directive_id)
        if (
            directive is None
            or directive.engagement_id != engagement_id
            or directive.worker_id != worker_id
            or directive.state != "consumed"
            or directive.consumed_incarnation_id != incarnation_id
        ):
            return False
        now = _utcnow()
        terminal_state = (
            "answered" if outcome == "completed" else "expired" if outcome == "cancelled" else "failed"
        )
        detail = (
            None
            if terminal_state == "answered"
            else "worker_interrupted"
            if terminal_state == "expired"
            else "worker_turn_failed"
        )
        directive.state = terminal_state
        directive.status_detail = detail
        directive.answered_at = now
        directive.updated_at = now
        operator = await session.get(OversightMessage, directive.operator_message_id)
        if operator is not None:
            operator.delivery_status = terminal_state
            operator.status_detail = detail
            operator.updated_at = now
        answer = (
            redact_text(final_text or "Worker completed the directive.").strip()[:4000]
            if terminal_state == "answered"
            else "Worker directive expired before a response was recorded."
            if terminal_state == "expired"
            else "Worker directive failed during execution. No successful response was recorded."
        )
        provenance = {
            "snapshot_at": now.isoformat(),
            "sources": [
                {"record_type": "worker_directive", "record_id": directive.id},
                {"record_type": "worker_runtime", "record_id": f"{engagement_id}:{worker_id}"},
            ],
            "directive_id": directive.id,
            "incarnation_id": incarnation_id,
        }
        assistant = OversightMessage(
            conversation_id=directive.conversation_id,
            role="assistant",
            kind="worker_directive_response",
            content=answer,
            delivery_status=terminal_state,
            status_detail=detail,
            provenance=provenance,
            created_at=now,
            updated_at=now,
        )
        session.add(assistant)
        conversation = await session.get(OversightConversation, directive.conversation_id)
        if conversation is not None:
            conversation.updated_at = now
        await session.flush()
        await record_event(
            session,
            "oversight.directive_answered"
            if terminal_state == "answered"
            else "oversight.directive_expired"
            if terminal_state == "expired"
            else "oversight.directive_failed",
            engagement_id=engagement_id,
            actor=f"worker:{worker_id}"[:64],
            payload={
                "directive_id": directive.id,
                "worker_id": worker_id,
                "incarnation_id": incarnation_id,
                "assistant_message_id": assistant.id,
                "delivery_status": terminal_state,
            },
        )
        return True

    return await run_write_tx(session_factory, _tx)


async def expire_incarnation_directives_tx(
    session: Any,
    engagement_id: str,
    worker_id: str,
    incarnation_id: str,
    *,
    previous: bool,
) -> int:
    """Expire unfinished delivery inside the caller's write transaction."""
    if previous:
        eligibility = or_(
            and_(
                WorkerDirective.state == "queued",
                WorkerDirective.target_incarnation_id != incarnation_id,
            ),
            and_(
                WorkerDirective.state == "consumed",
                WorkerDirective.consumed_incarnation_id != incarnation_id,
            ),
        )
        detail = "incarnation_replaced"
    else:
        eligibility = or_(
            and_(
                WorkerDirective.state == "queued",
                WorkerDirective.target_incarnation_id == incarnation_id,
            ),
            and_(
                WorkerDirective.state == "consumed",
                WorkerDirective.consumed_incarnation_id == incarnation_id,
            ),
        )
        detail = "worker_stopped"
    ids = list(
        (
            await session.execute(
                select(WorkerDirective.id, WorkerDirective.operator_message_id)
                .where(
                    WorkerDirective.engagement_id == engagement_id,
                    WorkerDirective.worker_id == worker_id,
                    eligibility,
                )
                .limit(DIRECTIVE_QUEUE_LIMIT)
            )
        ).all()
    )
    if not ids:
        return 0
    now = _utcnow()
    directive_ids = [row.id for row in ids]
    await session.execute(
        update(OversightMessage)
        .where(OversightMessage.id.in_([row.operator_message_id for row in ids]))
        .values(delivery_status="expired", status_detail=detail, updated_at=now)
    )
    await session.execute(
        update(WorkerDirective)
        .where(WorkerDirective.id.in_(directive_ids))
        .values(state="expired", status_detail=detail, updated_at=now)
    )
    await record_event(
        session,
        "oversight.directives_expired",
        engagement_id=engagement_id,
        actor=f"worker:{worker_id}"[:64],
        payload={
            "worker_id": worker_id,
            "incarnation_id": incarnation_id,
            "directive_ids": directive_ids,
            "status_detail": detail,
        },
    )
    return len(directive_ids)


async def expire_incarnation_directives(
    session_factory: Any,
    engagement_id: str,
    worker_id: str,
    incarnation_id: str,
    *,
    previous: bool,
) -> int:
    """Expire unfinished delivery without touching unbound draft guidance."""
    return await run_write_tx(
        session_factory,
        lambda session: expire_incarnation_directives_tx(
            session,
            engagement_id,
            worker_id,
            incarnation_id,
            previous=previous,
        ),
    )
