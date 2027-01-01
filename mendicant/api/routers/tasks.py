"""Task lifecycle, CRUD, scope, overview, and worker REST routes (W2-C).

All routes use full ``/api/...`` paths and rely on ``SecurityMiddleware`` for
session/CSRF enforcement once mounted by the lead in ``create_app``. Engine
integration goes through the frozen lazy ``get_task_manager`` hook so this
module never imports ``mendicant.engine.manager`` at module import time.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from sqlalchemy import Integer, cast, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.api.deps import (
    client_ip,
    get_session_factory,
    paginated_envelope,
    pagination_params,
    write_audit,
)
from mendicant.api.errors import APIError
from mendicant.api.schemas.tasks import TaskCreate
from mendicant.db.models import (
    ActivityEvent,
    ChatRun,
    ChatSession,
    Engagement,
    Fact,
    Goal,
    Intent,
    TaskPlan,
    ToolApproval,
    ToolExecution,
    WorkerRuntime,
    WorkerStep,
    Finding,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.allocation import assessment_elapsed_s, compute_worker_allocation
from mendicant.engine.scope_ops import (
    apply_task_scope_change,
    validate_expected_state_version,
    validate_scope_payload,
)
from mendicant.events.outbox import record_event
from mendicant.graphs.exploration import coverage
from mendicant.tools.executors import data_dir_for_session_factory, workspace_root_for

logger = logging.getLogger("mendicant.api.routers.tasks")

router = APIRouter()

_MODES = ("recon", "guided", "auto")
_RUNNING_STATUSES = ("running", "starting", "pausing")
_ACTIVE_WORKER_STATUSES = ("idle", "claiming", "executing", "awaiting_approval")
_SEVERITIES = ("critical", "high", "medium", "low")


def get_task_manager(request: Request):
    """Return the app task manager, constructing and caching it lazily if absent."""
    existing = getattr(request.app.state, "task_manager", None)
    if existing is not None:
        return existing
    from mendicant.engine.manager import TaskManager

    mgr = TaskManager(
        get_session_factory(request),
        pool=getattr(request.app.state, "llm_pool", None),
        tool_runtime=getattr(request.app.state, "tool_runtime", None),
        mcp_manager=getattr(request.app.state, "mcp_manager", None),
        dev_local_executor=bool(getattr(request.app.state, "allow_local_executor", False)),
        sandbox_orchestrator=getattr(request.app.state, "sandbox_orchestrator", None),
    )
    request.app.state.task_manager = mgr
    return mgr


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _utc_naive(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _actor_for(request: Request) -> str:
    user = getattr(request.state, "user", None) or {}
    name = user.get("username") if isinstance(user, dict) else None
    return str(name or "admin")


def _map_coverage(cov: dict[str, Any] | None) -> dict[str, Any]:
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


def _default_findings_counts() -> dict[str, int]:
    return {"critical": 0, "high": 0, "medium": 0, "low": 0, "candidate": 0, "verified": 0}


def _sandbox_dict(row: Engagement, allow_local: bool, orchestrator: Any | None = None) -> dict[str, Any]:
    base = {
        "state": "dev_local_executor" if allow_local else "not_started_m2",
        "image": row.sandbox_image,
        "container_id_short": None,
        "workspace_volume": None,
    }
    if orchestrator is not None and getattr(orchestrator, "enabled", False):
        info = orchestrator.info_for(row.id) if hasattr(orchestrator, "info_for") else None
        if info:
            base.update(
                {
                    "state": info.get("state") or "running",
                    "image": info.get("image") or row.sandbox_image,
                    "container_id_short": info.get("container_id_short"),
                    "workspace_volume": info.get("workspace_volume"),
                    "network_mode": info.get("network_mode") or row.network_mode,
                    "scope_enforcement": info.get("scope_enforcement"),
                }
            )
        else:
            mode = row.network_mode if row.network_mode in ("bridge_egress", "proxy_only") else "bridge_egress"
            badge = (
                "Network-contained (proxy only)"
                if mode == "proxy_only"
                else "Policy gate (bash can bypass network scope)"
            )
            base.update(
                {
                    "state": "ready_on_start",
                    "network_mode": mode,
                    "scope_enforcement": badge,
                }
            )
    return base


def serialize_task(
    row: Engagement,
    *,
    coverage: dict[str, Any] | None = None,
    findings_counts: dict[str, int] | None = None,
    active_workers: int | None = None,
    sandbox: dict[str, Any] | None = None,
    active_runs: dict[str, int] | None = None,
    last_activity_at: Any = None,
) -> dict[str, Any]:
    """Serialize an Engagement row into a JSON-safe task dictionary."""
    cfg = dict(row.config_json or {})
    fc = _default_findings_counts()
    if findings_counts:
        for key in fc:
            if key in findings_counts:
                fc[key] = int(findings_counts[key] or 0)
    out: dict[str, Any] = {
        "id": row.id,
        "name": row.name,
        "company": row.company or "",
        "objective": row.objective if row.objective is not None else "",
        "description": row.objective if row.objective is not None else "",
        "rules_of_engagement": row.rules_of_engagement or "",
        "mode": row.mode,
        "status": row.status,
        "status_reason": row.status_reason,
        "state_version": int(row.state_version or 0),
        "concurrency": int(row.concurrency or 1),
        "network_mode": row.network_mode,
        "scope": dict(row.scope_json or {}),
        "config": cfg,
        "policy_revision": int(row.policy_revision or 1),
        "policy_stopped": bool(row.policy_stopped),
        "autonomy_acknowledged": bool(cfg.get("autonomy_acknowledged", False)),
        "tokens_used": int(row.tokens_used or 0),
        "token_budget": row.token_budget,
        "cost_usd": row.cost_usd,
        "cost_budget_usd": row.cost_budget_usd,
        "time_budget_s": row.time_budget_s,
        "sandbox_image": row.sandbox_image,
        "archived": bool(row.archived_at is not None),
        "archived_at": _iso(row.archived_at),
        "client_request_id": row.client_request_id,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "started_at": _iso(row.started_at),
        "last_activity_at": _iso(last_activity_at),
        "coverage": _map_coverage(coverage),
        "findings_counts": fc,
        "active_workers": int(active_workers or 0),
    }
    if sandbox is not None:
        out["sandbox"] = sandbox
    if active_runs is not None:
        out["active_runs"] = active_runs
    return out


async def _batch_findings_counts(session: AsyncSession, ids: list[str]) -> dict[str, dict[str, int]]:
    result: dict[str, dict[str, int]] = {eid: _default_findings_counts() for eid in ids}
    if not ids:
        return result
    rows = (
        await session.execute(
            select(Finding.engagement_id, Finding.severity, Finding.status, func.count())
            .where(Finding.engagement_id.in_(ids))
            .group_by(Finding.engagement_id, Finding.severity, Finding.status)
        )
    ).all()
    for eng_id, severity, status, cnt in rows:
        if eng_id not in result:
            continue
        n = int(cnt or 0)
        if status == "candidate":
            result[eng_id]["candidate"] += n
        if status == "verified":
            result[eng_id]["verified"] += n
            if severity in _SEVERITIES:
                result[eng_id][severity] += n
    return result


async def _batch_active_workers(session: AsyncSession, ids: list[str]) -> dict[str, int]:
    counts = {eid: 0 for eid in ids}
    if not ids:
        return counts
    rows = (
        await session.execute(
            select(WorkerRuntime.engagement_id, func.count())
            .where(
                WorkerRuntime.engagement_id.in_(ids),
                WorkerRuntime.status.in_(_ACTIVE_WORKER_STATUSES),
            )
            .group_by(WorkerRuntime.engagement_id)
        )
    ).all()
    for eng_id, cnt in rows:
        if eng_id in counts:
            counts[eng_id] = int(cnt or 0)
    return counts


async def _active_runs_for(session: AsyncSession, task_id: str) -> dict[str, int]:
    running_intents = int(
        (
            await session.execute(
                select(func.count())
                .select_from(Intent)
                .where(Intent.engagement_id == task_id, Intent.status == "running")
            )
        ).scalar_one()
        or 0
    )
    queued_intents = int(
        (
            await session.execute(
                select(func.count())
                .select_from(Intent)
                .where(Intent.engagement_id == task_id, Intent.status == "queued")
            )
        ).scalar_one()
        or 0
    )
    active_chat_runs = int(
        (
            await session.execute(
                select(func.count(ChatRun.id))
                .join(ChatSession, ChatRun.session_id == ChatSession.id)
                .where(
                    ChatSession.engagement_id == task_id,
                    ChatRun.status.in_(("queued", "running")),
                )
            )
        ).scalar_one()
        or 0
    )
    return {
        "running_intents": running_intents,
        "queued_intents": queued_intents,
        "active_chat_runs": active_chat_runs,
    }


async def _task_detail_response(request: Request, task_id: str) -> dict[str, Any]:
    sf = get_session_factory(request)
    allow_local = bool(getattr(request.app.state, "allow_local_executor", False))

    async def _read(session: AsyncSession) -> dict[str, Any]:
        row = (
            await session.execute(
                select(Engagement).where(Engagement.id == task_id)
            )
        ).scalar_one_or_none()
        if row is None:
            raise APIError(404, "task_not_found", "Task not found", {"task_id": task_id})
        cov = await coverage(session, task_id)
        fc_map = await _batch_findings_counts(session, [task_id])
        aw_map = await _batch_active_workers(session, [task_id])
        active_runs = await _active_runs_for(session, task_id)
        last_act = await session.scalar(
            select(func.max(ActivityEvent.created_at)).where(ActivityEvent.engagement_id == task_id)
        )
        return serialize_task(
            row,
            coverage=_map_coverage(cov),
            findings_counts=fc_map[task_id],
            active_workers=aw_map[task_id],
            sandbox=_sandbox_dict(row, allow_local, getattr(request.app.state, "sandbox_orchestrator", None)),
            active_runs=active_runs,
            last_activity_at=last_act,
        )

    return await run_read_tx(sf, _read)


async def _require_engagement_row(session: AsyncSession, task_id: str) -> Engagement:
    row = (
        await session.execute(select(Engagement).where(Engagement.id == task_id))
    ).scalar_one_or_none()
    if row is None:
        raise APIError(404, "task_not_found", "Task not found", {"task_id": task_id})
    return row


# ---------------------------------------------------------------------------
# Collection routes (static prefixes registered before /{task_id} subroutes)
# ---------------------------------------------------------------------------


@router.get("/api/tasks")
async def list_tasks(
    request: Request,
    status: str | None = None,
    archived: bool = False,
    q: str | None = None,
    company: str | None = None,
    sort: str = Query(default="-updated_at"),
    page: tuple[int, int] = Depends(pagination_params),
) -> dict[str, Any]:
    sf = get_session_factory(request)
    limit, offset = page

    async def _read(session: AsyncSession):
        conds = [Engagement.archived_at.is_not(None) if archived else Engagement.archived_at.is_(None)]
        if status and status.strip():
            statuses = [s.strip() for s in status.split(",") if s.strip()]
            if len(statuses) == 1:
                conds.append(Engagement.status == statuses[0])
            elif statuses:
                conds.append(Engagement.status.in_(statuses))
        if q and q.strip():
            escaped = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped}%"
            conds.append(
                or_(
                    Engagement.name.ilike(pattern, escape="\\"),
                    Engagement.objective.ilike(pattern, escape="\\"),
                    Engagement.id.ilike(pattern, escape="\\"),
                )
            )
        if company and company.strip():
            conds.append(Engagement.company == company.strip())

        total = int(
            (await session.execute(select(func.count()).select_from(Engagement).where(*conds))).scalar_one()
        )

        raw_sort = (sort or "-updated_at").strip()
        desc = raw_sort.startswith("-")
        key = raw_sort.lstrip("-+")
        if key not in ("updated_at", "created_at", "name", "priority"):
            key = "updated_at"
            desc = True
        # Engagement has no dedicated priority column in the current schema; task
        # priority is carried in config_json["priority"] (numeric).
        priority_col = func.coalesce(
            cast(Engagement.config_json["priority"], Integer), 0
        )
        sort_col = {
            "updated_at": Engagement.updated_at,
            "created_at": Engagement.created_at,
            "name": Engagement.name,
            "priority": priority_col,
        }[key]
        order_expr = sort_col.desc() if desc else sort_col.asc()
        rows = list(
            (
                await session.execute(
                    select(Engagement)
                    .where(*conds)
                    .order_by(order_expr, Engagement.id.asc())
                    .limit(limit)
                    .offset(offset)
                )
            ).scalars().all()
        )
        ids = [r.id for r in rows]
        fc_map = await _batch_findings_counts(session, ids)
        aw_map = await _batch_active_workers(session, ids)
        la_map: dict[str, Any] = {}
        if ids:
            la_rows = (
                await session.execute(
                    select(ActivityEvent.engagement_id, func.max(ActivityEvent.created_at))
                    .where(ActivityEvent.engagement_id.in_(ids))
                    .group_by(ActivityEvent.engagement_id)
                )
            ).all()
            la_map = {r[0]: r[1] for r in la_rows if r[0]}
        allow_local = bool(getattr(request.app.state, "allow_local_executor", False))
        items: list[dict[str, Any]] = []
        for r in rows:
            cov = _map_coverage(await coverage(session, r.id))
            items.append(
                serialize_task(
                    r,
                    coverage=cov,
                    findings_counts=fc_map.get(r.id),
                    active_workers=aw_map.get(r.id, 0),
                    sandbox=_sandbox_dict(r, allow_local, getattr(request.app.state, "sandbox_orchestrator", None)),
                    last_activity_at=la_map.get(r.id),
                )
            )
        return items, total

    items, total = await run_read_tx(sf, _read)
    return paginated_envelope(items, total, limit, offset)


@router.post("/api/tasks")
async def create_task(
    request: Request,
    response: Response,
    body: TaskCreate,
) -> dict[str, Any]:
    sf = get_session_factory(request)
    scope_obj = validate_scope_payload(body.scope)
    canonical_scope = scope_obj.to_dict()

    ack = bool(body.autonomy_acknowledged)
    if body.mode == "auto" and not ack:
        raise APIError(
            400,
            "autonomy_ack_required",
            "Mode 'auto' requires autonomy_acknowledged=true",
            {"field": "autonomy_acknowledged"},
        )

    header_key = (request.headers.get("idempotency-key") or "").strip()
    body_key = (body.client_request_id or "").strip()
    client_request_id = header_key or body_key or None
    if client_request_id is not None and len(client_request_id) > 64:
        raise APIError(400, "invalid_idempotency_key", "Idempotency key must be at most 64 characters")

    cfg = dict(body.config or {})
    cfg["autonomy_acknowledged"] = ack

    token_budget = body.token_budget if body.token_budget is not None else cfg.get("token_budget")
    if token_budget is not None:
        if isinstance(token_budget, bool) or not isinstance(token_budget, int) or token_budget < 0:
            raise APIError(400, "invalid_budget", "token_budget must be a non-negative integer or null")
    else:
        token_budget = None

    cost_budget_usd = body.cost_budget_usd if body.cost_budget_usd is not None else cfg.get("cost_budget_usd")
    if cost_budget_usd is not None:
        if isinstance(cost_budget_usd, bool) or not isinstance(cost_budget_usd, (int, float)) or cost_budget_usd < 0:
            raise APIError(400, "invalid_budget", "cost_budget_usd must be a non-negative number or null")
        cost_budget_usd = float(cost_budget_usd)

    time_budget_s = body.time_budget_s if body.time_budget_s is not None else cfg.get("time_budget_s")
    if time_budget_s is not None:
        if isinstance(time_budget_s, bool) or not isinstance(time_budget_s, int) or time_budget_s <= 0:
            raise APIError(400, "invalid_budget", "time_budget_s must be a positive integer or null")

    cfg["token_budget"] = token_budget
    cfg["cost_budget_usd"] = cost_budget_usd
    cfg["time_budget_s"] = time_budget_s

    objective = body.objective if body.objective is not None else body.name

    async def _find_existing(session: AsyncSession) -> Engagement | None:
        return (
            await session.execute(
                select(Engagement).where(Engagement.client_request_id == client_request_id)
            )
        ).scalar_one_or_none()

    if client_request_id is not None:
        existing = await run_read_tx(sf, _find_existing)
        if existing is not None:
            response.headers["X-Idempotent-Replay"] = "true"
            return await _task_detail_response(request, existing.id)

    now = datetime.now(timezone.utc)
    task_id = None

    async def _insert(session: AsyncSession) -> str:
        nonlocal task_id
        row = Engagement(
            name=body.name,
            company=body.company,
            objective=objective,
            rules_of_engagement=body.rules_of_engagement,
            mode=body.mode,
            status="draft",
            started_at=None,
            scope_json=canonical_scope,
            config_json=cfg,
            concurrency=body.concurrency,
            network_mode=body.network_mode,
            sandbox_image=body.sandbox_image,
            policy_revision=1,
            policy_stopped=False,
            state_version=0,
            client_request_id=client_request_id,
            token_budget=token_budget,
            cost_budget_usd=cost_budget_usd,
            time_budget_s=time_budget_s,
            tokens_used=0,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        await session.flush()
        task_id = row.id
        await record_event(
            session,
            "task.status_changed",
            engagement_id=row.id,
            payload={
                "task_id": row.id,
                "from_status": None,
                "to_status": "draft",
                "status_reason": None,
                "state_version": 0,
            },
        )
        await write_audit(
            session,
            action="task.created",
            actor=_actor_for(request),
            target_type="task",
            target_id=row.id,
            remote_ip=client_ip(request),
            diff={"name": row.name, "mode": row.mode, "scope": canonical_scope},
        )
        return row.id

    try:
        created_id = await run_write_tx(sf, _insert)
    except IntegrityError:
        if client_request_id is None:
            raise
        existing = await run_read_tx(sf, _find_existing)
        if existing is None:
            raise
        response.headers["X-Idempotent-Replay"] = "true"
        return await _task_detail_response(request, existing.id)

    return await _task_detail_response(request, created_id)


@router.post("/api/emergency-stop")
async def global_emergency_stop(
    request: Request, payload: dict | None = Body(default=None)
) -> dict[str, Any]:
    mgr = get_task_manager(request)
    return await mgr.emergency_stop_all(actor="operator")


@router.post("/api/emergency-stop/clear")
async def clear_global_emergency_stop(
    request: Request, payload: dict | None = Body(default=None)
) -> dict[str, Any]:
    mgr = get_task_manager(request)
    return await mgr.clear_global_emergency_stop()


# ---------------------------------------------------------------------------
# Item routes
# ---------------------------------------------------------------------------


@router.get("/api/tasks/{task_id}")
async def get_task(task_id: str, request: Request) -> dict[str, Any]:
    return await _task_detail_response(request, task_id)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


@router.patch("/api/tasks/{task_id}")
async def patch_task(
    task_id: str,
    request: Request,
    payload: dict | None = Body(default=None),
) -> dict[str, Any]:
    payload = dict(payload or {})
    if "scope" in payload:
        raise APIError(
            400,
            "use_scope_endpoint",
            f"Use PUT /api/tasks/{task_id}/scope to modify scope",
        )

    sf = get_session_factory(request)
    mgr = getattr(request.app.state, "task_manager", None)

    if "name" in payload:
        if not isinstance(payload["name"], str) or not (1 <= len(payload["name"].strip()) <= 200):
            raise APIError(400, "invalid_field", "name must be a string of 1..200 characters", {"field": "name"})
    if "objective" in payload:
        if not isinstance(payload["objective"], str) or not (1 <= len(payload["objective"].strip()) <= 5000):
            raise APIError(400, "invalid_field", "objective must be a string of 1..5000 characters", {"field": "objective"})
    if "rules_of_engagement" in payload and not isinstance(payload["rules_of_engagement"], str):
        raise APIError(400, "invalid_field", "rules_of_engagement must be a string", {"field": "rules_of_engagement"})
    if "company" in payload and (
        not isinstance(payload["company"], str) or len(payload["company"]) > 256
    ):
        raise APIError(400, "invalid_field", "company must be a string of at most 256 characters", {"field": "company"})
    if "concurrency" in payload and (not _is_int(payload["concurrency"]) or not (1 <= payload["concurrency"] <= 16)):
        raise APIError(400, "invalid_field", "concurrency must be an integer in 1..16", {"field": "concurrency"})
    if "mode" in payload and payload["mode"] not in _MODES:
        raise APIError(400, "invalid_field", "mode must be one of recon, guided, auto", {"field": "mode"})
    if "autonomy_acknowledged" in payload and not isinstance(payload["autonomy_acknowledged"], bool):
        raise APIError(400, "invalid_field", "autonomy_acknowledged must be a boolean", {"field": "autonomy_acknowledged"})
    if "token_budget" in payload and payload["token_budget"] is not None and (
        not _is_int(payload["token_budget"]) or payload["token_budget"] < 0
    ):
        raise APIError(400, "invalid_field", "token_budget must be a non-negative integer or null", {"field": "token_budget"})
    if "cost_budget_usd" in payload and payload["cost_budget_usd"] is not None and (
        not _is_number(payload["cost_budget_usd"]) or payload["cost_budget_usd"] < 0
    ):
        raise APIError(400, "invalid_field", "cost_budget_usd must be a non-negative number or null", {"field": "cost_budget_usd"})
    if "time_budget_s" in payload and payload["time_budget_s"] is not None and (
        not _is_int(payload["time_budget_s"]) or payload["time_budget_s"] <= 0
    ):
        raise APIError(400, "invalid_field", "time_budget_s must be a positive integer or null", {"field": "time_budget_s"})
    if "config" in payload and not isinstance(payload["config"], dict):
        raise APIError(400, "invalid_field", "config must be an object", {"field": "config"})

    expected_sv: int | None = None
    if "expected_state_version" in payload and payload["expected_state_version"] is not None:
        if not _is_int(payload["expected_state_version"]):
            raise APIError(400, "invalid_precondition", "expected_state_version must be an integer")
        expected_sv = payload["expected_state_version"]
    elif "expected_version" in payload and payload["expected_version"] is not None:
        if not _is_int(payload["expected_version"]):
            raise APIError(400, "invalid_precondition", "expected_version must be an integer")
        expected_sv = payload["expected_version"]

    expected_updated_at: datetime | None = None
    if payload.get("updated_at") is not None:
        raw_u = payload["updated_at"]
        if not isinstance(raw_u, str):
            raise APIError(400, "invalid_precondition", "updated_at precondition must be an ISO string")
        try:
            expected_updated_at = datetime.fromisoformat(raw_u.replace("Z", "+00:00"))
        except ValueError as exc:
            raise APIError(400, "invalid_precondition", "updated_at precondition is not valid ISO-8601") from exc

    pre_status, pre_conc = await run_read_tx(
        sf,
        lambda s: _read_status_conc(s, task_id),
    )
    new_conc = payload.get("concurrency")
    conc_changed = new_conc is not None and new_conc != pre_conc
    scale_running = pre_status == "running" and conc_changed and mgr is not None
    if scale_running:
        await mgr.validate_worker_scale(task_id, new_conc)

    now = datetime.now(timezone.utc)
    column_map: dict[str, str] = {
        "name": "name",
        "objective": "objective",
        "rules_of_engagement": "rules_of_engagement",
        "company": "company",
        "concurrency": "concurrency",
        "mode": "mode",
        "token_budget": "token_budget",
        "cost_budget_usd": "cost_budget_usd",
        "time_budget_s": "time_budget_s",
    }

    async def _tx(session: AsyncSession) -> None:
        await session.execute(
            update(Engagement)
            .where(Engagement.id == task_id)
            .values(heartbeat_at=Engagement.heartbeat_at, updated_at=Engagement.updated_at)
        )
        row = (
            await session.execute(select(Engagement).where(Engagement.id == task_id))
        ).scalar_one_or_none()
        if row is None:
            raise APIError(404, "task_not_found", "Task not found", {"task_id": task_id})
        cur_sv = int(row.state_version or 0)
        conflict_details = {
            "current_state_version": cur_sv,
            "state_version": cur_sv,
            "current_status": row.status,
            "updated_at": _iso(row.updated_at),
        }
        if expected_sv is not None and expected_sv != cur_sv:
            raise APIError(409, "state_version_conflict", "Task state changed since request was prepared", conflict_details)
        if expected_updated_at is not None:
            if _utc_naive(row.updated_at) != _utc_naive(expected_updated_at):
                raise APIError(409, "state_version_conflict", "Task updated_at changed since request was prepared", conflict_details)

        cur_cfg = dict(row.config_json or {})
        new_cfg = dict(cur_cfg)
        changes: dict[str, Any] = {}
        before: dict[str, Any] = {}
        after: dict[str, Any] = {}

        for key, col in column_map.items():
            if key in payload:
                val = payload[key]
                if key in ("name", "objective") and isinstance(val, str):
                    val = val.strip()
                if key == "cost_budget_usd" and val is not None:
                    val = float(val)
                if getattr(row, col) != val:
                    before[key] = getattr(row, col)
                    after[key] = val
                changes[col] = val

        if "config" in payload:
            patch_cfg = dict(payload["config"])
            patch_cfg.pop("autonomy_acknowledged", None)
            if isinstance(patch_cfg.get("role_bindings"), dict):
                merged_rb = dict(cur_cfg.get("role_bindings") or {})
                merged_rb.update(patch_cfg["role_bindings"])
                patch_cfg["role_bindings"] = merged_rb
            new_cfg.update(patch_cfg)
            new_cfg["autonomy_acknowledged"] = bool(
                cur_cfg.get("autonomy_acknowledged", False)
            )
            if new_cfg != cur_cfg:
                before["config"] = cur_cfg
                after["config"] = new_cfg
            changes["config_json"] = new_cfg

        new_mode = payload.get("mode", row.mode)
        new_ack = (
            bool(payload["autonomy_acknowledged"])
            if "autonomy_acknowledged" in payload
            else bool(cur_cfg.get("autonomy_acknowledged", False))
        )
        if "autonomy_acknowledged" in payload:
            new_cfg["autonomy_acknowledged"] = bool(payload["autonomy_acknowledged"])
            changes["config_json"] = new_cfg
            before["autonomy_acknowledged"] = bool(cur_cfg.get("autonomy_acknowledged", False))
            after["autonomy_acknowledged"] = bool(payload["autonomy_acknowledged"])
        if new_mode == "auto" and not new_ack:
            raise APIError(
                400,
                "autonomy_ack_required",
                "Mode 'auto' requires autonomy_acknowledged=true",
                {"field": "autonomy_acknowledged"},
            )

        changes["updated_at"] = now
        changes["state_version"] = cur_sv + 1
        updated_ids = list(
            (
                await session.execute(
                    update(Engagement)
                    .where(Engagement.id == task_id, Engagement.state_version == cur_sv)
                    .values(**changes)
                    .returning(Engagement.id)
                )
            ).scalars().all()
        )
        if not updated_ids:
            fresh = await session.get(Engagement, task_id)
            raise APIError(
                409,
                "state_version_conflict",
                "Task state changed since request was prepared",
                {
                    "current_state_version": int(fresh.state_version) if fresh else cur_sv,
                    "state_version": int(fresh.state_version) if fresh else cur_sv,
                    "current_status": fresh.status if fresh else row.status,
                },
            )
        changed_keys = sorted(set(after.keys()) | ({"config"} if "config" in payload else set()))
        await write_audit(
            session,
            action="task.updated",
            actor=_actor_for(request),
            target_type="task",
            target_id=task_id,
            remote_ip=client_ip(request),
            diff={"before": before, "after": after, "updated_fields": changed_keys},
        )
        await record_event(
            session,
            "task.status_changed",
            engagement_id=task_id,
            payload={
                "task_id": task_id,
                "from_status": row.status,
                "to_status": row.status,
                "status_reason": row.status_reason,
                "state_version": cur_sv + 1,
                "updated_fields": sorted(set(changes.keys()) - {"updated_at", "state_version"}),
            },
        )

    await run_write_tx(sf, _tx)

    if scale_running:
        try:
            await mgr.scale_workers(task_id, new_conc)
        except Exception:  # noqa: BLE001 - DB truth already committed; scale retries/idempotent
            logger.exception("post-commit scale_workers failed for task %s", task_id)

    return await _task_detail_response(request, task_id)


async def _read_status_conc(session: AsyncSession, task_id: str) -> tuple[str, int]:
    row = await session.get(Engagement, task_id)
    if row is None:
        raise APIError(404, "task_not_found", "Task not found", {"task_id": task_id})
    return row.status, int(row.concurrency or 1)


@router.delete("/api/tasks/{task_id}")
async def delete_task(
    task_id: str,
    request: Request,
    payload: dict | None = Body(default=None),
) -> dict[str, Any]:
    payload = payload or {}
    sf = get_session_factory(request)

    async def _check(session: AsyncSession) -> Engagement:
        return await _require_engagement_row(session, task_id)

    row = await run_read_tx(sf, _check)
    if payload.get("confirm_name") != row.name:
        raise APIError(400, "confirm_name_mismatch", "confirm_name must match the task name exactly")
    if row.status in _RUNNING_STATUSES:
        raise APIError(409, "task_running", "Stop a running task before deleting it", {"status": row.status})

    purge = bool(payload.get("purge", False))
    delete_findings = bool(payload.get("delete_findings", False))
    delete_workspace = bool(payload.get("delete_workspace", False))
    now = datetime.now(timezone.utc)

    if not purge:
        async def _archive_tx(session: AsyncSession) -> None:
            await session.execute(
                update(Engagement)
                .where(Engagement.id == task_id)
                .values(archived_at=now, updated_at=now, state_version=Engagement.state_version + 1)
            )
            await write_audit(
                session,
                action="task.archived",
                actor=_actor_for(request),
                target_type="task",
                target_id=task_id,
                remote_ip=client_ip(request),
                diff={"archived": True},
            )

        await run_write_tx(sf, _archive_tx)
        return {"deleted": False, "archived": True, "id": task_id}

    async def _purge_tx(session: AsyncSession) -> None:
        # Audit row first (audit_log.target_id has no FK to engagements and survives).
        await write_audit(
            session,
            action="task.deleted",
            actor=_actor_for(request),
            target_type="task",
            target_id=task_id,
            remote_ip=client_ip(request),
            diff={"name": row.name, "delete_findings": delete_findings, "purge": True},
        )
        if delete_findings:
            await session.execute(delete(Finding).where(Finding.engagement_id == task_id))
        # Explicitly remove SET NULL / non-cascade engagement children so no
        # orphaned intents, approvals, executions, or steps remain behind.
        await session.execute(delete(WorkerStep).where(WorkerStep.engagement_id == task_id))
        await session.execute(delete(ToolApproval).where(ToolApproval.engagement_id == task_id))
        await session.execute(delete(ToolExecution).where(ToolExecution.engagement_id == task_id))
        await session.execute(delete(Intent).where(Intent.engagement_id == task_id))
        # Remaining FK references to engagements use CASCADE or SET NULL in SQLite
        # (PRAGMA foreign_keys=ON enforced on every connection).
        await session.execute(delete(Engagement).where(Engagement.id == task_id))

    await run_write_tx(sf, _purge_tx)

    orch = getattr(request.app.state, "sandbox_orchestrator", None)
    if orch is not None and getattr(orch, "enabled", False):
        import contextlib as _contextlib

        with _contextlib.suppress(Exception):
            await orch.remove_task_sandbox(task_id, keep_volume=False)

    if delete_workspace:
        data_dir = data_dir_for_session_factory(sf)
        ws_root = (Path(data_dir) / "workspaces").resolve()
        target = workspace_root_for(task_id, Path(data_dir)).resolve()
        if target.parent == ws_root and target != ws_root and target.name:
            def _rm() -> None:
                if target.exists():
                    shutil.rmtree(target, ignore_errors=False)

            await asyncio.to_thread(_rm)

    return {"deleted": True, "archived": False, "id": task_id}


# ---------------------------------------------------------------------------
# Lifecycle routes
# ---------------------------------------------------------------------------


def _require_mutable_readiness(task: Engagement) -> None:
    if task.archived_at is not None or task.status not in {
        "draft",
        "starting",
        "running",
        "paused",
        "interrupted",
    }:
        raise APIError(
            409,
            "task_read_only",
            "Execution readiness provisioning is unavailable for this assessment lifecycle.",
        )


def _require_unarchived_lifecycle(task: Engagement) -> None:
    if task.archived_at is not None:
        raise APIError(409, "task_read_only", "Archived assessment lifecycle records are read-only.")


def _require_not_historical_stop(task: Engagement, *, emergency: bool) -> None:
    terminal = {"completed", "stopped", "failed", "archived"} if emergency else {"completed", "failed", "archived"}
    if task.archived_at is not None or task.status in terminal:
        raise APIError(
            409,
            "task_read_only",
            "Historical assessment lifecycle records are read-only.",
        )


async def _execution_readiness_response(task_id: str, request: Request, *, live: bool) -> dict[str, Any]:
    sf = get_session_factory(request)
    exists = await run_read_tx(sf, lambda session: session.get(Engagement, task_id))
    if exists is None:
        raise APIError(404, "task_not_found", "Task not found")
    if live:
        _require_mutable_readiness(exists)
    mgr = get_task_manager(request)
    report = await mgr.execution_readiness(task_id, provision=live, live=live)
    if live:
        async def _audit(session):
            task = await session.get(Engagement, task_id)
            if task is None:
                raise APIError(404, "task_not_found", "Task not found")
            _require_mutable_readiness(task)
            await write_audit(
                session,
                action="task.execution_readiness",
                actor=_actor_for(request),
                target_type="task",
                target_id=task_id,
                remote_ip=client_ip(request),
                diff={
                    "ready": bool(report.get("ready")),
                    "executor_type": report.get("executor_type"),
                    "image": report.get("image"),
                    "image_digest": report.get("image_digest"),
                },
            )

        try:
            await run_write_tx(sf, _audit)
        except APIError as exc:
            if exc.code != "task_read_only":
                raise
            cleanup = "unavailable"
            orch = getattr(mgr, "sandbox_orchestrator", None)
            if orch is not None and getattr(orch, "enabled", False):
                try:
                    stopped = await orch.stop_task_sandbox(task_id)
                    if stopped is False:
                        cleanup = "failed"
                        logging.getLogger(__name__).error(
                            "readiness cleanup returned failure for task %s; manual sandbox cleanup may be required",
                            task_id,
                        )
                    else:
                        cleanup = "completed"
                except Exception:  # noqa: BLE001 - preserve the lifecycle error
                    cleanup = "failed"
                    logging.getLogger(__name__).warning(
                        "readiness cleanup failed for task %s; manual sandbox cleanup may be required",
                        task_id,
                        exc_info=True,
                    )
            cleanup_message = {
                "completed": "Sandbox cleanup completed.",
                "unavailable": "Sandbox cleanup was unavailable.",
                "failed": "Sandbox cleanup failed; manual cleanup may be required.",
            }[cleanup]
            raise APIError(
                409,
                "task_read_only",
                f"The assessment became read-only during readiness provisioning. {cleanup_message} No readiness audit was recorded.",
                {"cleanup": cleanup},
            ) from exc
    return report


@router.get("/api/tasks/{task_id}/execution/readiness")
async def get_execution_readiness_route(task_id: str, request: Request) -> dict[str, Any]:
    """Passive declared readiness. Never provisions or executes in a sandbox."""
    return await _execution_readiness_response(task_id, request, live=False)


@router.post("/api/tasks/{task_id}/execution/readiness")
async def check_execution_readiness_route(task_id: str, request: Request) -> dict[str, Any]:
    """Explicitly provision and verify the selected execution environment."""
    return await _execution_readiness_response(task_id, request, live=True)


@router.post("/api/tasks/{task_id}/sandbox/ensure")
async def ensure_task_sandbox_route(task_id: str, request: Request) -> dict[str, Any]:
    """Provision (or reuse) the task's Docker sandbox and MITM listener (M2)."""
    sf = get_session_factory(request)

    async def _exists(session) -> bool:
        row = await session.get(Engagement, task_id)
        return row is not None

    if not await run_read_tx(sf, _exists):
        raise APIError(404, "task_not_found", "Task not found")
    orch = getattr(request.app.state, "sandbox_orchestrator", None)
    if orch is None or not getattr(orch, "enabled", False):
        raise APIError(503, "sandbox_orchestrator_not_configured", "Sandbox sidecar orchestrator is not configured")
    try:
        info = await orch.ensure_task_sandbox(task_id)
    except Exception as exc:
        code = getattr(exc, "code", None) or type(exc).__name__
        raise APIError(503, "sandbox_provision_failed", f"Sandbox provisioning failed: {code}") from exc

    async def _audit_sandbox_ensure(session):
        await write_audit(
            session,
            action="task.sandbox_ensure",
            actor=getattr(request.state, "user", {}).get("username", "admin"),
            target_type="task",
            target_id=task_id,
            remote_ip=client_ip(request),
            diff={"sidecar_provision_ok": True},
        )

    try:
        await run_write_tx(sf, _audit_sandbox_ensure)
    except Exception:  # noqa: BLE001 - sandbox already provisioned
        import logging

        logging.getLogger(__name__).warning("audit failed for task.sandbox_ensure", exc_info=True)
    return info


