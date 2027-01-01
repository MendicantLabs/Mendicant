"""Exploration graph, goals, plans, intents, facts, and traces REST routes."""

from __future__ import annotations

import asyncio
import inspect
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.api.deps import (
    get_session_factory,
    paginated_envelope,
    pagination_params,
    write_audit,
)
from mendicant.api.errors import APIError
from mendicant.api.schemas.graphs import (
    FactCreate,
    GoalCreate,
    GoalPatch,
    GoalProve,
    IntentCreate,
    PlanPatch,
    ReasonBody,
)
from mendicant.db.models import (
    AssetNode,
    Engagement,
    Evidence,
    EngagementAsset,
    ExplorationEdge,
    Fact,
    FindingEvidence,
    Goal,
    Intent,
    IntentAsset,
    TaskPlan,
    ToolExecution,
    WorkerRuntime,
    WorkerStep,
    Finding,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.claim import requeue_intent_as_new
from mendicant.events.outbox import record_event
from mendicant.graphs.exploration import (
    anchor_exploration,
    asset_graph,
    coverage,
    create_fact,
    exploration_graph,
    link_lineage,
    retract_fact,
    search_facts_fts,
    search_traces_fts,
)
from mendicant.db.graph import GraphScopeError, GraphValidationError
from mendicant.security.redaction import redact_data

router = APIRouter()


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _escape_like(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def _require_task(session: AsyncSession, task_id: str) -> Engagement:
    task = await session.get(Engagement, task_id)
    if task is None:
        raise APIError(404, "task_not_found", "Task not found")
    return task


async def _require_mutable_task(session: AsyncSession, task_id: str | None) -> Engagement:
    if not task_id:
        raise APIError(409, "task_read_only", "Historical graph records are read-only")
    task = await _require_task(session, task_id)
    if task.archived_at is not None or task.status not in {"draft", "starting", "running", "paused", "interrupted"}:
        raise APIError(409, "task_read_only", "Graph mutations are unavailable for this assessment lifecycle")
    return task


async def _require_task_assets(session: AsyncSession, task_id: str, asset_ids: list[str] | None) -> list[str]:
    unique_ids = list(dict.fromkeys(asset_ids or []))
    if not unique_ids:
        return []
    memberships = dict(
        (
            await session.execute(
                select(EngagementAsset.asset_node_id, EngagementAsset.in_scope).where(
                    EngagementAsset.engagement_id == task_id,
                    EngagementAsset.asset_node_id.in_(unique_ids),
                )
            )
        ).all()
    )
    missing = [asset_id for asset_id in unique_ids if asset_id not in memberships]
    if missing:
        raise APIError(404, "asset_not_in_task", "One or more assets are not attached to this assessment")
    excluded = [asset_id for asset_id in unique_ids if not memberships[asset_id]]
    if excluded:
        raise APIError(409, "asset_out_of_scope", "One or more assets are out of scope for this assessment")
    return unique_ids


def _goal_dict(g: Goal) -> dict[str, Any]:
    return {
        "id": g.id,
        "engagement_id": g.engagement_id,
        "task_id": g.engagement_id,
        "parent_id": g.parent_id,
        "title": g.title,
        "description": g.description,
        "status": g.status,
        "completion_criteria": g.completion_criteria,
        "priority": g.priority,
        "position": g.position,
        "proven_at": _iso(g.proven_at),
        "proven_by": g.proven_by,
        "created_at": _iso(g.created_at),
        "updated_at": _iso(g.updated_at),
    }


def _intent_dict(i: Intent) -> dict[str, Any]:
    return {
        "id": i.id,
        "engagement_id": i.engagement_id,
        "task_id": i.engagement_id,
        "goal_id": i.goal_id,
        "instruction": i.instruction,
        "status": i.status,
        "priority": i.priority,
        "worker_id": i.worker_id,
        "attempts": i.attempts,
        "max_attempts": i.max_attempts,
        "skill_tags": i.skill_tags,
        "allowed_mcp_categories": i.allowed_mcp_categories,
        "allowed_mcp_categories_list": i.allowed_mcp_categories,
        "started_at": _iso(i.started_at),
        "finished_at": _iso(i.finished_at),
        "heartbeat_at": _iso(i.heartbeat_at),
        "lease_expires_at": _iso(i.lease_expires_at),
        "error": i.error,
        "completed_summary": i.completed_summary,
        "state_version": i.state_version,
        "correlation_id": i.correlation_id,
        "metadata": i.metadata_json,
        "plan_step_key": i.plan_step_key,
        "created_at": _iso(i.created_at),
        "updated_at": _iso(i.updated_at),
    }


def _fact_dict(f: Fact) -> dict[str, Any]:
    return {
        "id": f.id,
        "engagement_id": f.engagement_id,
        "statement": f.statement,
        "summary": f.summary,
        "source_intent_id": f.source_intent_id,
        "provenance": f.provenance,
        "importance": f.importance,
        "retracted_at": _iso(f.retracted_at),
        "retracted_by": f.retracted_by,
        "metadata": f.metadata_json,
        "created_at": _iso(f.created_at),
    }


def _evidence_link_dict(e: Evidence) -> dict[str, Any]:
    """Return evidence provenance without adding a new raw-content surface."""
    return {
        "id": e.id,
        "tool_name": e.tool_name,
        "source": e.source,
        "acquired_at": _iso(e.acquired_at),
        "sha256": e.sha256,
        "artifact_id": e.artifact_id,
        "traffic_interaction_id": e.traffic_interaction_id,
        "contains_sensitive": bool(e.contains_sensitive),
        "created_at": _iso(e.created_at),
        "download_url": f"/api/evidence/{e.id}/raw",
        "artifact_download_url": f"/api/artifacts/{e.artifact_id}/raw" if e.artifact_id else None,
    }


def _step_dict(s: WorkerStep) -> dict[str, Any]:
    return {
        "id": s.id,
        "engagement_id": s.engagement_id,
        "intent_id": s.intent_id,
        "session_id": s.session_id,
        "run_id": s.run_id,
        "step_index": s.step_index,
        "kind": s.kind,
        "tool_name": s.tool_name,
        "summary": s.summary,
        "artifact_id": s.artifact_id,
        "args_digest": s.args_digest,
        "duration_ms": s.duration_ms,
        "worker_id": s.worker_id,
        "metadata": s.metadata_json,
        "created_at": _iso(s.created_at),
    }


def _notify_task_manager(request: Request, task_id: str | None) -> None:
    if not task_id:
        return
    tm = getattr(request.app.state, "task_manager", None)
    if tm is None or not hasattr(tm, "notify_task"):
        return
    try:
        result = tm.notify_task(task_id)
        if inspect.isawaitable(result):
            asyncio.create_task(result)
    except Exception:
        pass


def _map_graph_error(exc: Exception) -> APIError:
    if isinstance(exc, GraphScopeError):
        return APIError(409, "cross_engagement", str(exc))
    if isinstance(exc, GraphValidationError):
        return APIError(404, "not_found", str(exc))
    return APIError(400, "invalid_request", str(exc))


@router.get("/api/tasks/{task_id}/graph/exploration")
async def get_exploration_graph(
    task_id: str,
    root_type: str | None = None,
    root_id: str | None = None,
    max_depth: int = 24,
    limit: int = 2000,
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    async def _q(session: AsyncSession):
        await _require_task(session, task_id)
        try:
            result = await exploration_graph(
                session, task_id, root_type=root_type, root_id=root_id,
                max_depth=max_depth, limit=max(1, min(limit, 2000)),
            )
            return redact_data(result)
        except (GraphScopeError, GraphValidationError) as exc:
            raise _map_graph_error(exc) from exc

    return await run_read_tx(session_factory, _q)


@router.get("/api/tasks/{task_id}/graph/assets")
async def get_asset_graph(task_id: str, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    async def _q(session: AsyncSession):
        await _require_task(session, task_id)
        return await asset_graph(session, task_id)

    return await run_read_tx(session_factory, _q)


@router.get("/api/tasks/{task_id}/coverage")
async def get_coverage(task_id: str, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    async def _q(session: AsyncSession):
        await _require_task(session, task_id)
        return await coverage(session, task_id)

    return await run_read_tx(session_factory, _q)


@router.get("/api/tasks/{task_id}/goals")
async def list_goals(
    task_id: str,
    page: tuple[int, int] = Depends(pagination_params),
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    limit, offset = page

    async def _q(session: AsyncSession):
        await _require_task(session, task_id)
        conds = [Goal.engagement_id == task_id]
        total = (await session.execute(select(func.count()).select_from(Goal).where(*conds))).scalar_one()
        rows = (
            await session.execute(
                select(Goal).where(*conds).order_by(Goal.position.asc(), Goal.priority.desc(), Goal.created_at.asc()).limit(limit).offset(offset)
            )
        ).scalars().all()
        return [_goal_dict(g) for g in rows], int(total)

    items, total = await run_read_tx(session_factory, _q)
    return paginated_envelope(items, total, limit, offset)


@router.post("/api/tasks/{task_id}/goals")
async def create_goal(task_id: str, body: GoalCreate, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    async def _tx(session: AsyncSession):
        await _require_mutable_task(session, task_id)
        title = body.title.strip()
        if not title:
            raise APIError(400, "invalid_goal", "Goal title must not be empty")
        if body.parent_id:
            parent = await session.get(Goal, body.parent_id)
            if parent is None or parent.engagement_id != task_id:
                raise APIError(404, "parent_goal_not_found", "Parent goal not found in task")
            depth = 1
            cur = parent
            seen = {parent.id}
            while cur.parent_id:
                nxt = await session.get(Goal, cur.parent_id)
                if nxt is None or nxt.id in seen:
                    break
                seen.add(nxt.id)
                depth += 1
                cur = nxt
            if depth + 1 > 2:
                raise APIError(400, "goal_depth_exceeded", "Maximum goal depth is 2")
        goal = Goal(
            engagement_id=task_id,
            parent_id=body.parent_id,
            title=title,
            description=body.description,
            status="active",
            completion_criteria=body.completion_criteria if body.completion_criteria is not None else {},
            priority=body.priority,
            position=body.position,
        )
        session.add(goal)
        await session.flush()
        if body.parent_id:
            await link_lineage(session, task_id, "goal", body.parent_id, "goal", goal.id, "spawns")
        await record_event(
            session, "goal.created", engagement_id=task_id,
            payload={"goal_id": goal.id, "task_id": task_id, "parent_id": body.parent_id},
        )
        await write_audit(session, action="goal.created", target_type="goal", target_id=goal.id, diff={"title": title})
        await session.refresh(goal)
        return _goal_dict(goal)

    return await run_write_tx(session_factory, _tx)


@router.get("/api/goals/{goal_id}")
async def get_goal(goal_id: str, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    async def _q(session: AsyncSession):
        goal = await session.get(Goal, goal_id)
        if goal is None:
            raise APIError(404, "goal_not_found", "Goal not found")
        return _goal_dict(goal)

    return await run_read_tx(session_factory, _q)


@router.patch("/api/goals/{goal_id}")
async def patch_goal(goal_id: str, body: GoalPatch, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    changes = body.model_dump(exclude_unset=True)
    retract_open = changes.pop("retract_open_intents", False)

    async def _tx(session: AsyncSession):
        goal = await session.get(Goal, goal_id)
        if goal is None:
            raise APIError(404, "goal_not_found", "Goal not found")
        await _require_mutable_task(session, goal.engagement_id)
        diff = {}
        for key in ("title", "description", "completion_criteria", "status"):
            if key in changes and changes[key] is not None:
                value = changes[key].strip() if key == "title" and isinstance(changes[key], str) else changes[key]
                if key == "title" and not value:
                    raise APIError(400, "invalid_goal", "Title must not be empty")
                diff[key] = {"old": getattr(goal, key), "new": value}
                setattr(goal, key, value)
        if goal.status == "proven" and goal.proven_at is None:
            goal.proven_at = datetime.now(timezone.utc)
            goal.proven_by = goal.proven_by or {"via": "operator_patch"}
        retracted_intents = 0
        if retract_open or (goal.status == "retracted" and changes.get("status") == "retracted"):
            res = await session.execute(
                update(Intent)
                .where(Intent.goal_id == goal.id, Intent.status.in_(("queued", "running")))
                .values(status="retracted", finished_at=datetime.now(timezone.utc), error="goal retracted")
            )
            retracted_intents = int(res.rowcount or 0)
        await session.flush()
        await record_event(
            session, "goal.updated", engagement_id=goal.engagement_id,
            payload={"goal_id": goal.id, "changes": diff, "retracted_intents": retracted_intents},
        )
        await write_audit(session, action="goal.updated", target_type="goal", target_id=goal.id, diff={"changes": list(diff), "status": goal.status})
        await session.refresh(goal)
        return _goal_dict(goal)

    return await run_write_tx(session_factory, _tx)


@router.post("/api/goals/{goal_id}/prove")
async def prove_goal(goal_id: str, body: GoalProve, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    if not body.evidence_ids:
        raise APIError(400, "evidence_required", "Proving a goal requires non-empty evidence_ids")

    async def _tx(session: AsyncSession):
        goal = await session.get(Goal, goal_id)
        if goal is None:
            raise APIError(404, "goal_not_found", "Goal not found")
        await _require_mutable_task(session, goal.engagement_id)
        ev_rows = list((await session.execute(select(Evidence).where(Evidence.id.in_(body.evidence_ids)))).scalars().all())
        if len(ev_rows) != len(set(body.evidence_ids)):
            raise APIError(404, "evidence_not_found", "One or more evidence records not found")
        if any(ev.engagement_id != goal.engagement_id for ev in ev_rows):
            raise APIError(409, "wrong_engagement", "Evidence belongs to another engagement")
        finding_ids = list(dict.fromkeys(body.finding_ids or []))
        if finding_ids:
            f_rows = list((await session.execute(select(Finding).where(Finding.id.in_(finding_ids)))).scalars().all())
            if len(f_rows) != len(finding_ids):
                raise APIError(404, "finding_not_found", "One or more findings not found")
            if any(f.engagement_id != goal.engagement_id for f in f_rows):
                raise APIError(409, "wrong_engagement", "Finding belongs to another engagement")
        goal.status = "proven"
        goal.proven_at = datetime.now(timezone.utc)
        goal.proven_by = {"evidence_ids": list(dict.fromkeys(body.evidence_ids)), "finding_ids": finding_ids}
        await session.flush()
        await record_event(
            session, "goal.proven", engagement_id=goal.engagement_id,
            payload={"goal_id": goal.id, "evidence_ids": goal.proven_by["evidence_ids"]},
        )
        await write_audit(session, action="goal.proven", target_type="goal", target_id=goal.id, diff=goal.proven_by)
        await session.refresh(goal)
        return _goal_dict(goal)

    return await run_write_tx(session_factory, _tx)


@router.get("/api/tasks/{task_id}/plan")
async def get_plan(task_id: str, session_factory=Depends(get_session_factory)) -> list[dict[str, Any]]:
    async def _q(session: AsyncSession):
        await _require_task(session, task_id)
        rows = (
            await session.execute(
                select(TaskPlan).where(TaskPlan.engagement_id == task_id).order_by(TaskPlan.position.asc())
            )
        ).scalars().all()
        return [
            {
                "id": p.id, "engagement_id": p.engagement_id, "step_key": p.step_key,
                "position": p.position, "title": p.title, "status": p.status,
                "depends_on_keys": p.depends_on_keys, "intent_id": p.intent_id,
                "completed_fact_ids": p.completed_fact_ids,
            }
            for p in rows
        ]

    return await run_read_tx(session_factory, _q)


@router.patch("/api/tasks/{task_id}/plan/{step_key}")
async def patch_plan_step(
    task_id: str, step_key: str, body: PlanPatch, session_factory=Depends(get_session_factory)
) -> dict[str, Any]:
    changes = body.model_dump(exclude_unset=True)

    async def _tx(session: AsyncSession):
        await _require_mutable_task(session, task_id)
        row = (
            await session.execute(
                select(TaskPlan).where(TaskPlan.engagement_id == task_id, TaskPlan.step_key == step_key)
            )
        ).scalar_one_or_none()
        if row is None:
            raise APIError(404, "plan_step_not_found", "Plan step not found")
        diff = {}
        for key in ("status", "position", "title", "depends_on_keys"):
            if key in changes and changes[key] is not None:
                diff[key] = {"old": getattr(row, key), "new": changes[key]}
                setattr(row, key, changes[key])
        await session.flush()
        await record_event(
            session, "plan.updated", engagement_id=task_id,
            payload={"task_id": task_id, "step_key": step_key, "changes": list(diff)},
        )
        await write_audit(session, action="plan.updated", target_type="task_plan", target_id=row.id, diff={"step_key": step_key, "changes": diff})
        return {
            "id": row.id, "engagement_id": row.engagement_id, "step_key": row.step_key,
            "position": row.position, "title": row.title, "status": row.status,
            "depends_on_keys": row.depends_on_keys, "intent_id": row.intent_id,
            "completed_fact_ids": row.completed_fact_ids,
        }

    return await run_write_tx(session_factory, _tx)


@router.get("/api/tasks/{task_id}/intents")
async def list_intents(
    task_id: str,
    status: str | None = None,
    goal_id: str | None = None,
    q: str | None = None,
    page: tuple[int, int] = Depends(pagination_params),
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    limit, offset = page

    async def _q(session: AsyncSession):
        await _require_task(session, task_id)
        conds = [Intent.engagement_id == task_id]
        if status:
            statuses = [s.strip() for s in status.split(",") if s.strip()]
            conds.append(Intent.status == statuses[0] if len(statuses) == 1 else Intent.status.in_(statuses))
        if goal_id:
            conds.append(Intent.goal_id == goal_id)
        if q:
            conds.append(Intent.instruction.ilike(f"%{_escape_like(q)}%", escape="\\"))
        total = (await session.execute(select(func.count()).select_from(Intent).where(*conds))).scalar_one()
        rows = (
            await session.execute(
                select(Intent).where(*conds).order_by(Intent.priority.desc(), Intent.created_at.asc()).limit(limit).offset(offset)
            )
        ).scalars().all()
        return [_intent_dict(i) for i in rows], int(total)

    items, total = await run_read_tx(session_factory, _q)
    return paginated_envelope(items, total, limit, offset)


@router.post("/api/tasks/{task_id}/intents")
async def create_intent(
    task_id: str, body: IntentCreate, request: Request, session_factory=Depends(get_session_factory)
) -> dict[str, Any]:
    instruction = body.instruction.strip()
    if not instruction:
        raise APIError(400, "invalid_intent", "Instruction must not be empty")
    high_cats = {"exploitation", "exploit", "bruteforce", "dos", "high_impact", "password-auditing"}
    max_attempts = 1 if high_cats.intersection(body.allowed_mcp_categories or []) else 2

    async def _tx(session: AsyncSession):
        await _require_mutable_task(session, task_id)
        asset_ids = await _require_task_assets(session, task_id, body.asset_ids)
        if body.goal_id:
            goal = await session.get(Goal, body.goal_id)
            if goal is None or goal.engagement_id != task_id:
                raise APIError(404, "goal_not_found", "Goal not found in this task")
        intent = Intent(
            engagement_id=task_id,
            goal_id=body.goal_id,
            instruction=instruction,
            status="queued",
            priority=body.priority,
            max_attempts=max_attempts,
            skill_tags=list(body.skill_tags or []),
            allowed_mcp_categories=list(body.allowed_mcp_categories or []),
            metadata_json={},
        )
        session.add(intent)
        await session.flush()
        try:
            if asset_ids:
                await anchor_exploration(session, "intent", intent.id, asset_ids, task_id)
            if body.goal_id:
                await link_lineage(session, task_id, "goal", body.goal_id, "intent", intent.id, "spawns")
        except (GraphScopeError, GraphValidationError) as exc:
            raise _map_graph_error(exc) from exc
        await record_event(
            session, "intent.enqueued", engagement_id=task_id,
            payload={"intent_id": intent.id, "task_id": task_id, "priority": intent.priority},
        )
        await write_audit(session, action="intent.created", target_type="intent", target_id=intent.id, diff={"instruction": instruction[:200]})
        return _intent_dict(intent)

    result = await run_write_tx(session_factory, _tx)
    _notify_task_manager(request, task_id)
    return result


@router.get("/api/intents/{intent_id}")
async def get_intent(intent_id: str, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    async def _q(session: AsyncSession):
        intent = await session.get(Intent, intent_id)
        if intent is None:
            raise APIError(404, "intent_not_found", "Intent not found")
        engagement_id = intent.engagement_id
        asset_rows = (
            await session.execute(
                select(AssetNode, EngagementAsset)
                .join(IntentAsset, IntentAsset.asset_node_id == AssetNode.id)
                .join(
                    EngagementAsset,
                    and_(
                        EngagementAsset.asset_node_id == AssetNode.id,
                        EngagementAsset.engagement_id == engagement_id,
                    ),
                )
                .where(IntentAsset.intent_id == intent_id)
                .order_by(AssetNode.node_type.asc(), AssetNode.value.asc(), AssetNode.id.asc())
            )
        ).all()
        steps = (
            await session.execute(
                select(WorkerStep)
                .where(WorkerStep.intent_id == intent_id, WorkerStep.engagement_id == engagement_id)
                .order_by(WorkerStep.step_index.asc(), WorkerStep.id.asc())
            )
        ).scalars().all()
        findings = list(
            (
                await session.execute(
                    select(Finding)
                    .where(
                        Finding.engagement_id == engagement_id,
                        or_(
                            Finding.intent_id == intent_id,
                            Finding.id.in_(
                                select(ExplorationEdge.dst_id).where(
                                    ExplorationEdge.engagement_id == engagement_id,
                                    ExplorationEdge.src_type == "intent",
                                    ExplorationEdge.src_id == intent_id,
                                    ExplorationEdge.dst_type == "finding",
                                )
                            ),
                        ),
                    )
                    .order_by(Finding.created_at.asc(), Finding.id.asc())
                )
            ).scalars().all()
        )
        worker = None
        if intent.worker_id and engagement_id:
            wr = (
                await session.execute(
                    select(WorkerRuntime).where(
                        WorkerRuntime.engagement_id == engagement_id,
                        WorkerRuntime.worker_id == intent.worker_id,
                    )
                )
            ).scalar_one_or_none()
            if wr:
                worker = {
                    "worker_id": wr.worker_id,
                    "status": wr.status,
                    "last_heartbeat_at": _iso(wr.last_heartbeat_at),
                    "completed_count": wr.completed_count,
                }
        finding_ids = [finding.id for finding in findings]
        evidence_conditions = [Evidence.intent_id == intent_id]
        if finding_ids:
            evidence_conditions.extend([
                Evidence.finding_id.in_(finding_ids),
                Evidence.id.in_(
                    select(FindingEvidence.evidence_id).where(FindingEvidence.finding_id.in_(finding_ids))
                ),
            ])
        evidence_rows = list(
            (
                await session.execute(
                    select(Evidence)
                    .where(Evidence.engagement_id == engagement_id, or_(*evidence_conditions))
                    .order_by(Evidence.created_at.asc(), Evidence.id.asc())
                )
            ).scalars().all()
        )
        facts = list(
            (
                await session.execute(
                    select(Fact)
                    .where(Fact.source_intent_id == intent_id, Fact.engagement_id == engagement_id)
                    .order_by(Fact.created_at.asc(), Fact.id.asc())
                )
            ).scalars().all()
        )
        goal = await session.get(Goal, intent.goal_id) if intent.goal_id else None
        if goal is not None and goal.engagement_id != engagement_id:
            goal = None
        data = _intent_dict(intent)
        data.update(
            {
                "goal": {"id": goal.id, "title": goal.title, "status": goal.status} if goal else None,
                "assets": [
                    {
                        "id": asset.id,
                        "node_type": asset.node_type,
                        "value": asset.value,
                        "in_scope": bool(membership.in_scope),
                        "membership_source": membership.source,
                    }
                    for asset, membership in asset_rows
                ],
                "steps": await _activity_rows(session, engagement_id, steps),
                "findings": [
                    {
                        "id": f.id,
                        "title": f.title,
                        "status": f.status,
                        "severity": f.severity,
                        "verified_at": _iso(f.verified_at),
                        "retracted_at": _iso(f.retracted_at),
                        "created_at": _iso(f.created_at),
                    }
                    for f in findings
                ],
                "evidence": [_evidence_link_dict(e) for e in evidence_rows],
                "evidence_ids": [e.id for e in evidence_rows],
                "facts": [
                    {
                        "id": f.id,
                        "statement": f.statement,
                        "summary": f.summary,
                        "provenance": f.provenance,
                        "created_at": _iso(f.created_at),
                        "retracted_at": _iso(f.retracted_at),
                    }
                    for f in facts
                ],
                "worker": worker,
                "links": {
                    "traces": f"/api/tasks/{engagement_id}/traces?intent_id={intent_id}" if engagement_id else None,
                    "agent_activity": (
                        f"/api/tasks/{engagement_id}/traces?intent_id={intent_id}&worker_id={intent.worker_id}"
                        if engagement_id and intent.worker_id else None
                    ),
                },
            }
        )
        return redact_data(data)

    return await run_read_tx(session_factory, _q)


@router.post("/api/intents/{intent_id}/requeue-as-new")
async def requeue_intent(intent_id: str, request: Request, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    async def _tx(session: AsyncSession):
        old = await session.get(Intent, intent_id)
        if old is None:
            raise APIError(404, "intent_not_found", "Intent not found")
        task = await _require_mutable_task(session, old.engagement_id)
        if old.status not in {"failed", "interrupted"}:
            raise APIError(
                409,
                "intent_not_requeueable",
                "Only failed or interrupted intents can be re-queued as new.",
            )
        eid = task.id
        old_asset_ids = list(
            (
                await session.execute(
                    select(IntentAsset.asset_node_id).where(IntentAsset.intent_id == old.id)
                )
            ).scalars().all()
        )
        await _require_task_assets(session, eid, old_asset_ids)
        try:
            new = await requeue_intent_as_new(session, intent_id)
        except Exception as exc:
            raise _map_graph_error(exc) from exc
        await write_audit(
            session,
            action="intent.requeued_as_new",
            target_type="intent",
            target_id=new.id,
            diff={"old_intent_id": old.id, "new_intent_id": new.id, "task_id": eid},
        )
        return _intent_dict(new), old.engagement_id

    result, task_id = await run_write_tx(session_factory, _tx)
    _notify_task_manager(request, task_id)
    return result


@router.get("/api/tasks/{task_id}/facts")
async def list_facts(
    task_id: str,
    include_retracted: bool = False,
    q: str | None = None,
    page: tuple[int, int] = Depends(pagination_params),
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    limit, offset = page

    async def _q(session: AsyncSession):
        await _require_task(session, task_id)
        if q and q.strip():
            found = await search_facts_fts(session, task_id, q, limit=500, include_retracted=include_retracted)
            if not include_retracted:
                found = [f for f in found if f.retracted_at is None]
            total = len(found)
            return [_fact_dict(f) for f in found[offset : offset + limit]], total
        conds = [Fact.engagement_id == task_id]
        if not include_retracted:
            conds.append(Fact.retracted_at.is_(None))
        total = (await session.execute(select(func.count()).select_from(Fact).where(*conds))).scalar_one()
        rows = (
            await session.execute(select(Fact).where(*conds).order_by(Fact.created_at.desc(), Fact.id.asc()).limit(limit).offset(offset))
        ).scalars().all()
        return [_fact_dict(f) for f in rows], int(total)

    items, total = await run_read_tx(session_factory, _q)
    return paginated_envelope(items, total, limit, offset)


@router.post("/api/tasks/{task_id}/facts")
async def create_fact_route(task_id: str, body: FactCreate, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    async def _tx(session: AsyncSession):
        await _require_mutable_task(session, task_id)
        asset_ids = await _require_task_assets(session, task_id, body.asset_ids)
        try:
            fact = await create_fact(
                session,
                engagement_id=task_id,
                statement=body.statement,
                summary=body.summary,
                asset_ids=asset_ids,
                source_intent_id=body.source_intent_id,
                provenance="operator",
                actor="admin",
            )
        except ValueError as exc:
            raise _map_graph_error(exc) from exc
        await write_audit(session, action="fact.created", target_type="fact", target_id=fact.id, diff={"statement": fact.statement[:200]})
        return _fact_dict(fact)

    return await run_write_tx(session_factory, _tx)


@router.post("/api/facts/{fact_id}/retract")
async def retract_fact_route(fact_id: str, body: ReasonBody, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    reason = (body.reason or "").strip()
    if not reason:
        raise APIError(400, "reason_required", "Retraction reason is required")

    async def _tx(session: AsyncSession):
        fact = await session.get(Fact, fact_id)
        if fact is None:
            raise APIError(404, "fact_not_found", "Fact not found")
        await _require_mutable_task(session, fact.engagement_id)
        try:
            updated = await retract_fact(session, fact_id, reason=reason, actor="admin")
        except GraphValidationError as exc:
            raise _map_graph_error(exc) from exc
        await write_audit(session, action="fact.retracted", target_type="fact", target_id=fact_id, diff={"reason": reason})
        return _fact_dict(updated)

    return await run_write_tx(session_factory, _tx)


async def _activity_rows(session: AsyncSession, task_id: str | None, rows) -> list[dict[str, Any]]:
    """Attach only recorded outcomes, restricted to this assessment."""
    items = [_step_dict(row) for row in rows]
    ids = {
        value for item in items if isinstance(item["metadata"], dict)
        and isinstance(value := item["metadata"].get("tool_execution_id"), str)
    }
    if ids:
        results = (await session.execute(
            select(ToolExecution)
            .where(ToolExecution.engagement_id == task_id, ToolExecution.id.in_(ids))
        )).scalars().all()
        by_id = {result.id: result for result in results}
        source_ids = {result.source_tool_execution_id for result in results if result.source_tool_execution_id}
        sources = {}
        if source_ids:
            sources = {
                row.id: row
                for row in (
                    await session.execute(
                        select(ToolExecution).where(
                            ToolExecution.engagement_id == task_id,
                            ToolExecution.id.in_(source_ids),
                        )
                    )
                ).scalars()
            }
        for item in items:
            meta = item["metadata"]
            ref = meta.get("tool_execution_id") if isinstance(meta, dict) else None
            result = by_id.get(ref) if isinstance(ref, str) else None
            if result is not None:
                source = sources.get(result.source_tool_execution_id)
                item["outcome"] = "scope denied" if result.blocked_by_scope else result.exit_status
                item["exit_status"] = result.exit_status
                item["exit_code"] = result.exit_code
                item["timed_out"] = bool(result.timed_out)
                item["blocked_by_scope"] = bool(result.blocked_by_scope)
                item["diagnostics"] = result.diagnostics_json or {}
                item["retrieval_status"] = result.retrieval_status
                item["source_tool_execution_id"] = source.id if source is not None else None
                item["source_exit_status"] = source.exit_status if source is not None else None
                item["source_exit_code"] = source.exit_code if source is not None else None
                item["source_timed_out"] = bool(source.timed_out) if source is not None else None
                item["source_blocked_by_scope"] = bool(source.blocked_by_scope) if source is not None else None
                if item["duration_ms"] is None:
                    item["duration_ms"] = result.duration_ms
    return items


@router.get("/api/tasks/{task_id}/traces")
async def list_traces(
    task_id: str,
    intent_id: str | None = None,
    kind: str | None = None,
    worker_id: str | None = None,
    page: tuple[int, int] = Depends(pagination_params),
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    limit, offset = page

    async def _q(session: AsyncSession):
        await _require_task(session, task_id)
        conds = [WorkerStep.engagement_id == task_id]
        if intent_id:
            conds.append(WorkerStep.intent_id == intent_id)
        if kind:
            conds.append(WorkerStep.kind == kind)
        if worker_id:
            conds.append(WorkerStep.worker_id == worker_id)
        total = (await session.execute(select(func.count()).select_from(WorkerStep).where(*conds))).scalar_one()
        rows = (
            await session.execute(
                select(WorkerStep).where(*conds)
                .order_by(WorkerStep.created_at.desc(), WorkerStep.id.desc())
                .limit(limit).offset(offset)
            )
        ).scalars().all()
        return await _activity_rows(session, task_id, rows), int(total)

    items, total = await run_read_tx(session_factory, _q)
    return paginated_envelope(items, total, limit, offset)


@router.get("/api/tasks/{task_id}/traces/search")
async def search_traces_route(
    task_id: str, q: str = "", limit: int = 20, exclude_intent_id: str | None = None, session_factory=Depends(get_session_factory)
) -> dict[str, Any]:
    async def _q(session: AsyncSession):
        await _require_task(session, task_id)
        items = await search_traces_fts(
            session, task_id, q, limit=max(1, min(limit, 200)), exclude_intent_id=exclude_intent_id
        ) if q.strip() else []
        if not items:
            return []
        rows = (await session.execute(
            select(WorkerStep).where(WorkerStep.engagement_id == task_id, WorkerStep.id.in_([i["id"] for i in items]))
        )).scalars().all()
        matches = {row["id"]: row for row in await _activity_rows(session, task_id, rows)}
        return [{**item, **matches[item["id"]]} for item in items if item["id"] in matches]

    items = await run_read_tx(session_factory, _q)
    return {"items": items, "query": q, "total": len(items)}
