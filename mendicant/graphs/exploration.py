"""Exploration graph lineage, anchoring, CTE traversal, coverage, and FTS."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, or_, select, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.db.graph import GraphScopeError, GraphValidationError
from mendicant.db.models import (
    EXPLORATION_NODE_TYPES,
    EXPLORATION_RELATIONS,
    AssetEdge,
    AssetNode,
    Engagement,
    EngagementAsset,
    ExplorationEdge,
    Fact,
    FactAsset,
    Finding,
    FindingAsset,
    Goal,
    Intent,
    IntentAsset,
    TrafficInteraction,
    WorkerStep,
)
from mendicant.events.outbox import record_event

_MODELS = {"goal": Goal, "intent": Intent, "fact": Fact, "finding": Finding}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


async def _checked_node(
    session: AsyncSession, node_type: str, node_id: str, engagement_id: str, *, strict: bool = True
) -> Any:
    model = _MODELS.get(node_type)
    if model is None:
        raise GraphValidationError(f"unknown exploration node type: {node_type!r}")
    row = await session.get(model, node_id)
    if row is None:
        raise GraphValidationError(f"{node_type} {node_id!r} does not exist")
    row_eid = getattr(row, "engagement_id", None)
    if strict:
        if row_eid != engagement_id:
            raise GraphScopeError(f"{node_type} {node_id!r} belongs to another engagement or is unscoped")
    elif row_eid is not None and row_eid != engagement_id:
        raise GraphScopeError(f"{node_type} {node_id!r} belongs to another engagement")
    return row


async def link_lineage(
    session: AsyncSession,
    engagement_id: str,
    src_type: str,
    src_id: str,
    dst_type: str,
    dst_id: str,
    relation: str,
) -> ExplorationEdge:
    if src_type not in EXPLORATION_NODE_TYPES or dst_type not in EXPLORATION_NODE_TYPES:
        raise GraphValidationError(f"invalid exploration node type: {src_type!r}, {dst_type!r}")
    if relation not in EXPLORATION_RELATIONS:
        raise GraphValidationError(f"unknown lineage relation: {relation!r}")
    await _checked_node(session, src_type, src_id, engagement_id, strict=True)
    await _checked_node(session, dst_type, dst_id, engagement_id, strict=True)
    stmt = (
        sqlite_insert(ExplorationEdge)
        .values(
            engagement_id=engagement_id,
            src_type=src_type,
            src_id=src_id,
            dst_type=dst_type,
            dst_id=dst_id,
            relation=relation,
        )
        .on_conflict_do_nothing(index_elements=["src_type", "src_id", "dst_type", "dst_id", "relation"])
    )
    await session.execute(stmt)
    return (
        await session.execute(
            select(ExplorationEdge).where(
                ExplorationEdge.src_type == src_type,
                ExplorationEdge.src_id == src_id,
                ExplorationEdge.dst_type == dst_type,
                ExplorationEdge.dst_id == dst_id,
                ExplorationEdge.relation == relation,
            )
        )
    ).scalar_one()


async def anchor_exploration(
    session: AsyncSession,
    parent_type: str,
    parent_id: str,
    asset_ids: list[str],
    engagement_id: str,
) -> list[str]:
    model_map = {"intent": (Intent, IntentAsset, "intent_id"), "fact": (Fact, FactAsset, "fact_id"), "finding": (Finding, FindingAsset, "finding_id")}
    entry = model_map.get(parent_type)
    if entry is None:
        raise GraphValidationError(f"{parent_type!r} cannot be anchored to assets")
    model, link_model, fk = entry
    parent = await session.get(model, parent_id)
    if parent is None:
        raise GraphValidationError(f"{parent_type} {parent_id!r} does not exist")
    if parent.engagement_id != engagement_id:
        raise GraphScopeError(f"{parent_type} belongs to another engagement")
    unique_ids = list(dict.fromkeys(asset_ids or []))
    if unique_ids:
        found = set(
            (await session.execute(select(AssetNode.id).where(AssetNode.id.in_(unique_ids)))).scalars().all()
        )
        missing = set(unique_ids) - found
        if missing:
            raise GraphValidationError(f"asset node(s) not found: {sorted(missing)}")
        for aid in unique_ids:
            await session.execute(
                sqlite_insert(link_model).values({fk: parent_id, "asset_node_id": aid}).on_conflict_do_nothing()
            )
    return unique_ids


async def create_fact(
    session: AsyncSession,
    *,
    engagement_id: str,
    statement: str,
    summary: str | None = None,
    asset_ids: list[str] | None = None,
    source_intent_id: str | None = None,
    provenance: str = "agent_reported",
    importance: int = 5,
    metadata: dict | None = None,
    actor: str = "agent",
) -> Fact:
    text_value = (statement or "").strip()
    if not text_value or len(text_value) > 4000:
        raise ValueError("fact statement must be 1..4000 characters")
    if await session.get(Engagement, engagement_id) is None:
        raise GraphValidationError(f"engagement {engagement_id!r} does not exist")
    if source_intent_id is not None:
        intent = await session.get(Intent, source_intent_id)
        if intent is None:
            raise GraphValidationError(f"intent {source_intent_id!r} does not exist")
        if intent.engagement_id != engagement_id:
            raise GraphScopeError("source intent belongs to another engagement")
    fact = Fact(
        engagement_id=engagement_id,
        statement=text_value,
        summary=summary,
        source_intent_id=source_intent_id,
        provenance=provenance or "agent_reported",
        importance=int(importance),
        metadata_json=dict(metadata or {}),
    )
    session.add(fact)
    await session.flush()
    if asset_ids:
        await anchor_exploration(session, "fact", fact.id, asset_ids, engagement_id)
    if source_intent_id is not None:
        await link_lineage(session, engagement_id, "intent", source_intent_id, "fact", fact.id, "yields")
    await record_event(
        session,
        "fact.recorded",
        engagement_id=engagement_id,
        actor=actor,
        payload={"fact_id": fact.id, "source_intent_id": source_intent_id, "asset_ids": list(asset_ids or [])},
    )
    _ = (fact.id, fact.statement, fact.provenance)
    return fact


async def retract_fact(
    session: AsyncSession,
    fact_id: str,
    *,
    reason: str,
    actor: str = "operator",
) -> Fact:
    fact = await session.get(Fact, fact_id)
    if fact is None:
        raise GraphValidationError(f"fact {fact_id!r} does not exist")
    meta = dict(fact.metadata_json or {})
    meta["retract_reason"] = reason
    fact.retracted_at = fact.retracted_at or _utcnow()
    fact.retracted_by = fact.retracted_by or actor
    fact.metadata_json = meta
    await session.flush()
    await record_event(
        session,
        "fact.retracted",
        engagement_id=fact.engagement_id,
        actor=actor,
        payload={"fact_id": fact.id, "reason": reason},
    )
    return fact


def _exploration_nodes(rows_by_type: dict[str, list[Any]]) -> list[dict[str, Any]]:
    nodes = []
    for g in rows_by_type.get("goal", []):
        nodes.append({
            "id": g.id, "type": "goal", "kind": "goal", "node_type": "goal",
            "label": g.title, "status": g.status,
            "data": {
                "title": g.title,
                "status": g.status,
                "created_at": _iso(g.created_at),
                "updated_at": _iso(g.updated_at),
                "proven_at": _iso(g.proven_at),
            },
            "depth_hint": 0,
        })
    for i in rows_by_type.get("intent", []):
        label = (i.instruction or "")[:80]
        nodes.append({
            "id": i.id, "type": "intent", "kind": "intent", "node_type": "intent",
            "label": label, "status": i.status,
            "data": {
                "instruction": i.instruction,
                "status": i.status,
                "goal_id": i.goal_id,
                "worker_id": i.worker_id,
                "created_at": _iso(i.created_at),
                "updated_at": _iso(i.updated_at),
                "started_at": _iso(i.started_at),
                "finished_at": _iso(i.finished_at),
            },
            "depth_hint": 0,
        })
    for f in rows_by_type.get("fact", []):
        label = (f.summary or f.statement or "")[:80]
        nodes.append({
            "id": f.id, "type": "fact", "kind": "fact", "node_type": "fact",
            "label": label, "status": "retracted" if f.retracted_at else "active",
            "data": {
                "statement": f.statement,
                "summary": f.summary,
                "source_intent_id": f.source_intent_id,
                "provenance": f.provenance,
                "importance": f.importance,
                "created_at": _iso(f.created_at),
                "updated_at": _iso(f.updated_at),
                "retracted_at": _iso(f.retracted_at),
                "retracted_by": f.retracted_by,
            },
            "depth_hint": 0,
        })
    for f in rows_by_type.get("finding", []):
        nodes.append({
            "id": f.id, "type": "finding", "kind": "finding", "node_type": "finding",
            "label": f.title, "status": f.status,
            "data": {
                "title": f.title,
                "severity": f.severity,
                "status": f.status,
                "intent_id": f.intent_id,
                "verified_by": f.verified_by,
                "verified_at": _iso(f.verified_at),
                "retracted_at": _iso(f.retracted_at),
                "created_at": _iso(f.created_at),
                "updated_at": _iso(f.updated_at),
            },
            "depth_hint": 0,
        })
    return nodes


def _format_edge(e: ExplorationEdge) -> dict[str, Any]:
    return {
        "src": e.src_id,
        "dst": e.dst_id,
        "relation": e.relation,
        "src_type": e.src_type,
        "dst_type": e.dst_type,
        "src_id": e.src_id,
        "dst_id": e.dst_id,
    }


async def _bfs_exploration_walk(
    session: AsyncSession,
    engagement_id: str,
    start_type: str,
    start_id: str,
    max_depth: int,
    cap: int | None = None,
) -> tuple[dict[tuple[str, str], int], bool]:
    """Planner-independent BFS over exploration_edges.

    Uses small batched `IN` SELECTs (chunk size 400, below SQLite's legacy 999
    variable limit) grouped by src_type to hit (src_type, src_id, ...) indexes.
    A node is added to `depth_by_key` at most once (first-seen = shortest depth),
    so total work is strictly O(visited nodes + edges from visited nodes) and
    never depends on recursive-CTE materialization or planner changes.
    Returns ({(type,id): min_depth}, hit_cap). Includes start node at depth 0.
    """
    root_key = (start_type, start_id)
    depth_by_key: dict[tuple[str, str], int] = {root_key: 0}
    frontier: list[tuple[str, str]] = [root_key]
    hit_cap = False
    for depth in range(1, max(0, int(max_depth)) + 1):
        if not frontier:
            break
        by_type: dict[str, list[str]] = {}
        for st, nid in frontier:
            by_type.setdefault(st, []).append(nid)
        next_frontier: list[tuple[str, str]] = []
        for st, ids in by_type.items():
            for off in range(0, len(ids), 400):
                chunk = ids[off : off + 400]
                rows = (
                    await session.execute(
                        select(ExplorationEdge.src_id, ExplorationEdge.dst_type, ExplorationEdge.dst_id).where(
                            ExplorationEdge.engagement_id == engagement_id,
                            ExplorationEdge.src_type == st,
                            ExplorationEdge.src_id.in_(chunk),
                        )
                    )
                ).all()
                for _src_id, dst_type, dst_id in rows:
                    k = (dst_type, dst_id)
                    if k not in depth_by_key:
                        depth_by_key[k] = depth
                        next_frontier.append(k)
                        if cap is not None and len(depth_by_key) >= cap:
                            hit_cap = True
                            break
                if hit_cap:
                    break
            if hit_cap:
                break
        frontier = next_frontier
        if hit_cap:
            break
    return depth_by_key, hit_cap


async def exploration_graph(
    session: AsyncSession,
    engagement_id: str,
    *,
    root_type: str | None = None,
    root_id: str | None = None,
    max_depth: int = 24,
    limit: int = 2000,
) -> dict[str, Any]:
    limit = max(1, min(int(limit), 2000))
    max_depth = max(0, int(max_depth))
    if root_type is not None and root_type not in EXPLORATION_NODE_TYPES:
        raise GraphValidationError(f"unknown root_type {root_type!r}")

    if root_type and root_id:
        await _checked_node(session, root_type, root_id, engagement_id, strict=True)
        depth_by_key, hit_cap = await _bfs_exploration_walk(
            session, engagement_id, root_type, root_id, max_depth, cap=limit + 1
        )
        ordered_keys = sorted(depth_by_key.keys(), key=lambda k: (depth_by_key[k], k[0], k[1]))
        truncated = bool(hit_cap or len(ordered_keys) > limit)
        walk_keys = ordered_keys[:limit]
        depth_map = {(k[0], k[1]): depth_by_key[k] for k in walk_keys}
        grouped: dict[str, list[str]] = {t: [] for t in _MODELS}
        for ntype, nid in depth_map:
            grouped.setdefault(ntype, []).append(nid)
        nodes: list[dict[str, Any]] = []
        for ntype, ids in grouped.items():
            if not ids:
                continue
            model = _MODELS[ntype]
            rows = []
            for off in range(0, len(ids), 400):
                rows.extend(list((await session.execute(select(model).where(model.id.in_(ids[off : off + 400])))).scalars().all()))
            built = _exploration_nodes({ntype: rows})
            for n in built:
                d = depth_map.get((ntype, n["id"]), 0)
                n["depth_hint"] = d
                n["data"]["depth"] = d
                nodes.append(n)
        # Re-sort deterministically by depth then (type, id) for stable UI rendering.
        nodes.sort(key=lambda n: (n.get("depth_hint", 0), n["type"], n["id"]))
    else:
        remaining = limit + 1
        goals = list((await session.execute(select(Goal).where(Goal.engagement_id == engagement_id).order_by(Goal.created_at).limit(remaining))).scalars().all())
        remaining = max(0, limit + 1 - len(goals))
        intents = list((await session.execute(select(Intent).where(Intent.engagement_id == engagement_id).order_by(Intent.created_at).limit(remaining))).scalars().all())
        remaining = max(0, limit + 1 - len(goals) - len(intents))
        facts = list((await session.execute(select(Fact).where(Fact.engagement_id == engagement_id, Fact.retracted_at.is_(None)).order_by(Fact.created_at).limit(remaining))).scalars().all())
        remaining = max(0, limit + 1 - len(goals) - len(intents) - len(facts))
        findings = list((await session.execute(select(Finding).where(Finding.engagement_id == engagement_id).order_by(Finding.created_at).limit(remaining))).scalars().all())
        all_nodes = _exploration_nodes({"goal": goals, "intent": intents, "fact": facts, "finding": findings})
        truncated = len(all_nodes) > limit
        nodes = all_nodes[:limit]

    edges = []
    if nodes:
        # Group by src_type so SQLite uses (src_type, src_id) index prefix instead
        # of scanning every edge of the engagement per chunk. engagement_id and
        # dst membership are still verified on every returned row.
        ids_by_type: dict[str, list[str]] = {}
        for n in nodes:
            ids_by_type.setdefault(n["type"], []).append(n["id"])
        node_set = {n["id"] for n in nodes}
        seen_edge_ids: set[str] = set()
        for stype, type_ids in ids_by_type.items():
            for off in range(0, len(type_ids), 400):
                chunk = type_ids[off : off + 400]
                edge_rows = (
                    await session.execute(
                        select(ExplorationEdge).where(
                            ExplorationEdge.src_type == stype,
                            ExplorationEdge.src_id.in_(chunk),
                        )
                    )
                ).scalars().all()
                for e in edge_rows:
                    if (
                        e.engagement_id == engagement_id
                        and e.id not in seen_edge_ids
                        and e.src_id in node_set
                        and e.dst_id in node_set
                    ):
                        seen_edge_ids.add(e.id)
                        edges.append(_format_edge(e))
    return {"nodes": nodes, "edges": edges, "truncated": bool(truncated)}


async def exploration_descendants(
    session: AsyncSession,
    engagement_id: str,
    start_type: str,
    start_id: str,
    max_depth: int = 32,
) -> list[dict[str, Any]]:
    depth_by_key, _ = await _bfs_exploration_walk(
        session, engagement_id, start_type, start_id, max(1, int(max_depth)), cap=None
    )
    keys = sorted(depth_by_key.keys(), key=lambda k: (depth_by_key[k], k[0], k[1]))
    out = []
    for k in keys:
        if depth_by_key[k] == 0:
            continue
        out.append({"node_type": k[0], "node_id": k[1], "depth": depth_by_key[k]})
    return out


async def asset_subtree(session: AsyncSession, root_id: str, max_depth: int = 12, limit: int = 20000) -> list[dict[str, Any]]:
    """Planner-independent BFS over asset_edges (batched `IN` SELECTs, global visited set)."""
    lim = max(1, int(limit))
    max_d = max(0, int(max_depth))
    depth_by_id: dict[str, int] = {root_id: 0}
    frontier = [root_id]
    stop = False
    for d in range(1, max_d + 1):
        if not frontier or stop:
            break
        next_frontier: list[str] = []
        for off in range(0, len(frontier), 400):
            chunk = frontier[off : off + 400]
            rows = (
                await session.execute(
                    select(AssetEdge.src_id, AssetEdge.dst_id).where(AssetEdge.src_id.in_(chunk))
                )
            ).all()
            for _src, dst in rows:
                if dst not in depth_by_id:
                    depth_by_id[dst] = d
                    next_frontier.append(dst)
                    if (len(depth_by_id) - 1) >= lim:
                        stop = True
                        break
            if stop:
                break
        frontier = next_frontier

    ordered_ids = sorted(
        (k for k in depth_by_id if k != root_id),
        key=lambda k: (depth_by_id[k], k),
    )[:lim]
    if not ordered_ids:
        return []
    node_map: dict[str, AssetNode] = {}
    for off in range(0, len(ordered_ids), 400):
        rows = list((await session.execute(select(AssetNode).where(AssetNode.id.in_(ordered_ids[off : off + 400])))).scalars().all())
        for n in rows:
            node_map[n.id] = n
    out = []
    for aid in ordered_ids:
        node = node_map.get(aid)
        if node is not None:
            out.append({"asset_id": node.id, "node_type": node.node_type, "value": node.value, "depth": int(depth_by_id[aid])})
    return out


def _asset_host_candidates(node: AssetNode) -> set[str]:
    value = node.value or ""
    hosts: set[str] = set()
    if "://" in value:
        try:
            h = urlsplit(value).hostname
            if h:
                hosts.add(h.lower().rstrip("."))
        except ValueError:
            pass
    elif node.node_type in ("domain", "root_domain", "subdomain", "host", "ip"):
        hosts.add(value.lower().rstrip("."))
    elif ":" in value:
        hosts.add(value.rsplit(":", 1)[0].strip("[]").lower())
    return hosts


async def coverage(session: AsyncSession, engagement_id: str) -> dict[str, Any]:
    intent_status = (
        await session.execute(
            select(IntentAsset.asset_node_id, Intent.status)
            .join(Intent, Intent.id == IntentAsset.intent_id)
            .where(Intent.engagement_id == engagement_id)
        )
    ).all()
    task_intent_ids = list(
        (await session.execute(select(Intent.id).where(Intent.engagement_id == engagement_id))).scalars().all()
    )
    fact_rows = (
        await session.execute(
            select(FactAsset.asset_node_id, Fact.id)
            .join(Fact, Fact.id == FactAsset.fact_id)
            .where(Fact.engagement_id == engagement_id, Fact.retracted_at.is_(None))
        )
    ).all()
    fnd_cond = [Finding.status != "retracted", Finding.engagement_id == engagement_id]
    if task_intent_ids:
        fnd_cond = [
            Finding.status != "retracted",
            or_(Finding.engagement_id == engagement_id, Finding.intent_id.in_(task_intent_ids)),
        ]
    finding_rows = (
        await session.execute(
            select(FindingAsset.asset_node_id, Finding.status)
            .join(Finding, Finding.id == FindingAsset.finding_id)
            .where(*fnd_cond)
        )
    ).all()
    ea_rows = (
        await session.execute(select(EngagementAsset).where(EngagementAsset.engagement_id == engagement_id))
    ).scalars().all()
    ea_map = {r.asset_node_id: r for r in ea_rows}

    candidate_ids = (
        {r[0] for r in intent_status}
        | {r[0] for r in fact_rows}
        | {r[0] for r in finding_rows}
        | set(ea_map)
    )
    nodes_by_id = (
        {n.id: n for n in (await session.execute(select(AssetNode).where(AssetNode.id.in_(candidate_ids)))).scalars().all()}
        if candidate_ids else {}
    )

    traffic_hosts = (
        await session.execute(
            select(TrafficInteraction.host, func.count())
            .where(TrafficInteraction.engagement_id == engagement_id)
            .group_by(TrafficInteraction.host)
        )
    ).all()
    traffic_map: dict[str, int] = {}
    for host, cnt in traffic_hosts:
        traffic_map[str(host).lower().rstrip(".")] = traffic_map.get(str(host).lower().rstrip("."), 0) + int(cnt)

    intent_counts: dict[str, dict[str, int]] = {}
    for aid, status in intent_status:
        d = intent_counts.setdefault(aid, {"intent_count": 0, "completed_intents": 0, "running_or_queued_anchored_intents": 0})
        d["intent_count"] += 1
        if status == "completed":
            d["completed_intents"] += 1
        elif status in ("queued", "running"):
            d["running_or_queued_anchored_intents"] += 1

    fact_counts: dict[str, int] = {}
    for aid, _fid in fact_rows:
        fact_counts[aid] = fact_counts.get(aid, 0) + 1

    finding_counts: dict[str, dict[str, int]] = {}
    for aid, status in finding_rows:
        d = finding_counts.setdefault(aid, {"finding_count": 0, "verified_findings": 0, "candidate_findings": 0})
        d["finding_count"] += 1
        if status == "verified":
            d["verified_findings"] += 1
        elif status in ("candidate", "pending"):
            d["candidate_findings"] += 1

    def _build(aid: str, state_override: str | None = None) -> dict[str, Any]:
        node = nodes_by_id.get(aid)
        ic = intent_counts.get(aid, {"intent_count": 0, "completed_intents": 0, "running_or_queued_anchored_intents": 0})
        fc = fact_counts.get(aid, 0)
        fnd = finding_counts.get(aid, {"finding_count": 0, "verified_findings": 0, "candidate_findings": 0})
        if ic["completed_intents"] > 0 or fc > 0 or fnd["verified_findings"] > 0:
            state = "tested"
        elif ic["running_or_queued_anchored_intents"] > 0:
            state = "in_progress"
        else:
            state = "untested"
        tcount = sum(traffic_map.get(h, 0) for h in _asset_host_candidates(node)) if node else 0
        tested = state == "tested"
        return {
            "asset_id": aid,
            "node_type": node.node_type if node else None,
            "value": node.value if node else None,
            "label": node.value if node else aid,
            "state": state_override or state,
            "in_scope": state_override != "out_of_scope",
            "intent_count": ic["intent_count"],
            "completed_intents": ic["completed_intents"],
            "running_or_queued_anchored_intents": ic["running_or_queued_anchored_intents"],
            "facts": fc,
            "fact_count": fc,
            "finding_count": fnd["finding_count"],
            "verified_findings": fnd["verified_findings"],
            "candidate_findings": fnd["candidate_findings"],
            "traffic_count": tcount,
            "tested": tested,
        }

    in_scope_items: list[dict[str, Any]] = []
    out_items: list[dict[str, Any]] = []
    for aid in sorted(candidate_ids):
        node = nodes_by_id.get(aid)
        ea = ea_map.get(aid)
        is_out = (ea is not None and not bool(ea.in_scope)) or (node is not None and node.in_scope is False)
        if is_out:
            item = _build(aid, "out_of_scope")
            item["in_scope"] = False
            out_items.append(item)
        else:
            in_scope_items.append(_build(aid))

    tested_count = sum(1 for a in in_scope_items if a["state"] == "tested")
    in_progress_count = sum(1 for a in in_scope_items if a["state"] == "in_progress")
    untested_count = sum(1 for a in in_scope_items if a["state"] == "untested")
    total = len(in_scope_items)
    pct = round(100.0 * tested_count / total, 1) if total else 0.0
    return {
        "in_scope_total": total,
        "tested_count": tested_count,
        "in_progress_count": in_progress_count,
        "untested_count": untested_count,
        "coverage_pct": pct,
        "assets": in_scope_items,
        "out_of_scope": out_items,
        "tested_assets": tested_count,
        "total_anchored_assets": total,
    }


async def asset_graph(session: AsyncSession, engagement_id: str) -> dict[str, Any]:
    cov = await coverage(session, engagement_id)
    state_map: dict[str, str] = {a["asset_id"]: a["state"] for a in cov["assets"]}
    for a in cov["out_of_scope"]:
        state_map[a["asset_id"]] = "out_of_scope"

    # Scoped/anchored assets (and explicit engagement_assets members) for this task.
    relevant_ids = set(state_map)
    edge_rows = list((await session.execute(select(AssetEdge))).scalars().all()) if relevant_ids else []
    nodes_rows = (
        (await session.execute(select(AssetNode).where(AssetNode.id.in_(relevant_ids)))).scalars().all()
        if relevant_ids else []
    )
    nodes = []
    for n in nodes_rows:
        state = state_map.get(n.id, "untested" if n.in_scope else "out_of_scope")
        nodes.append({
            "id": n.id,
            "type": n.node_type,
            "node_type": n.node_type,
            "kind": n.node_type,
            "value": n.value,
            "label": n.value,
            "state": state,
            "data": {"value": n.value, "node_type": n.node_type, "state": state, "company": n.company},
        })
    node_ids = {n["id"] for n in nodes}
    edges = [
        {"src": e.src_id, "dst": e.dst_id, "relation": e.edge_type, "edge_type": e.edge_type, "id": e.id}
        for e in edge_rows if e.src_id in node_ids and e.dst_id in node_ids
    ]
    return {"nodes": nodes, "edges": edges, "truncated": False}


def _fts_query(query: str) -> str | None:
    tokens = [t for t in re.findall(r"\w+", query or "", flags=re.UNICODE) if t][:32]
    if not tokens:
        return None
    return " AND ".join('"' + tok.replace('"', '""') + '"' for tok in tokens)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def search_facts_fts(
    session: AsyncSession,
    engagement_id: str,
    query: str,
    limit: int = 20,
    include_retracted: bool = False,
) -> list[Fact]:
    limit = max(1, min(int(limit), 500))
    match = _fts_query(query)
    if match is not None:
        red_cond = "" if include_retracted else "AND f.retracted_at IS NULL"
        try:
            ids = list(
                (
                    await session.execute(
                        text(
                            f"SELECT f.id FROM facts f JOIN facts_fts ON facts_fts.rowid = f.rowid "
                            f"WHERE facts_fts MATCH :q AND f.engagement_id = :eid {red_cond} "
                            f"ORDER BY facts_fts.rank LIMIT :lim"
                        ),
                        {"q": match, "eid": engagement_id, "lim": limit},
                    )
                ).scalars().all()
            )
            if ids:
                rows = list((await session.execute(select(Fact).where(Fact.id.in_(ids)))).scalars().all())
                order = {fid: i for i, fid in enumerate(ids)}
                rows.sort(key=lambda r: order.get(r.id, len(ids)))
                return rows
            return []
        except SQLAlchemyError:
            pass

    words = [w for w in re.findall(r"\w+", query or "", flags=re.UNICODE) if w][:8] or [query.strip()]
    text_conds = []
    for word in words:
        like_word = f"%{_escape_like(word)}%"
        text_conds.append(or_(Fact.statement.ilike(like_word, escape="\\"), Fact.summary.ilike(like_word, escape="\\")))
    conds = [Fact.engagement_id == engagement_id, or_(*text_conds)]
    if not include_retracted:
        conds.append(Fact.retracted_at.is_(None))
    return list((await session.execute(select(Fact).where(*conds).limit(limit))).scalars().all())


async def search_traces_fts(
    session: AsyncSession,
    engagement_id: str,
    query: str,
    limit: int = 20,
    exclude_intent_id: str | None = None,
) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 500))
    match = _fts_query(query)
    excl_cond = "AND (w.intent_id IS NULL OR w.intent_id != :excl)" if exclude_intent_id else ""
    params: dict[str, Any] = {"q": match, "eid": engagement_id, "lim": limit}
    if exclude_intent_id:
        params["excl"] = exclude_intent_id

    if match is not None:
        try:
            rows = (
                await session.execute(
                    text(
                        f"SELECT w.id, w.intent_id, w.summary, w.kind, w.tool_name, "
                        f"snippet(worker_steps_fts, 0, '<b>', '</b>', '...', 16) AS snip "
                        f"FROM worker_steps w JOIN worker_steps_fts ON worker_steps_fts.rowid = w.rowid "
                        f"WHERE worker_steps_fts MATCH :q AND w.engagement_id = :eid {excl_cond} "
                        f"ORDER BY worker_steps_fts.rank LIMIT :lim"
                    ),
                    params,
                )
            ).all()
            return [
                {
                    "id": r[0], "intent_id": r[1], "summary": r[2], "snippet": r[5],
                    "kind": r[3], "tool_name": r[4], "engagement_id": engagement_id,
                }
                for r in rows
            ]
        except SQLAlchemyError:
            pass

    conds = [WorkerStep.engagement_id == engagement_id, WorkerStep.summary.ilike(f"%{_escape_like(query.strip())}%", escape="\\")]
    if exclude_intent_id:
        conds.append(or_(WorkerStep.intent_id.is_(None), WorkerStep.intent_id != exclude_intent_id))
    rows = (await session.execute(select(WorkerStep).where(*conds).limit(limit))).scalars().all()
    return [
        {
            "id": r.id, "intent_id": r.intent_id, "summary": r.summary, "snippet": r.summary,
            "kind": r.kind, "tool_name": r.tool_name, "engagement_id": r.engagement_id,
        }
        for r in rows
    ]
