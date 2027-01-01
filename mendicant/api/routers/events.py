"""Authenticated SSE stream endpoint over the transactional outbox."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select

from mendicant.api.errors import APIError
from mendicant.db.models import ActivityEvent
from mendicant.db.tx import run_read_tx
from mendicant.events.sse import sse_event_stream

router = APIRouter()


async def _current_max_event_id(session_factory: Any) -> int:
    async def _q(session):
        return int((await session.execute(select(func.max(ActivityEvent.id)))).scalar_one() or 0)

    return await run_read_tx(session_factory, _q)


@router.get("/api/events")
async def stream_events(
    request: Request,
    engagement_id: str | None = None,
    session_id: str | None = None,
    last_event_id: str | None = Query(default=None),
) -> StreamingResponse:
    sf = request.app.state.session_factory
    last_event_header = request.headers.get("last-event-id")
    header_cursor: int | None = None
    if last_event_header is not None:
        try:
            header_cursor = int(last_event_header.strip())
        except ValueError:
            header_cursor = None

    query_cursor: int | None = None
    if last_event_id is not None:
        try:
            query_cursor = int(last_event_id.strip())
        except ValueError:
            raise APIError(400, "invalid_last_event_id", "last_event_id must be an integer") from None

    max_sqlite_int = 9223372036854775807
    if (header_cursor is not None and header_cursor > max_sqlite_int) or (
        query_cursor is not None and query_cursor > max_sqlite_int
    ):
        raise APIError(400, "invalid_last_event_id", "Event cursor exceeds SQLite integer range")
    if header_cursor is not None:
        start_id = max(0, header_cursor)
        explicit = True
    elif query_cursor is not None:
        start_id = max(0, query_cursor)
        explicit = True
    else:
        start_id = await _current_max_event_id(sf)
        explicit = False

    generator = sse_event_stream(
        sf,
        last_id=start_id,
        explicit_cursor=explicit,
        engagement_id=engagement_id,
        session_id=session_id,
        is_disconnected=request.is_disconnected,
    )
    return StreamingResponse(
        generator,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
