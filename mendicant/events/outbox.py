"""Transactional outbox writer (PRD 7.7).

``record_event`` flushes an ``activity_events`` row inside the caller's open
SQL transaction and registers a post-commit wakeup on the global broker. A
rolled-back transaction therefore never wakes SSE clients or planners for a
phantom event.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.db.models import ActivityEvent
from mendicant.db.tx import enqueue_post_commit
from mendicant.events.broker import get_broker
from mendicant.security.redaction import redact_data


async def record_event(
    session: AsyncSession,
    kind: str,
    *,
    engagement_id: str | None = None,
    session_id: str | None = None,
    actor: str = "system",
    payload: dict[str, Any] | None = None,
    correlation_id: str | None = None,
) -> ActivityEvent:
    """Insert one outbox event inside the current session transaction."""
    safe_payload = redact_data(payload or {})
    ev = ActivityEvent(
        engagement_id=engagement_id,
        session_id=session_id,
        kind=kind,
        actor=actor[:64] if actor else "system",
        payload=safe_payload,
        correlation_id=correlation_id,
    )
    session.add(ev)
    await session.flush()
    broker = get_broker()
    enqueue_post_commit(session, broker.notify)
    return ev
