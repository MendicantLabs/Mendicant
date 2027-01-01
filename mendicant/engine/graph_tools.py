"""Built-in graph and trace tools shared by task workers and chat sessions.

Every write runs inside one short run_write_tx calling Track 2 session-taking
repositories that flush (never commit) and emit domain outbox events in the same
transaction. Live graph-change callbacks fire strictly after commit.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from mendicant.agents.scope import EngagementScope
from mendicant.db.models import (
    Artifact,
    AssetNode,
    EngagementAsset,
    Evidence,
    Intent,
    IntentAsset,
    WorkerStep,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.evidence.service import propose_candidate_finding
from mendicant.graphs.asset import link_asset_edge, upsert_asset
from mendicant.graphs.exploration import create_fact, search_traces_fts
from mendicant.llm.types import ToolDispatchResult
from mendicant.security.redaction import redact_data, redact_text
from mendicant.tools.defs import ToolDef

GRAPH_TOOL_NAMES = frozenset(
    {"upsert_asset", "record_fact", "propose_finding", "search_worker_traces", "get_worker_trace"}
)

GRAPH_TOOL_DEFS: list[ToolDef] = [
    ToolDef(
        name="upsert_asset",
        description="Record or update a discovered asset node and anchor it to this task.",
        category="passive",
        safety_class="passive",
        is_read_only=False,
        low_impact=True,
        trust="builtin",
        input_schema={
            "type": "object",
            "properties": {
                "type": {"type": "string", "description": "node_type such as url, domain, ip, endpoint"},
                "value": {"type": "string"},
                "metadata": {"type": "object"},
                "link_from_asset_id": {"type": "string"},
                "link_type": {"type": "string"},
            },
            "required": ["type", "value"],
        },
    ),
    ToolDef(
        name="record_fact",
        description="Record an evidence-backed fact about anchored assets for this task.",
        category="passive",
        safety_class="passive",
        is_read_only=False,
        low_impact=True,
        trust="builtin",
        input_schema={
            "type": "object",
            "properties": {
                "statement": {"type": "string", "maxLength": 4000},
                "summary": {"type": "string", "maxLength": 500},
                "asset_ids": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["statement"],
        },
    ),
    ToolDef(
        name="propose_finding",
        description="Propose an unverified candidate finding linked to evidence from this run's tool steps.",
        category="passive",
        safety_class="passive",
        is_read_only=False,
        low_impact=True,
        trust="builtin",
        input_schema={
            "type": "object",
            "properties": {
                "title": {"type": "string", "maxLength": 512},
                "severity": {"type": "string", "enum": ["critical", "high", "medium", "low", "info"]},
                "description": {"type": "string"},
                "reproduction_steps": {"type": "string"},
                "vuln_type": {"type": "string"},
                "remediation": {"type": "string"},
                "asset_ids": {"type": "array", "items": {"type": "string"}},
                "evidence_step_ids": {"type": "array", "items": {"type": "integer"}},
                "artifact_ids": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["title", "severity"],
        },
    ),
    ToolDef(
        name="search_worker_traces",
        description="Search prior worker tool traces within this task only (never other engagements).",
        category="passive",
        safety_class="passive",
        is_read_only=True,
        low_impact=True,
        trust="builtin",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20},
            },
            "required": ["query"],
        },
    ),
    ToolDef(
        name="get_worker_trace",
        description="Fetch the step timeline for an intent belonging to this task.",
        category="passive",
        safety_class="passive",
        is_read_only=True,
        low_impact=True,
        trust="builtin",
        input_schema={
            "type": "object",
            "properties": {"intent_id": {"type": "string"}},
        },
    ),
]


async def _add_trace_step(
    session,
    *,
    name: str,
    args: dict,
    result_text: str,
    engagement_id: str | None,
    intent_id: str | None,
    session_id: str | None,
    run_id: str | None,
    worker_id: str | None,
) -> None:
    from sqlalchemy import text as sql_text

    if intent_id is not None:
        base = (
            await session.execute(
                sql_text("SELECT COALESCE(MAX(step_index), 0) FROM worker_steps WHERE intent_id = :iid"),
                {"iid": intent_id},
            )
        ).scalar_one()
    elif session_id is not None:
        base = (
            await session.execute(
                sql_text(
                    "SELECT COALESCE(MAX(step_index), 0) FROM worker_steps "
                    "WHERE session_id = :sid AND intent_id IS NULL"
                ),
                {"sid": session_id},
            )
        ).scalar_one()
    else:
        base = 0
    args_json = json.dumps(redact_data(args or {}), sort_keys=True, default=str)[:4000]
    session.add(
        WorkerStep(
            engagement_id=engagement_id,
            intent_id=intent_id,
            session_id=session_id,
            run_id=run_id,
            step_index=int(base or 0) + 1,
            kind="tool_result",
            tool_name=name[:128],
            summary=redact_text(result_text)[:500],
            args_digest=hashlib.sha256(args_json.encode("utf-8")).hexdigest(),
            worker_id=worker_id,
            metadata_json={"origin": "graph_tool"},
        )
    )
    await session.flush()


def _json_result(payload: dict[str, Any], *, is_error: bool = False, limit: int = 8000) -> ToolDispatchResult:
    text = json.dumps(redact_data(payload), default=str, ensure_ascii=False)
    if len(text) > limit:
        text = text[:limit] + "..."
    return ToolDispatchResult(content=text, is_error=is_error)


async def _resolve_valid_assets(
    session,
    candidate_ids: list[str],
    engagement_id: str | None,
) -> list[str]:
    ids = list(dict.fromkeys(str(a) for a in (candidate_ids or []) if a))[:50]
    if not ids:
        return []
    found = set((await session.execute(select(AssetNode.id).where(AssetNode.id.in_(ids)))).scalars().all())
    ids = [a for a in ids if a in found]
    if engagement_id is None:
        return ids
    anchored = set(
        (
            await session.execute(
                select(EngagementAsset.asset_node_id).where(
                    EngagementAsset.engagement_id == engagement_id,
                    EngagementAsset.asset_node_id.in_(ids),
                )
            )
        ).scalars()
    )
    return [a for a in ids if a in anchored]


async def execute_graph_tool(
    name: str,
    args: dict[str, Any],
    *,
    session_factory: Any,
    engagement_id: str | None,
    intent_id: str | None = None,
    session_id: str | None = None,
    run_id: str | None = None,
    worker_id: str | None = None,
    scope: EngagementScope | None = None,
    actor: str = "agent",
    context_state: dict[str, Any] | None = None,
    on_domain_change: Callable[[], None] | None = None,
) -> ToolDispatchResult:
    """Execute one graph builtin tool; returns model-safe JSON ToolDispatchResult."""
    args = args if isinstance(args, dict) else {}
    state_assets: list[str] = list((context_state or {}).get("asset_ids") or [])

    async def _fallback_asset_ids(session) -> list[str]:
        combined = list(state_assets)
        if intent_id is not None:
            from sqlalchemy import text as sql_text

            rows = (
                await session.execute(
                    sql_text("SELECT asset_node_id FROM intent_assets WHERE intent_id = :iid"),
                    {"iid": intent_id},
                )
            ).all()
            combined.extend(r[0] for r in rows)
        return await _resolve_valid_assets(session, combined, engagement_id)

    try:
        if name == "upsert_asset":
            node_type = str(args.get("type") or args.get("node_type") or "").strip()
            value = str(args.get("value") or "").strip()
            if not node_type or not value or len(value) > 1024:
                return _json_result({"error": "type and non-empty value are required"}, is_error=True)
            in_scope_flag = bool(scope.allows(value)) if scope is not None else True

            async def _tx_up(session):
                asset = await upsert_asset(
                    session,
                    node_type,
                    value,
                    company="",
                    metadata=args.get("metadata") if isinstance(args.get("metadata"), dict) else None,
                    in_scope=in_scope_flag,
                    source_intent_id=intent_id,
                    engagement_id=engagement_id,
                    anchor_to_engagement=bool(engagement_id),
                )
                if intent_id is not None and engagement_id is not None:
                    await session.execute(
                        sqlite_insert(IntentAsset)
                        .values(intent_id=intent_id, asset_node_id=asset.id)
                        .on_conflict_do_nothing()
                    )
                return {"asset_id": asset.id, "node_type": node_type, "value": asset.value, "in_scope": in_scope_flag}

            # Keep optional parent edge separate after main upsert to validate source asset cleanly.
            res = await run_write_tx(session_factory, _tx_up)
            if context_state is not None:
                ids = context_state.setdefault("asset_ids", [])
                if res["asset_id"] not in ids:
                    ids.append(res["asset_id"])
            src_link = args.get("link_from_asset_id")
            if src_link:
                async def _tx_edge(s):
                    found_src = await s.get(AssetNode, str(src_link))
                    if found_src is not None and found_src.id != res["asset_id"]:
                        await link_asset_edge(
                            s,
                            found_src.id,
                            res["asset_id"],
                            str(args.get("link_type") or "related")[:64],
                        )

                await run_write_tx(session_factory, _tx_edge)
            await _write_only_trace(
                session_factory,
                name,
                args,
                f"upserted asset {res['value']} ({res['in_scope']})",
                engagement_id,
                intent_id,
                session_id,
                run_id,
                worker_id,
            )
            if on_domain_change is not None:
                on_domain_change()
            return _json_result(res)

        if name == "record_fact":
            if engagement_id is None:
                return _json_result({"error": "record_fact requires a task engagement context"}, is_error=True)
            statement = str(args.get("statement") or "").strip()
            if not statement or len(statement) > 4000:
                return _json_result({"error": "statement is required and must be <= 4000 chars"}, is_error=True)

            async def _tx_fact(session):
                explicit = await _resolve_valid_assets(session, args.get("asset_ids") or [], engagement_id)
                asset_ids = explicit or await _fallback_asset_ids(session)
                fact = await create_fact(
                    session,
                    engagement_id=engagement_id,
                    statement=statement,
                    summary=(str(args.get("summary"))[:500] if args.get("summary") else statement[:200]),
                    asset_ids=asset_ids,
                    source_intent_id=intent_id,
                    provenance="agent_reported",
                    actor=actor,
                )
                return {"fact_id": fact.id, "asset_ids": asset_ids, "statement": fact.statement[:200]}

            res = await run_write_tx(session_factory, _tx_fact)
            await _write_only_trace(
                session_factory, name, args, f"recorded fact {res['fact_id']}", engagement_id, intent_id, session_id, run_id, worker_id
            )
            if on_domain_change is not None:
                on_domain_change()
            return _json_result(res)

        if name == "propose_finding":
            title = str(args.get("title") or "").strip()[:512]
            if not title:
                return _json_result({"error": "title is required"}, is_error=True)
            severity = str(args.get("severity") or "medium").strip().lower()
            if severity not in ("critical", "high", "medium", "low", "info"):
                severity = "medium"

            async def _tx_find(session):
                explicit_assets = await _resolve_valid_assets(session, args.get("asset_ids") or [], engagement_id)
                asset_ids = explicit_assets or await _fallback_asset_ids(session)
                # Collect candidate tool step artifacts strictly owned by this intent/session.
                conds = [WorkerStep.artifact_id.is_not(None)]
                if intent_id is not None:
                    conds.append(WorkerStep.intent_id == intent_id)
                elif session_id is not None:
                    conds.append(WorkerStep.session_id == session_id)
                else:
                    conds.append(WorkerStep.id.is_(None))
                if engagement_id is not None:
                    conds.append(WorkerStep.engagement_id == engagement_id)
                step_rows = list(
                    (
                        await session.execute(
                            select(WorkerStep.id, WorkerStep.artifact_id, WorkerStep.tool_name)
                            .where(*conds)
                            .order_by(WorkerStep.id.desc())
                            .limit(40)
                        )
                    ).all()
                )
                by_step = {int(r[0]): (r[1], r[2] or "tool") for r in step_rows}
                chosen_aids: list[tuple[str, str]] = []
                explicit_step_ids = args.get("evidence_step_ids") or []
                for sid in explicit_step_ids:
                    try:
                        info = by_step.get(int(sid))
                    except (TypeError, ValueError):
                        info = None
                    if info:
                        chosen_aids.append((info[0], info[1]))
                allowed_arts = {r[1] for r in step_rows}
                for aid in args.get("artifact_ids") or []:
                    if aid in allowed_arts:
                        chosen_aids.append((str(aid), "tool_output"))
                if not chosen_aids:
                    for _sid, aid, tname in step_rows[:8]:
                        chosen_aids.append((aid, tname or "tool"))

                unique_pairs: dict[str, str] = {}
                for aid, tname in chosen_aids:
                    if aid not in unique_pairs:
                        unique_pairs[aid] = tname
                unique_pairs = dict(list(unique_pairs.items())[:10])

                evidence_ids: list[str] = []
                if unique_pairs:
                    arts = list(
                        (await session.execute(select(Artifact).where(Artifact.id.in_(list(unique_pairs.keys()))))).scalars()
                    )
                    now = datetime.now(timezone.utc)
                    for art in arts:
                        if not art.sha256:
                            continue
                        ev = Evidence(
                            id=str(uuid.uuid4()),
                            engagement_id=engagement_id,
                            intent_id=intent_id,
                            tool_name=str(unique_pairs.get(art.id, "tool"))[:128],
                            source=f"tool_execution_artifact:{art.id}"[:256],
                            acquired_at=art.created_at or now,
                            sha256=art.sha256,
                            retention="standard",
                            ref=f"/api/artifacts/{art.id}/raw"[:1024],
                            artifact_id=art.id,
                            metadata_json={"origin": "propose_finding"},
                        )
                        session.add(ev)
                        evidence_ids.append(ev.id)
                    await session.flush()

                finding = await propose_candidate_finding(
                    session,
                    engagement_id=engagement_id,
                    title=title,
                    severity=severity,
                    description=str(args.get("description") or "")[:20000],
                    asset_ids=asset_ids,
                    evidence_ids=evidence_ids,
                    intent_id=intent_id,
                    reproduction_steps=(str(args.get("reproduction_steps"))[:20000] if args.get("reproduction_steps") else None),
                    vuln_type=(str(args.get("vuln_type"))[:64] if args.get("vuln_type") else None),
                    remediation=(str(args.get("remediation"))[:20000] if args.get("remediation") else None),
                    actor=actor,
                )
                return {
                    "finding_id": finding.id,
                    "status": finding.status,
                    "asset_ids": asset_ids,
                    "evidence_ids": evidence_ids,
                }

            res = await run_write_tx(session_factory, _tx_find)
            await _write_only_trace(
                session_factory,
                name,
                {"title": title, "severity": severity},
                f"proposed candidate finding {res['finding_id']}",
                engagement_id,
                intent_id,
                session_id,
                run_id,
                worker_id,
            )
            if on_domain_change is not None:
                on_domain_change()
            return _json_result(res)

        if name == "search_worker_traces":
            query = str(args.get("query") or "").strip()
            if not query:
                return _json_result({"items": []})
            limit = min(20, max(1, int(args.get("limit") or 10)))
            if engagement_id is None:
                return _json_result({"items": [], "note": "standalone session has no task trace scope"})
            async def _q(session):
                rows = await search_traces_fts(
                    session, engagement_id, query, limit=limit, exclude_intent_id=intent_id
                )
                return [
                    {
                        "step_id": r.get("id"),
                        "intent_id": r.get("intent_id"),
                        "kind": r.get("kind"),
                        "tool_name": r.get("tool_name"),
                        "summary": redact_text(str(r.get("snippet") or r.get("summary") or ""))[:300],
                    }
                    for r in rows
                    if r.get("intent_id") != intent_id or intent_id is None
                ]

            rows = await run_read_tx(session_factory, _q)
            return _json_result({"items": rows})

        if name == "get_worker_trace":
            target_intent = str(args.get("intent_id") or intent_id or "").strip()
            if not target_intent:
                return _json_result({"error": "intent_id is required"}, is_error=True)

            async def _qt(session):
                intent = await session.get(Intent, target_intent)
                if intent is None or (engagement_id is not None and intent.engagement_id != engagement_id):
                    return None
                if engagement_id is None and session_id is not None:
                    # Standalone session cannot inspect task intents.
                    return None
                steps = list(
                    (
                        await session.execute(
                            select(WorkerStep)
                            .where(WorkerStep.intent_id == target_intent)
                            .order_by(WorkerStep.step_index.asc())
                            .limit(30)
                        )
                    ).scalars()
                )
                return [
                    {
                        "step_index": st.step_index,
                        "kind": st.kind,
                        "tool_name": st.tool_name,
                        "summary": redact_text(str(st.summary or ""))[:300],
                        "artifact_id": st.artifact_id,
                    }
                    for st in steps
                ]

            trace = await run_read_tx(session_factory, _qt)
            if trace is None:
                return _json_result({"error": "intent not found in this task"}, is_error=True)
            return _json_result({"intent_id": target_intent, "steps": trace})

        return _json_result({"error": f"unknown graph tool {name}"}, is_error=True)
    except Exception as exc:
        return _json_result({"error": redact_text(str(exc))[:600] or type(exc).__name__}, is_error=True)


async def _write_only_trace(
    session_factory: Any,
    name: str,
    args: dict,
    summary: str,
    engagement_id: str | None,
    intent_id: str | None,
    session_id: str | None,
    run_id: str | None,
    worker_id: str | None,
) -> None:
    """Persist a separate small trace row after the graph write commits."""

    async def _tx(s):
        await _add_trace_step(
            s,
            name=name,
            args=args,
            result_text=summary,
            engagement_id=engagement_id,
            intent_id=intent_id,
            session_id=session_id,
            run_id=run_id,
            worker_id=worker_id,
        )

    await run_write_tx(session_factory, _tx)


__all__ = ["GRAPH_TOOL_DEFS", "GRAPH_TOOL_NAMES", "execute_graph_tool"]
