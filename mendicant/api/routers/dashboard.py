"""Aggregated dashboard summary endpoint (PRD 8.2)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Query, Request
from sqlalchemy import func, select

from mendicant.api.errors import APIError
from mendicant.api.schemas.dashboard import DASHBOARD_RANGES
from mendicant.db.models import ActivityEvent, AssetNode, Engagement, EngagementAsset, Finding, LLMUsageEvent, ToolExecution
from mendicant.db.tx import run_read_tx
from mendicant.engine.allocation import assessment_elapsed_s, compute_worker_allocation
from mendicant.events.sse import serialize_activity_event
from mendicant.graphs.exploration import coverage

router = APIRouter()


def _progress_map(cov: dict[str, Any] | None) -> dict[str, Any]:
    cov = cov or {}
    if "tested_count" in cov or "in_scope_total" in cov or "coverage_pct" in cov:
        return {
            "tested": int(cov.get("tested_count") or 0),
            "total": int(cov.get("in_scope_total") or 0),
            "pct": float(cov.get("coverage_pct") or 0.0),
        }
    return {
        "tested": int(cov.get("tested") or 0),
        "total": int(cov.get("total") or 0),
        "pct": float(cov.get("pct") or 0.0),
    }


async def _assessment_runtime_brief(session, row: Engagement, mgr: Any, now: datetime) -> dict[str, Any]:
    wa = await compute_worker_allocation(session, row, task_manager=mgr)
    prog = _progress_map(await coverage(session, row.id))
    return {
        "id": row.id,
        "task_id": row.id,
        "engagement_id": row.id,
        "name": row.name,
        "status": row.status,
        "concurrency": int(row.concurrency if row.concurrency is not None else 4),
        "configured_workers": wa["configured"],
        "target_workers": wa["target"],
        "allocated_workers": wa["allocated"],
        "executing_workers": wa["executing"],
        "available_worker_slots": wa["available_slots"],
        "worker_source": wa["source"],
        "elapsed_s": assessment_elapsed_s(row, now),
        "progress": prog,
        "progress_pct": prog["pct"],
        "tokens_used": int(row.tokens_used or 0),
        "cost_usd": row.cost_usd,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "last_activity_at": row.heartbeat_at.isoformat() if row.heartbeat_at else (row.updated_at.isoformat() if row.updated_at else None),
    }


@router.get("/api/dashboard/summary")
async def dashboard_summary(
    request: Request,
    range_name: str = Query(default="7d", alias="range"),
    profile_id: str | None = None,
    task_id: str | None = None,
    engagement_id: str | None = None,
) -> dict[str, Any]:
    if range_name not in DASHBOARD_RANGES:
        raise APIError(400, "invalid_range", "range must be one of 7d, 30d, 90d")
    scope_raw = (task_id if task_id is not None else engagement_id) or None
    if scope_raw is not None:
        scope_raw = scope_raw.strip() or None
        if scope_raw == "all":
            scope_raw = None
    scoped_tid = scope_raw if scope_raw and scope_raw != "standalone" else None
    is_standalone = scope_raw == "standalone"
    days = DASHBOARD_RANGES[range_name]
    sf = request.app.state.session_factory
    mgr = getattr(request.app.state, "task_manager", None)
    now = datetime.now(timezone.utc)
    cutoff_24h = now - timedelta(hours=24)
    cutoff_range = now - timedelta(days=days)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    async def _q(session):
        running = int(
            (await session.execute(select(func.count()).select_from(Engagement).where(Engagement.status == "running"))).scalar_one()
        )
        paused = int(
            (await session.execute(select(func.count()).select_from(Engagement).where(Engagement.status == "paused"))).scalar_one()
        )
        completed_today = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(Engagement)
                    .where(Engagement.status == "completed", Engagement.updated_at >= today_start)
                )
            ).scalar_one()
        )
        total_non_archived = int(
            (await session.execute(select(func.count()).select_from(Engagement).where(Engagement.archived_at.is_(None)))).scalar_one()
        )

        # Engagement scope filters (None engagement_id for explicit standalone context).
        e_cond = None
        if scoped_tid is not None:
            e_cond = scoped_tid
        f_cond = (Finding.engagement_id == e_cond) if e_cond is not None else (Finding.engagement_id.is_(None) if is_standalone else None)
        te_cond = (ToolExecution.engagement_id == e_cond) if e_cond is not None else (ToolExecution.engagement_id.is_(None) if is_standalone else None)
        le_cond = (LLMUsageEvent.engagement_id == e_cond) if e_cond is not None else (LLMUsageEvent.engagement_id.is_(None) if is_standalone else None)
        ac_cond = (ActivityEvent.engagement_id == e_cond) if e_cond is not None else (ActivityEvent.engagement_id.is_(None) if is_standalone else None)

        sev_conds = [Finding.status == "verified"] + ([f_cond] if f_cond is not None else [])
        sev_rows = (
            await session.execute(
                select(Finding.severity, func.count()).where(*sev_conds).group_by(Finding.severity)
            )
        ).all()
        sev_map = {str(r[0]): int(r[1]) for r in sev_rows}
        verified_total = sum(sev_map.values())
        cand_conds = [Finding.status.in_(("candidate", "pending"))] + ([f_cond] if f_cond is not None else [])
        candidate_count = int(
            (
                await session.execute(
                    select(func.count()).select_from(Finding).where(*cand_conds)
                )
            ).scalar_one()
        )

        if scoped_tid is not None:
            asset_base = select(func.count()).select_from(AssetNode).join(EngagementAsset, EngagementAsset.asset_node_id == AssetNode.id).where(EngagementAsset.engagement_id == scoped_tid)
            asset_total = int((await session.execute(asset_base)).scalar_one())
            asset_in_scope = int(
                (await session.execute(
                    select(func.count()).select_from(AssetNode).join(EngagementAsset, EngagementAsset.asset_node_id == AssetNode.id).where(
                        EngagementAsset.engagement_id == scoped_tid, EngagementAsset.in_scope.is_(True)
                    )
                )).scalar_one()
            )
        elif is_standalone:
            asset_total = int(
                (await session.execute(select(func.count()).select_from(AssetNode).where(AssetNode.id.not_in(select(EngagementAsset.asset_node_id))))).scalar_one()
            )
            asset_in_scope = int(
                (await session.execute(select(func.count()).select_from(AssetNode).where(AssetNode.id.not_in(select(EngagementAsset.asset_node_id)), AssetNode.in_scope.is_(True)))).scalar_one()
            )
        else:
            asset_total = int((await session.execute(select(func.count()).select_from(AssetNode))).scalar_one())
            asset_in_scope = int(
                (await session.execute(select(func.count()).select_from(AssetNode).where(AssetNode.in_scope.is_(True)))).scalar_one()
            )

        tool_total_conds = ([te_cond] if te_cond is not None else [])
        tool_total = int(
            (await session.execute(select(func.count()).select_from(ToolExecution).where(*tool_total_conds))).scalar_one()
        )
        tool_24h_conds = [ToolExecution.created_at >= cutoff_24h] + ([te_cond] if te_cond is not None else [])
        tool_24h = int(
            (await session.execute(select(func.count()).select_from(ToolExecution).where(*tool_24h_conds))).scalar_one()
        )

        usage_filters = []
        if profile_id:
            usage_filters.append(LLMUsageEvent.profile_id == profile_id)
        if le_cond is not None:
            usage_filters.append(le_cond)
        usage_row = (
            await session.execute(
                select(
                    func.coalesce(func.sum(LLMUsageEvent.input_tokens), 0),
                    func.coalesce(func.sum(LLMUsageEvent.output_tokens), 0),
                    func.coalesce(func.sum(LLMUsageEvent.cache_read_tokens), 0),
                    func.sum(LLMUsageEvent.cost_usd),
                ).where(*usage_filters)
            )
        ).one()
        in_tokens = int(usage_row[0] or 0)
        out_tokens = int(usage_row[1] or 0)
        cache_read = int(usage_row[2] or 0)
        cost_usd = float(usage_row[3]) if usage_row[3] is not None else None
        cache_denom = in_tokens + cache_read
        cache_hit_rate = round(100.0 * cache_read / cache_denom, 2) if cache_denom > 0 else 0.0

        series_filters = [LLMUsageEvent.created_at >= cutoff_range]
        if profile_id:
            series_filters.append(LLMUsageEvent.profile_id == profile_id)
        if le_cond is not None:
            series_filters.append(le_cond)
        daily_rows = (
            await session.execute(
                select(
                    func.date(LLMUsageEvent.created_at),
                    func.coalesce(func.sum(LLMUsageEvent.input_tokens), 0),
                    func.coalesce(func.sum(LLMUsageEvent.output_tokens), 0),
                    func.sum(LLMUsageEvent.cost_usd),
                )
                .where(*series_filters)
                .group_by(func.date(LLMUsageEvent.created_at))
            )
        ).all()
        daily_map = {
            str(r[0]): {"input_tokens": int(r[1] or 0), "output_tokens": int(r[2] or 0), "cost_usd": (float(r[3]) if r[3] is not None else None)}
            for r in daily_rows
            if r[0] is not None
        }
        token_series = []
        start_day = (now - timedelta(days=days - 1)).date()
        for offset in range(days):
            day = start_day + timedelta(days=offset)
            key = day.isoformat()
            bucket = daily_map.get(key, {"input_tokens": 0, "output_tokens": 0, "cost_usd": None})
            token_series.append({"date": key, **bucket})

        top_conds = [Finding.status == "verified"] + ([f_cond] if f_cond is not None else [])
        top_rows = (
            await session.execute(
                select(Finding).where(*top_conds).order_by(Finding.created_at.desc(), Finding.id.desc()).limit(6)
            )
        ).scalars().all()
        top_findings = [
            {
                "id": f.id,
                "title": f.title,
                "severity": f.severity,
                "status": f.status,
                "engagement_id": f.engagement_id,
                "created_at": f.created_at.isoformat() if f.created_at else None,
            }
            for f in top_rows
        ]

        recent_conds = [ActivityEvent.kind.not_in(("chat.delta_batch",))] + ([ac_cond] if ac_cond is not None else [])
        recent_rows = (
            await session.execute(
                select(ActivityEvent)
                .where(*recent_conds)
                .order_by(ActivityEvent.id.desc())
                .limit(30)
            )
        ).scalars().all()
        recent_activity = [serialize_activity_event(ev) for ev in recent_rows]

        # Additive runtime fields: single active assessment and selected assessment context.
        active_row = (
            await session.execute(
                select(Engagement)
                .where(Engagement.status.in_(("starting", "running")), Engagement.archived_at.is_(None))
                .order_by(Engagement.updated_at.desc(), Engagement.id.asc())
                .limit(1)
            )
        ).scalars().first()
        active_assessment = await _assessment_runtime_brief(session, active_row, mgr, now) if active_row is not None else None

        selected_assessment = None
        if scoped_tid is not None:
            sel_row = (
                await session.execute(
                    select(Engagement).where(Engagement.id == scoped_tid, Engagement.archived_at.is_(None))
                )
            ).scalars().first()
            if sel_row is None:
                raise APIError(404, "task_not_found", "Task not found", {"task_id": scoped_tid})
            selected_assessment = await _assessment_runtime_brief(session, sel_row, mgr, now)
            # Include recent facts count for lightweight scoped overview.
            selected_assessment["description"] = sel_row.objective or ""

        scope_mode = "assessment" if scoped_tid is not None else ("standalone" if is_standalone else "all")
        return {
            "active_tasks": {
                "running": running,
                "paused": paused,
                "completed_today": completed_today,
                "total_non_archived": total_non_archived,
            },
            "confirmed_findings": {
                "total": verified_total,
                "critical": sev_map.get("critical", 0),
                "high": sev_map.get("high", 0),
                "medium": sev_map.get("medium", 0),
                "low": sev_map.get("low", 0),
                "info": sev_map.get("info", 0),
                "pending": candidate_count,
                "candidate": candidate_count,
            },
            "asset_nodes": {"total": asset_total, "in_scope": asset_in_scope},
            "tool_executions": {"last_24h": tool_24h, "total": tool_total},
            "token_usage": {
                "input_tokens": in_tokens,
                "output_tokens": out_tokens,
                "cache_read_tokens": cache_read,
                "cache_hit_rate_pct": cache_hit_rate,
                "cost_usd": cost_usd,
            },
            "token_series": token_series,
            "top_findings": top_findings,
            "recent_activity": recent_activity,
            "scope": {
                "mode": scope_mode,
                "task_id": scoped_tid,
                "engagement_id": scoped_tid,
            },
            "active_assessment": active_assessment,
            "selected_assessment": selected_assessment,
        }

    return await run_read_tx(sf, _q)
