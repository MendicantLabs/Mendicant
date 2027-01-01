"""Two-graph query and write helpers on SQLite/SQLAlchemy.

One SQLite database holds two graph domains:
- Asset graph: asset_nodes / asset_edges (shared, deduplicated).
- Exploration graph: goals / intents / facts / findings connected by
  exploration_edges and anchored to asset nodes via intent_assets,
  fact_assets, and finding_assets.

Traversal uses SQLite recursive CTEs (WITH RECURSIVE); search uses FTS5
when the SQLite build includes it and falls back to LIKE otherwise.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from sqlalchemy import or_, select, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .models import (
    EXPLORATION_NODE_TYPES,
    EXPLORATION_RELATIONS,
    AssetNode,
    ExplorationEdge,
    Fact,
    FactAsset,
    Finding,
    FindingAsset,
    Goal,
    Intent,
    IntentAsset,
)


class GraphValidationError(ValueError):
    """Unknown node/relation type or missing referenced row."""


class GraphScopeError(GraphValidationError):
    """Exploration node belongs to a different engagement."""


async def _validate_exploration_node(
    session: AsyncSession, node_type: str, node_id: str, engagement_id: str
) -> None:
    if node_type not in EXPLORATION_NODE_TYPES:
        raise GraphValidationError(f"unknown exploration node type: {node_type!r}")
    if node_type == "goal":
        goal = await session.get(Goal, node_id)
        if goal is None:
            raise GraphValidationError(f"goal {node_id!r} does not exist")
        if goal.engagement_id is not None and goal.engagement_id != engagement_id:
            raise GraphScopeError(f"goal {node_id!r} belongs to another engagement")
        return
    model = {"intent": Intent, "fact": Fact, "finding": Finding}[node_type]
    row = await session.get(model, node_id)
    if row is None:
        raise GraphValidationError(f"{node_type} {node_id!r} does not exist")
    if row.engagement_id != engagement_id:
        raise GraphScopeError(f"{node_type} {node_id!r} belongs to another engagement")


async def record_fact(
    session: AsyncSession,
    *,
    engagement_id: str,
    statement: str,
    summary: Optional[str] = None,
    source_intent_id: Optional[str] = None,
    asset_ids: Optional[list[str]] = None,
    metadata: Optional[dict[str, Any]] = None,
) -> Fact:
    """Persist a fact and optional asset anchors without committing (caller owns txn)."""
    if not statement.strip():
        raise GraphValidationError("fact statement must not be empty")
    if source_intent_id is not None:
        intent = await session.get(Intent, source_intent_id)
        if intent is None:
            raise GraphValidationError(f"source intent {source_intent_id!r} does not exist")
        if intent.engagement_id is not None and intent.engagement_id != engagement_id:
            raise GraphScopeError("source intent belongs to another engagement")
    fact = Fact(
        engagement_id=engagement_id,
        statement=statement,
        summary=summary,
        source_intent_id=source_intent_id,
        metadata_json=metadata or {},
    )
    session.add(fact)
    await session.flush()
    if asset_ids:
        await anchor_nodes(session, "fact", fact.id, asset_ids)
    return fact


async def link_nodes(
    session: AsyncSession,
    *,
    engagement_id: str,
    src_type: str,
    src_id: str,
    dst_type: str,
    dst_id: str,
    relation: str,
) -> ExplorationEdge:
    """Idempotent lineage edge between two exploration nodes (no internal commit)."""
    if relation not in EXPLORATION_RELATIONS:
        raise GraphValidationError(f"unknown lineage relation: {relation!r}")
    await _validate_exploration_node(session, src_type, src_id, engagement_id)
    await _validate_exploration_node(session, dst_type, dst_id, engagement_id)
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


async def _check_assets_exist(session: AsyncSession, asset_ids: list[str]) -> None:
    unique_ids = list(dict.fromkeys(asset_ids))
    if not unique_ids:
        return
    found = set((await session.execute(select(AssetNode.id).where(AssetNode.id.in_(unique_ids)))).scalars().all())
    missing = set(unique_ids) - found
    if missing:
        raise GraphValidationError(f"asset node(s) not found: {sorted(missing)}")


async def anchor_nodes(
    session: AsyncSession, node_type: str, node_id: str, asset_ids: list[str]
) -> int:
    """Anchor an exploration node (intent/fact/finding) to asset nodes. No commit."""
    unique_ids = list(dict.fromkeys(asset_ids))
    await _check_assets_exist(session, unique_ids)
    model_map = {"intent": IntentAsset, "fact": FactAsset, "finding": FindingAsset}
    if node_type not in model_map:
        raise GraphValidationError(f"node_type {node_type!r} cannot be anchored to assets")
    fk_col = {"intent": "intent_id", "fact": "fact_id", "finding": "finding_id"}[node_type]
    table_model = model_map[node_type]
    for asset_id in unique_ids:
        stmt = (
            sqlite_insert(table_model)
            .values({fk_col: node_id, "asset_node_id": asset_id})
            .on_conflict_do_nothing()
        )
        await session.execute(stmt)
    return len(unique_ids)




async def lineage_subgraph(session: AsyncSession, engagement_id: str) -> dict[str, list[dict[str, Any]]]:
    """Return all exploration nodes and lineage edges for one engagement from SQL."""
    intents = (await session.execute(select(Intent).where(Intent.engagement_id == engagement_id))).scalars().all()
    facts = (
        await session.execute(
            select(Fact).where(
                Fact.engagement_id == engagement_id, Fact.retracted_at.is_(None)
            )
        )
    ).scalars().all()
    findings = (await session.execute(select(Finding).where(Finding.engagement_id == engagement_id))).scalars().all()
    goal_ids: set[str] = {i.goal_id for i in intents if i.goal_id}
    goals = (
        (await session.execute(select(Goal).where(Goal.id.in_(goal_ids)))).scalars().all()
        if goal_ids else []
    )
    nodes: list[dict[str, Any]] = []
    nodes += [{"type": "goal", "id": g.id, "label": g.title, "status": g.status} for g in goals]
    nodes += [{"type": "intent", "id": i.id, "label": i.instruction[:80], "status": i.status} for i in intents]
    nodes += [{"type": "fact", "id": f.id, "label": (f.summary or f.statement)[:80]} for f in facts]
    nodes += [{"type": "finding", "id": f.id, "label": f.title, "status": f.status} for f in findings]
    edges = (
        await session.execute(
            select(ExplorationEdge).where(ExplorationEdge.engagement_id == engagement_id)
        )
    ).scalars().all()
    return {
        "nodes": nodes,
        "edges": [
            {
                "src_type": e.src_type,
                "src_id": e.src_id,
                "dst_type": e.dst_type,
                "dst_id": e.dst_id,
                "relation": e.relation,
            }
            for e in edges
        ],
    }


async def exploration_descendants(
    session: AsyncSession,
    *,
    engagement_id: str,
    start_type: str,
    start_id: str,
    max_depth: int = 32,
) -> list[dict[str, Any]]:
    """Cycle-guarded BFS traversal over exploration_edges from a starting node."""
    from mendicant.graphs.exploration import exploration_descendants as _walk

    return await _walk(session, engagement_id, start_type, start_id, max_depth)


async def asset_subgraph(
    session: AsyncSession, start_asset_id: str, max_depth: int = 16
) -> list[dict[str, Any]]:
    """Cycle-guarded BFS traversal over asset_edges."""
    from mendicant.graphs.exploration import asset_subtree

    return await asset_subtree(session, start_asset_id, max_depth)


async def asset_coverage(session: AsyncSession, engagement_id: str) -> dict[str, Any]:
    """Delegate to PRD 7.5 coverage while preserving legacy asset_coverage keys."""
    from mendicant.graphs.exploration import coverage

    result = await coverage(session, engagement_id)
    legacy_assets = {a["asset_id"]: a for a in result["assets"]}
    for a in result["out_of_scope"]:
        legacy_assets[a["asset_id"]] = a
    return {**result, "assets": legacy_assets}


async def _fts5_available(session: AsyncSession) -> bool:
    row = (
        await session.execute(
            text("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'facts_fts'")
        )
    ).first()
    return row is not None


async def search_facts(
    session: AsyncSession, engagement_id: str, query: str, limit: int = 20
) -> list[Fact]:
    """Full-text search over facts (FTS5 MATCH when present, LIKE fallback)."""
    if not query.strip() or limit <= 0:
        return []
    if await _fts5_available(session):
        tokens = re.findall(r"[A-Za-z0-9_]+", query)
        if tokens:
            match_expr = " OR ".join(f'"{tok}"*' for tok in tokens[:16])
            ids = (
                await session.execute(
                    text(
                        "SELECT fact_id FROM facts_fts "
                        "WHERE facts_fts MATCH :match AND engagement_id = :eid "
                        "ORDER BY rank LIMIT :lim"
                    ).bindparams(match=match_expr, eid=engagement_id, lim=limit)
                )
            ).scalars().all()
            if not ids:
                return []
            rows = (
                await session.execute(
                    select(Fact).where(
                        Fact.id.in_(ids),
                        Fact.engagement_id == engagement_id,
                        Fact.retracted_at.is_(None),
                    )
                )
            ).scalars().all()
            order = {fid: i for i, fid in enumerate(ids)}
            rows.sort(key=lambda f: order.get(f.id, len(ids)))
            return list(rows)
    escaped = query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    like = f"%{escaped}%"
    return list(
        (
            await session.execute(
                select(Fact)
                .where(
                    Fact.engagement_id == engagement_id,
                    Fact.retracted_at.is_(None),
                    or_(
                        Fact.statement.ilike(like, escape="\\"),
                        Fact.summary.ilike(like, escape="\\"),
                    ),
                )
                .limit(limit)
            )
        ).scalars().all()
    )


async def search_facts_fts(
    session: AsyncSession,
    engagement_id: str,
    query: str,
    limit: int = 20,
    include_retracted: bool = False,
) -> list[Fact]:
    from mendicant.graphs.exploration import search_facts_fts as _search

    return await _search(session, engagement_id, query, limit, include_retracted)


async def search_traces_fts(
    session: AsyncSession,
    engagement_id: str,
    query: str,
    limit: int = 20,
    exclude_intent_id: str | None = None,
) -> list[dict[str, Any]]:
    from mendicant.graphs.exploration import search_traces_fts as _search

    return await _search(session, engagement_id, query, limit, exclude_intent_id)