@router.post("/api/tasks/{task_id}/sandbox/stop")
async def stop_task_sandbox_route(task_id: str, request: Request) -> dict[str, Any]:
    """Stop the task's sandbox container (keeps volume and container for resume)."""
    sf = get_session_factory(request)

    async def _exists(session) -> bool:
        row = await session.get(Engagement, task_id)
        return row is not None

    if not await run_read_tx(sf, _exists):
        raise APIError(404, "task_not_found", "Task not found")
    orch = getattr(request.app.state, "sandbox_orchestrator", None)
    stopped = False
    if orch is not None and getattr(orch, "enabled", False):
        stopped = await orch.stop_task_sandbox(task_id)
    async def _audit_sandbox_stop(session):
        await write_audit(
            session,
            action="task.sandbox_stop",
            actor=getattr(request.state, "user", {}).get("username", "admin"),
            target_type="task",
            target_id=task_id,
            remote_ip=client_ip(request),
            diff={"stopped": bool(stopped)},
        )

    try:
        await run_write_tx(sf, _audit_sandbox_stop)
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).warning("audit failed for task.sandbox_stop", exc_info=True)
    return {"task_id": task_id, "stopped": bool(stopped)}


@router.post("/api/tasks/{task_id}/start")
async def start_task(
    task_id: str, request: Request, payload: dict | None = Body(default=None)
) -> dict[str, Any]:
    payload = payload if isinstance(payload, dict) else {}
    expected_sv = validate_expected_state_version(payload.get("expected_state_version"))
    sf = get_session_factory(request)
    row = await run_read_tx(sf, lambda session: _require_engagement_row(session, task_id))
    _require_unarchived_lifecycle(row)
    mgr = get_task_manager(request)
    await mgr.start_task(task_id, expected_state_version=expected_sv)
    return await _task_detail_response(request, task_id)


