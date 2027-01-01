"""SSE formatting and replay/live-tail async generator over SQLite outbox (PRD 7.7)."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from sqlalchemy import func, select

from mendicant.db.models import ActivityEvent
from mendicant.db.tx import run_read_tx
from mendicant.events.broker import get_broker


def serialize_activity_event(ev: ActivityEvent) -> dict[str, Any]:
    created = ev.created_at
    created_iso = created.isoformat() if hasattr(created, "isoformat") else str(created or "")
    return {
        "id": int(ev.id),
        "kind": ev.kind,
        "engagement_id": ev.engagement_id,
        "session_id": ev.session_id,
        "actor": ev.actor,
        "created_at": created_iso,
        "payload": ev.payload if isinstance(ev.payload, dict) else {},
    }


def format_sse_frame(data: dict[str, Any]) -> str:
    body = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    return f"id: {data['id']}\nevent: {data['kind']}\ndata: {body}\n\n"


async def _fetch_bounds(session_factory: Any) -> tuple[int | None, int | None]:
    async def _q(session):
        row = (await session.execute(select(func.min(ActivityEvent.id), func.max(ActivityEvent.id)))).one()
        return row[0], row[1]

    return await run_read_tx(session_factory, _q)


async def _fetch_after(
    session_factory: Any,
    last_id: int,
    engagement_id: str | None,
    session_id: str | None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    async def _q(session):
        stmt = select(ActivityEvent).where(ActivityEvent.id > last_id)
        if engagement_id is not None:
            stmt = stmt.where(ActivityEvent.engagement_id == engagement_id)
        if session_id is not None:
            stmt = stmt.where(ActivityEvent.session_id == session_id)
        stmt = stmt.order_by(ActivityEvent.id.asc()).limit(limit)
        rows = (await session.execute(stmt)).scalars().all()
        return [serialize_activity_event(r) for r in rows]

    return await run_read_tx(session_factory, _q)


async def sse_event_stream(
    session_factory: Any,
    *,
    last_id: int = 0,
    explicit_cursor: bool = False,
    engagement_id: str | None = None,
    session_id: str | None = None,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
    heartbeat_s: float = 15.0,
    wait_timeout_s: float = 2.0,
) -> AsyncIterator[str]:
    """Yield SSE frames; DB sessions close before every yield and broker wait."""
    if explicit_cursor and last_id > 0:
        min_id, max_id = await _fetch_bounds(session_factory)
        if min_id is not None and last_id < min_id - 1:
            yield 'event: resync\ndata: {"reason":"history_gap"}\n\n'
            last_id = int(max_id or last_id)

    broker = get_broker()
    last_output_at = time.monotonic()
    while True:
        while True:
            batch = await _fetch_after(session_factory, last_id, engagement_id, session_id, limit=500)
            for item in batch:
                yield format_sse_frame(item)
                last_id = int(item["id"])
                last_output_at = time.monotonic()
            if len(batch) < 500:
                break

        if is_disconnected is not None and await is_disconnected():
            return

        idle_for = time.monotonic() - last_output_at
        if idle_for >= heartbeat_s:
            yield f": ping {int(time.time())}\n\n"
            last_output_at = time.monotonic()

        try:
            await broker.wait_for_change(timeout=wait_timeout_s)
        except asyncio.CancelledError:
            raise
