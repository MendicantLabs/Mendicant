"""Runtime worker allocation and assessment progress helpers for UI and dashboard."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.db.models import Engagement, WorkerRuntime


def assessment_elapsed_s(row: Engagement, now: datetime | None = None) -> float:
    """Elapsed seconds only for assessments that have left draft status.

    Engagement.started_at has a server default at row creation time, so it must
    never be treated as execution start time for a saved draft.
    """
    if (row.status or "draft") == "draft" or row.started_at is None:
        return 0.0
    now = now or datetime.now(timezone.utc)
    start = row.started_at
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    return max(0.0, (now - start).total_seconds())


async def compute_worker_allocation(
    session: AsyncSession,
    row: Engagement,
    *,
    task_manager: Any = None,
    db_workers: list[WorkerRuntime] | None = None,
) -> dict[str, Any]:
    """Return configured, allocated, and actively executing worker counts.

    Allocated counts unstopped worker loops in the live engine when present.
    Actively executing counts workers whose live status is ``executing`` (or
    carrying a current intent in a non-idle state). Falls back to non-stopped
    persisted runtime rows only when no live engine object exists and the
    engagement is in an active or draining state.
    """
    configured = int(row.concurrency if row.concurrency is not None else 4)
    target = configured
    allocated = 0
    executing = 0
    source = "inactive"

    engines = getattr(task_manager, "engines", None) if task_manager is not None else None
    engine = engines.get(row.id) if isinstance(engines, dict) else None

    if engine is not None and not engine.stop_event.is_set():
        source = "live_engine"
        target = int(getattr(engine, "concurrency_target", None) or configured)
        raw_tasks = getattr(engine, "_workers", None) or {}
        stop_events = getattr(engine, "worker_stop_events", None) or {}
        live_ids = [
            wid
            for wid, task in raw_tasks.items()
            if not task.done() and not (stop_events.get(wid) is not None and stop_events[wid].is_set())
        ]
        ws = getattr(engine, "worker_states", None) or {}
        if not raw_tasks and not live_ids and ws:
            live_ids = [
                wid for wid, st in ws.items()
                if (st.get("status") if isinstance(st, dict) else str(st)) not in ("stopped", "error")
            ]
        allocated = len(live_ids)
        for wid in live_ids:
            st = ws.get(wid)
            st_status = st.get("status") if isinstance(st, dict) else (str(st) if st is not None else "")
            cur_intent = st.get("current_intent_id") if isinstance(st, dict) else None
            if st_status == "executing" or (cur_intent and st_status not in ("idle", "stopped", "error", "")):
                executing += 1
    else:
        if (row.status or "") in ("starting", "running", "pausing", "stopping"):
            if db_workers is None:
                db_workers = list(
                    (
                        await session.execute(
                            select(WorkerRuntime).where(WorkerRuntime.engagement_id == row.id)
                        )
                    ).scalars().all()
                )
            active_rows = [w for w in db_workers if w.status not in ("stopped", "error")]
            if active_rows:
                source = "persisted_workers"
                allocated = len(active_rows)
                executing = sum(
                    1 for w in active_rows
                    if w.status == "executing" or (w.current_intent_id and w.status not in ("idle", "stopped"))
                )

    return {
        "configured": configured,
        "configured_workers": configured,
        "target": target,
        "allocated": allocated,
        "allocated_workers": allocated,
        "executing": executing,
        "executing_workers": executing,
        "available_slots": max(0, configured - allocated),
        "source": source,
    }