@router.post("/api/tasks/{task_id}/pause")
async def pause_task(
    task_id: str, request: Request, payload: dict | None = Body(default=None)
) -> dict[str, Any]:
    payload = payload if isinstance(payload, dict) else {}
    expected_sv = validate_expected_state_version(payload.get("expected_state_version"))
    sf = get_session_factory(request)
    row = await run_read_tx(sf, lambda session: _require_engagement_row(session, task_id))
    _require_unarchived_lifecycle(row)
    mgr = get_task_manager(request)
    await mgr.pause_task(task_id, expected_state_version=expected_sv)
    return await _task_detail_response(request, task_id)


@router.post("/api/tasks/{task_id}/resume")
async def resume_task(
    task_id: str, request: Request, payload: dict | None = Body(default=None)
) -> dict[str, Any]:
    payload = payload if isinstance(payload, dict) else {}
    expected_sv = validate_expected_state_version(payload.get("expected_state_version"))
    sf = get_session_factory(request)
    row = await run_read_tx(sf, lambda session: _require_engagement_row(session, task_id))
    _require_unarchived_lifecycle(row)
    mgr = get_task_manager(request)
    await mgr.resume_task(
        task_id,
        clear_emergency_stop=bool(payload.get("clear_emergency_stop", False)),
        expected_state_version=expected_sv,
    )
    return await _task_detail_response(request, task_id)


@router.post("/api/tasks/{task_id}/stop")
async def stop_task(
    task_id: str, request: Request, payload: dict | None = Body(default=None)
) -> dict[str, Any]:
    payload = payload if isinstance(payload, dict) else {}
    expected_sv = validate_expected_state_version(payload.get("expected_state_version"))
    sf = get_session_factory(request)
    row = await run_read_tx(sf, lambda session: _require_engagement_row(session, task_id))
    _require_not_historical_stop(row, emergency=False)
    mgr = get_task_manager(request)
    await mgr.stop_task(task_id, expected_state_version=expected_sv)
    return await _task_detail_response(request, task_id)


@router.post("/api/tasks/{task_id}/emergency-stop")
async def emergency_stop_task(
    task_id: str, request: Request, payload: dict | None = Body(default=None)
) -> dict[str, Any]:
    sf = get_session_factory(request)
    row = await run_read_tx(sf, lambda session: _require_engagement_row(session, task_id))
    _require_not_historical_stop(row, emergency=True)
    mgr = get_task_manager(request)
    await mgr.emergency_stop_task(task_id, actor="operator")
    return await _task_detail_response(request, task_id)


@router.post("/api/tasks/{task_id}/complete")
async def complete_task(
    task_id: str, request: Request, payload: dict | None = Body(default=None)
) -> dict[str, Any]:
    mgr = get_task_manager(request)
    await mgr.complete_task_manually(task_id, reason="operator_completed")
    return await _task_detail_response(request, task_id)


@router.post("/api/tasks/{task_id}/reopen")
async def reopen_task(
    task_id: str, request: Request, payload: dict | None = Body(default=None)
) -> dict[str, Any]:
    payload = payload or {}
    sf = get_session_factory(request)
    row = await run_read_tx(sf, lambda s: _require_engagement_row(s, task_id))
    if row.status not in ("completed", "stopped", "interrupted", "failed"):
        raise APIError(
            409,
            "invalid_transition",
            f"Cannot reopen a task in status '{row.status}'",
            {"current_status": row.status},
        )
    mgr = get_task_manager(request)
    await mgr.resume_task(
        task_id,
        clear_emergency_stop=bool(payload.get("clear_emergency_stop", False)),
    )

    hint = payload.get("hint")
    if isinstance(hint, str) and hint.strip():
        clean_hint = hint.strip()[:4000]

        async def _hint_tx(session: AsyncSession) -> None:
            intent = Intent(
                engagement_id=task_id,
                instruction=clean_hint,
                status="queued",
                priority=6,
                max_attempts=2,
                metadata_json={"operator_hint": True},
            )
            session.add(intent)
            await session.flush()
            await record_event(
                session,
                "intent.enqueued",
                engagement_id=task_id,
                payload={
                    "intent_id": intent.id,
                    "task_id": task_id,
                    "priority": 6,
                    "operator_hint": True,
                },
            )
            await write_audit(
                session,
                action="intent.created",
                actor=_actor_for(request),
                target_type="intent",
                target_id=intent.id,
                remote_ip=client_ip(request),
                diff={"source": "task_reopen_hint"},
            )

        await run_write_tx(sf, _hint_tx)
        notify = getattr(mgr, "notify_task", None)
        if callable(notify):
            try:
                notify(task_id)
            except Exception:  # noqa: BLE001 - notification is best-effort wake hint
                logger.debug("notify_task after reopen hint failed", exc_info=True)

    return await _task_detail_response(request, task_id)


@router.post("/api/tasks/{task_id}/archive")
async def archive_task(
    task_id: str, request: Request, payload: dict | None = Body(default=None)
) -> dict[str, Any]:
    sf = get_session_factory(request)
    row = await run_read_tx(sf, lambda s: _require_engagement_row(s, task_id))
    if row.status in _RUNNING_STATUSES:
        mgr = get_task_manager(request)
        await mgr.stop_task(task_id)
    now = datetime.now(timezone.utc)

    async def _tx(session: AsyncSession) -> None:
        await session.execute(
            update(Engagement)
            .where(Engagement.id == task_id)
            .values(archived_at=now, updated_at=now, state_version=Engagement.state_version + 1)
        )
        await write_audit(
            session,
            action="task.archived",
            actor=_actor_for(request),
            target_type="task",
            target_id=task_id,
            remote_ip=client_ip(request),
            diff={"archived": True},
        )

    await run_write_tx(sf, _tx)
    return await _task_detail_response(request, task_id)


@router.post("/api/tasks/{task_id}/unarchive")
async def unarchive_task(
    task_id: str, request: Request, payload: dict | None = Body(default=None)
) -> dict[str, Any]:
    sf = get_session_factory(request)
    await run_read_tx(sf, lambda s: _require_engagement_row(s, task_id))
    now = datetime.now(timezone.utc)

    async def _tx(session: AsyncSession) -> None:
        await session.execute(
            update(Engagement)
            .where(Engagement.id == task_id)
            .values(archived_at=None, updated_at=now, state_version=Engagement.state_version + 1)
        )
        await write_audit(
            session,
            action="task.unarchived",
            actor=_actor_for(request),
            target_type="task",
            target_id=task_id,
            remote_ip=client_ip(request),
            diff={"archived": False},
        )

    await run_write_tx(sf, _tx)
    return await _task_detail_response(request, task_id)


# ---------------------------------------------------------------------------
# Scope, overview, and workers
# ---------------------------------------------------------------------------


@router.get("/api/tasks/{task_id}/scope")
async def get_task_scope(task_id: str, request: Request) -> dict[str, Any]:
    sf = get_session_factory(request)
    row = await run_read_tx(sf, lambda s: _require_engagement_row(s, task_id))
    return {
        "scope": dict(row.scope_json or {}),
        "policy_revision": int(row.policy_revision or 1),
        "state_version": int(row.state_version or 0),
    }


@router.put("/api/tasks/{task_id}/scope")
async def put_task_scope(
    task_id: str,
    request: Request,
    payload: dict | None = Body(default=None),
) -> dict[str, Any]:
    if not isinstance(payload, dict) or "scope" not in payload or not isinstance(payload["scope"], dict):
        raise APIError(400, "invalid_scope", "Body must include scope object")
    expected_sv = validate_expected_state_version(payload.get("expected_state_version"))
    sf = get_session_factory(request)
    mgr = getattr(request.app.state, "task_manager", None)
    engines = getattr(mgr, "engines", None) or {}
    engine = engines.get(task_id) if hasattr(engines, "get") else None
    pc = getattr(engine, "policy_center", None)
    return await apply_task_scope_change(
        sf,
        task_id,
        payload["scope"],
        policy_center=pc,
        expected_state_version=expected_sv,
    )


def _goal_brief(g: Goal) -> dict[str, Any]:
    return {
        "id": g.id,
        "engagement_id": g.engagement_id,
        "parent_id": g.parent_id,
        "title": g.title,
        "description": g.description,
        "status": g.status,
        "completion_criteria": g.completion_criteria,
        "priority": g.priority,
        "position": g.position,
        "proven_at": _iso(g.proven_at),
        "created_at": _iso(g.created_at),
        "updated_at": _iso(g.updated_at),
    }


def _intent_brief(i: Intent) -> dict[str, Any]:
    return {
        "id": i.id,
        "engagement_id": i.engagement_id,
        "goal_id": i.goal_id,
        "instruction": i.instruction,
        "status": i.status,
        "priority": i.priority,
        "worker_id": i.worker_id,
        "created_at": _iso(i.created_at),
        "updated_at": _iso(i.updated_at),
    }


def _plan_brief(p: TaskPlan) -> dict[str, Any]:
    return {
        "id": p.id,
        "engagement_id": p.engagement_id,
        "step_key": p.step_key,
        "position": p.position,
        "title": p.title,
        "status": p.status,
        "depends_on_keys": list(p.depends_on_keys or []),
        "intent_id": p.intent_id,
        "completed_fact_ids": list(p.completed_fact_ids or []),
        "created_at": _iso(p.created_at),
        "updated_at": _iso(p.updated_at),
    }


def _fact_brief(f: Fact) -> dict[str, Any]:
    return {
        "id": f.id,
        "engagement_id": f.engagement_id,
        "statement": f.statement,
        "summary": f.summary,
        "source_intent_id": f.source_intent_id,
        "metadata": f.metadata_json or {},
        "retracted_at": _iso(f.retracted_at),
        "created_at": _iso(f.created_at),
        "updated_at": _iso(f.updated_at),
    }


def _worker_brief(w: WorkerRuntime) -> dict[str, Any]:
    return {
        "engagement_id": w.engagement_id,
        "task_id": w.engagement_id,
        "worker_id": w.worker_id,
        "incarnation_id": w.incarnation_id,
        "status": w.status,
        "current_intent_id": w.current_intent_id,
        "completed_count": int(w.completed_count or 0),
        "error": w.error,
        "last_heartbeat_at": _iso(w.last_heartbeat_at),
        "updated_at": _iso(w.updated_at),
    }


@router.get("/api/tasks/{task_id}/overview")
async def get_task_overview(task_id: str, request: Request) -> dict[str, Any]:
    sf = get_session_factory(request)
    allow_local = bool(getattr(request.app.state, "allow_local_executor", False))

    async def _read(session: AsyncSession) -> dict[str, Any]:
        row = await _require_engagement_row(session, task_id)
        cov_full = dict(await coverage(session, task_id))
        mapped_cov = _map_coverage(cov_full)
        merged_cov = {**cov_full, **mapped_cov}

        goals = [
            _goal_brief(g)
            for g in (
                await session.execute(
                    select(Goal).where(Goal.engagement_id == task_id).order_by(Goal.position.asc(), Goal.created_at.asc())
                )
            ).scalars().all()
        ]
        active_intents = [
            _intent_brief(i)
            for i in (
                await session.execute(
                    select(Intent)
                    .where(Intent.engagement_id == task_id, Intent.status.in_(("queued", "running")))
                    .order_by(Intent.priority.desc(), Intent.created_at.asc())
                    .limit(20)
                )
            ).scalars().all()
        ]
        plans = [
            _plan_brief(p)
            for p in (
                await session.execute(
                    select(TaskPlan).where(TaskPlan.engagement_id == task_id).order_by(TaskPlan.position.asc())
                )
            ).scalars().all()
        ]
        facts = [
            _fact_brief(f)
            for f in (
                await session.execute(
                    select(Fact)
                    .where(Fact.engagement_id == task_id, Fact.retracted_at.is_(None))
                    .order_by(Fact.created_at.desc(), Fact.id.desc())
                    .limit(20)
                )
            ).scalars().all()
        ]
        queue_counts = {"queued": 0, "running": 0, "interrupted": 0, "failed": 0, "completed": 0}
        q_rows = (
            await session.execute(
                select(Intent.status, func.count())
                .where(Intent.engagement_id == task_id)
                .group_by(Intent.status)
            )
        ).all()
        for st, cnt in q_rows:
            if st in queue_counts:
                queue_counts[st] = int(cnt or 0)

        worker_rows = list(
            (
                await session.execute(
                    select(WorkerRuntime)
                    .where(WorkerRuntime.engagement_id == task_id)
                    .order_by(WorkerRuntime.worker_id.asc())
                )
            ).scalars().all()
        )
        workers = [_worker_brief(w) for w in worker_rows]

        now = datetime.now(timezone.utc)
        elapsed_s = assessment_elapsed_s(row, now)

        return {
            "coverage": merged_cov,
            "goals": goals,
            "active_intents": active_intents,
            "task_plans": plans,
            "plan": plans,
            "facts": facts,
            "recent_facts": facts,
            "budget": {
                "tokens_used": int(row.tokens_used or 0),
                "token_budget": row.token_budget,
                "cost_usd": row.cost_usd,
                "cost_budget_usd": row.cost_budget_usd,
                "elapsed_s": elapsed_s,
            },
            "sandbox": _sandbox_dict(row, allow_local, getattr(request.app.state, "sandbox_orchestrator", None)),
            "queue_counts": queue_counts,
            "queue": dict(queue_counts),
            "workers": workers,
            "worker_allocation": await compute_worker_allocation(
                session, row, task_manager=getattr(request.app.state, "task_manager", None), db_workers=worker_rows
            ),
            "emergency_stop": bool(row.policy_stopped),
            "policy_revision": int(row.policy_revision or 1),
            "state_version": int(row.state_version or 0),
        }

    return await run_read_tx(sf, _read)


@router.get("/api/tasks/{task_id}/workers")
async def get_task_workers(task_id: str, request: Request) -> dict[str, Any]:
    sf = get_session_factory(request)
    workers = await run_read_tx(
        sf,
        lambda s: _read_workers_list(s, task_id),
    )
    by_id: dict[str, dict[str, Any]] = {w["worker_id"]: w for w in workers}

    mgr = getattr(request.app.state, "task_manager", None)
    engines = getattr(mgr, "engines", None) or {}
    engine = engines.get(task_id) if hasattr(engines, "get") else None
    live_states = getattr(engine, "worker_states", None) if engine is not None else None
    if isinstance(live_states, dict):
        for wid, st in live_states.items():
            wid_s = str(wid)
            base = by_id.get(wid_s, {"engagement_id": task_id, "task_id": task_id, "worker_id": wid_s})
            if isinstance(st, dict):
                base.update(st)
            else:
                base["status"] = str(st)
            by_id[wid_s] = base

    items = [by_id[k] for k in sorted(by_id)]
    return {"items": items, "total": len(items)}


async def _read_workers_list(session: AsyncSession, task_id: str) -> list[dict[str, Any]]:
    await _require_engagement_row(session, task_id)
    rows = (
        await session.execute(
            select(WorkerRuntime)
            .where(WorkerRuntime.engagement_id == task_id)
            .order_by(WorkerRuntime.worker_id.asc())
        )
    ).scalars().all()
    return [_worker_brief(w) for w in rows]
