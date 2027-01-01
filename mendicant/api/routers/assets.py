"""Asset graph query, manual anchor, and safe import REST routes."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile as StarletteUploadFile

from mendicant.agents.scope import EngagementScope
from mendicant.api.deps import (
    get_session_factory,
    paginated_envelope,
    pagination_params,
    write_audit,
)
from mendicant.api.errors import APIError
from mendicant.api.schemas.assets import AssetPatch, EngagementAssetScopePatch, TaskAssetCreate
from mendicant.db.models import (
    AssetEdge,
    AssetNode,
    Engagement,
    EngagementAsset,
    Fact,
    FactAsset,
    Finding,
    FindingAsset,
    Intent,
    IntentAsset,
    TrafficInteraction,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.events.outbox import record_event
from mendicant.graphs.asset import upsert_asset
from mendicant.traffic.importer import import_assets_to_graph
from mendicant.traffic.parsers import SUPPORTED_FORMATS, parse_content, sniff_format

router = APIRouter()

MAX_IMPORT_BYTES = 50 * 1024 * 1024


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _escape_like(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _asset_brief(a: AssetNode) -> dict[str, Any]:
    return {
        "id": a.id,
        "node_type": a.node_type,
        "value": a.value,
        "label": a.value,
        "company": a.company,
        "in_scope": bool(a.in_scope),
        "last_seen_at": _iso(a.last_seen_at),
    }


def _hosts_for_asset(node: AssetNode) -> set[str]:
    val = node.value or ""
    hosts: set[str] = set()
    if "://" in val:
        try:
            h = urlsplit(val).hostname
            if h:
                hosts.add(h.lower())
        except ValueError:
            pass
    elif node.node_type in ("ip", "domain", "host", "subdomain", "root_domain"):
        hosts.add(val.lower())
    elif ":" in val:
        hosts.add(val.rsplit(":", 1)[0].strip("[]").lower())
    return hosts


@router.post("/api/assets/import")
async def import_assets(
    request: Request,
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    ctype = (request.headers.get("content-type") or "").lower()
    length_hdr = request.headers.get("content-length")
    if length_hdr and length_hdr.isdigit() and int(length_hdr) > MAX_IMPORT_BYTES:
        raise APIError(413, "import_too_large", "Import exceeds the 50 MiB upload limit")

    task_id: str | None = None
    company = ""
    fmt = ""
    content: bytes | str = b""
    filename = ""

    if ctype.startswith("multipart/form-data"):
        form = await request.form()
        raw_task = form.get("task_id")
        raw_company = form.get("company")
        raw_fmt = form.get("format")
        task_id = str(raw_task) if raw_task else None
        company = str(raw_company) if raw_company is not None else ""
        fmt = str(raw_fmt or "").strip().lower()
        upload = form.get("file")
        if upload is None:
            for value in form.values():
                if isinstance(value, StarletteUploadFile):
                    upload = value
                    break
        if isinstance(upload, StarletteUploadFile):
            filename = upload.filename or ""
            raw = await upload.read(MAX_IMPORT_BYTES + 1)
            if len(raw) > MAX_IMPORT_BYTES:
                raise APIError(413, "import_too_large", "Import exceeds the 50 MiB upload limit")
            content = raw
        else:
            content = str(upload or "")
    else:
        try:
            body = await request.json()
        except Exception as exc:
            raise APIError(400, "invalid_json", "Expected JSON body or multipart file upload") from exc
        if not isinstance(body, dict):
            raise APIError(400, "invalid_json", "Import body must be a JSON object")
        task_id = body.get("task_id")
        company = str(body.get("company") or "")
        fmt = str(body.get("format") or "").strip().lower()
        content = body.get("content") or ""
        filename = str(body.get("filename") or "")

    if not fmt:
        fmt = sniff_format(content, filename) or ""
    if fmt not in SUPPORTED_FORMATS:
        raise APIError(400, "unsupported_format", f"format must be one of {sorted(SUPPORTED_FORMATS)}")

    async def _task_scope(session: AsyncSession) -> EngagementScope | None:
        if not task_id:
            return None
        eng = await session.get(Engagement, task_id)
        if eng is None:
            raise APIError(404, "task_not_found", "Task not found")
        sc_dict = dict(eng.scope_json or {})
        rule_keys = ("allowed_networks", "allowed_domains", "denied_targets", "allowed_ports", "starts_at", "ends_at")
        if not any(sc_dict.get(k) for k in rule_keys):
            return None
        try:
            return EngagementScope.from_dict(sc_dict)
        except ValueError as exc:
            raise APIError(400, "invalid_task_scope", str(exc)) from exc

    scope = await run_read_tx(session_factory, _task_scope)
    try:
        parsed = parse_content(fmt, content)
    except ValueError as exc:
        raise APIError(400, "invalid_import", str(exc)) from exc

    try:
        imported = await import_assets_to_graph(
            session_factory,
            parsed,
            engagement_id=task_id,
            company=company,
            scope=scope,
        )
    except ValueError as exc:
        raise APIError(400, "invalid_import", str(exc)) from exc

    async def _audit_import(session):
        await write_audit(
            session,
            action="asset.imported",
            actor=getattr(request.state, "user", {}).get("username", "admin"),
            target_type="engagement" if task_id else "company",
            target_id=task_id or company[:64] or "global",
            diff={
                "task_id": task_id,
                "format": fmt,
                "created_assets": imported.get("created_assets"),
                "updated_assets": imported.get("updated_assets"),
                "edges_created": imported.get("edges_created"),
                "skipped_out_of_scope": imported.get("skipped_out_of_scope"),
            },
        )

    try:
        await run_write_tx(session_factory, _audit_import)
    except Exception:  # noqa: BLE001 - import already committed
        import logging

        logging.getLogger(__name__).warning("audit failed for asset.imported", exc_info=True)
    return imported


@router.get("/api/assets")
async def list_assets(
    company: str | None = None,
    node_type: str | None = None,
    in_scope: bool | None = None,
    q: str | None = None,
    task_id: str | None = None,
    page: tuple[int, int] = Depends(pagination_params),
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    limit, offset = page
    scoped_tid = task_id.strip() if task_id and task_id.strip() and task_id.strip() != "all" else None
    is_standalone = scoped_tid == "standalone"

    async def _q(session: AsyncSession):
        conds = []
        if company:
            conds.append(AssetNode.company == company)
        if node_type:
            conds.append(AssetNode.node_type == node_type)
        if q:
            conds.append(AssetNode.value.ilike(f"%{_escape_like(q)}%", escape="\\"))

        use_membership = bool(scoped_tid and not is_standalone)
        base_stmt = select(AssetNode)
        count_stmt = select(func.count()).select_from(AssetNode)
        if use_membership:
            base_stmt = base_stmt.join(EngagementAsset, EngagementAsset.asset_node_id == AssetNode.id)
            count_stmt = count_stmt.join(EngagementAsset, EngagementAsset.asset_node_id == AssetNode.id)
            conds.append(EngagementAsset.engagement_id == scoped_tid)
            if in_scope is not None:
                conds.append(EngagementAsset.in_scope.is_(in_scope))
        else:
            if is_standalone:
                conds.append(AssetNode.id.not_in(select(EngagementAsset.asset_node_id)))
            if in_scope is not None:
                conds.append(AssetNode.in_scope.is_(in_scope))

        total = int((await session.execute(count_stmt.where(*conds))).scalar_one())
        rows = (
            await session.execute(
                base_stmt.where(*conds).order_by(AssetNode.last_seen_at.desc(), AssetNode.id.asc()).limit(limit).offset(offset)
            )
        ).scalars().all()

        ea_scope_map: dict[str, bool] = {}
        if use_membership and rows:
            ea_rows = (
                await session.execute(
                    select(EngagementAsset.asset_node_id, EngagementAsset.in_scope).where(
                        EngagementAsset.engagement_id == scoped_tid,
                        EngagementAsset.asset_node_id.in_([r.id for r in rows]),
                    )
                )
            ).all()
            ea_scope_map = {r[0]: bool(r[1]) for r in ea_rows}

        items = []
        for a in rows:
            eff_scope = ea_scope_map.get(a.id, bool(a.in_scope)) if use_membership else bool(a.in_scope)
            item = {**_asset_brief(a), "in_scope": eff_scope, "asset_global_in_scope": bool(a.in_scope), "metadata": a.metadata_json, "source_intent_id": a.source_intent_id}
            if scoped_tid and not is_standalone:
                item["task_id"] = scoped_tid
                item["engagement_id"] = scoped_tid
            items.append(item)
        return items, total

    items, total = await run_read_tx(session_factory, _q)
    return paginated_envelope(items, total, limit, offset)


@router.get("/api/search")
async def global_search(q: str = "", limit: int = 20, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    limit = max(1, min(int(limit), 50))
    pattern = f"%{_escape_like(q.strip())}%"

    async def _q(session: AsyncSession):
        if not q.strip():
            return [], [], []
        assets = list((await session.execute(select(AssetNode).where(AssetNode.value.ilike(pattern, escape="\\")).limit(limit))).scalars().all())
        facts = list((await session.execute(select(Fact).where(Fact.retracted_at.is_(None), Fact.statement.ilike(pattern, escape="\\")).limit(limit))).scalars().all())
        findings = list((await session.execute(select(Finding).where(Finding.title.ilike(pattern, escape="\\")).limit(limit))).scalars().all())
        return (
            [_asset_brief(a) for a in assets],
            [{"id": f.id, "engagement_id": f.engagement_id, "statement": f.statement, "summary": f.summary} for f in facts],
            [{"id": f.id, "title": f.title, "severity": f.severity, "status": f.status, "engagement_id": f.engagement_id} for f in findings],
        )

    assets, facts, findings = await run_read_tx(session_factory, _q)
    return {"query": q, "assets": assets, "facts": facts, "findings": findings}


@router.get("/api/assets/{asset_id}")
async def get_asset(
    asset_id: str,
    engagement_id: str | None = None,
    session_factory=Depends(get_session_factory),
) -> dict[str, Any]:
    async def _q(session: AsyncSession):
        node = await session.get(AssetNode, asset_id)
        if node is None:
            raise APIError(404, "asset_not_found", "Asset not found")
        edges = list(
            (
                await session.execute(
                    select(AssetEdge).where(or_(AssetEdge.src_id == asset_id, AssetEdge.dst_id == asset_id))
                )
            ).scalars().all()
        )
        parent_edges = [
            {"id": e.id, "src_id": e.src_id, "dst_id": e.dst_id, "edge_type": e.edge_type, "source": "parent" if e.dst_id == asset_id else "child"}
            for e in edges if e.dst_id == asset_id
        ]
        child_edges = [
            {"id": e.id, "src_id": e.src_id, "dst_id": e.dst_id, "edge_type": e.edge_type}
            for e in edges if e.src_id == asset_id
        ]
        all_edges = [{"id": e.id, "src_id": e.src_id, "dst_id": e.dst_id, "edge_type": e.edge_type} for e in edges]

        i_conds = [IntentAsset.asset_node_id == asset_id]
        f_conds = [FactAsset.asset_node_id == asset_id]
        fd_conds = [FindingAsset.asset_node_id == asset_id]
        if engagement_id:
            i_conds.append(Intent.engagement_id == engagement_id)
            f_conds.append(Fact.engagement_id == engagement_id)
            fd_conds.append(Finding.engagement_id == engagement_id)
        intents = (
            await session.execute(select(Intent).join(IntentAsset, IntentAsset.intent_id == Intent.id).where(*i_conds))
        ).scalars().all()
        facts = (
            await session.execute(select(Fact).join(FactAsset, FactAsset.fact_id == Fact.id).where(*f_conds))
        ).scalars().all()
        findings = (
            await session.execute(select(Finding).join(FindingAsset, FindingAsset.finding_id == Finding.id).where(*fd_conds))
        ).scalars().all()

        hosts = _hosts_for_asset(node)
        traffic = (
            list(
                (
                    await session.execute(
                        select(TrafficInteraction)
                        .where(TrafficInteraction.host.in_(hosts))
                        .order_by(TrafficInteraction.id.desc())
                        .limit(20)
                    )
                ).scalars().all()
            )
            if hosts else []
        )
        ea_rows = list((await session.execute(select(EngagementAsset).where(EngagementAsset.asset_node_id == asset_id))).scalars().all())
        return {
            **_asset_brief(node),
            "metadata": node.metadata_json,
            "source_intent_id": node.source_intent_id,
            "parent_edges": parent_edges,
            "child_edges": child_edges,
            "edges": all_edges,
            "engagement_memberships": [
                {"engagement_id": r.engagement_id, "task_id": r.engagement_id, "in_scope": bool(r.in_scope), "source": r.source}
                for r in ea_rows
            ],
            "linked": {
                "intents": [{"id": i.id, "title": i.instruction[:120], "instruction": i.instruction, "status": i.status, "engagement_id": i.engagement_id} for i in intents],
                "facts": [{"id": f.id, "title": (f.summary or f.statement)[:120], "statement": f.statement, "engagement_id": f.engagement_id} for f in facts],
                "findings": [{"id": f.id, "title": f.title, "status": f.status, "severity": f.severity, "engagement_id": f.engagement_id} for f in findings],
            },
            "recent_traffic": [
                {
                    "id": t.id, "method": t.method, "scheme": t.scheme, "host": t.host,
                    "port": t.port, "path": t.path, "status_code": t.status_code,
                    "engagement_id": t.engagement_id, "created_at": _iso(t.created_at),
                }
                for t in traffic
            ],
        }

    return await run_read_tx(session_factory, _q)


@router.patch("/api/assets/{asset_id}")
async def patch_asset(asset_id: str, body: AssetPatch, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    changes = body.model_dump(exclude_unset=True)

    async def _tx(session: AsyncSession):
        node = await session.get(AssetNode, asset_id)
        if node is None:
            raise APIError(404, "asset_not_found", "Asset not found")
        before = {"company": node.company, "in_scope": bool(node.in_scope), "notes": (node.metadata_json or {}).get("notes")}
        if "company" in changes and changes["company"] is not None:
            node.company = changes["company"]
        if "in_scope" in changes and changes["in_scope"] is not None:
            node.in_scope = bool(changes["in_scope"])
        if "notes" in changes:
            meta = dict(node.metadata_json or {})
            meta["notes"] = changes["notes"]
            node.metadata_json = meta
        await session.flush()
        after = {"company": node.company, "in_scope": bool(node.in_scope), "notes": (node.metadata_json or {}).get("notes")}
        await write_audit(session, action="asset.updated", target_type="asset", target_id=node.id, diff={"before": before, "after": after})
        await record_event(
            session, "asset.upserted", payload={"asset_id": node.id, "node_type": node.node_type, "value": node.value, "company": node.company, "in_scope": node.in_scope}
        )
        return {**_asset_brief(node), "metadata": node.metadata_json}

    return await run_write_tx(session_factory, _tx)


@router.post("/api/tasks/{task_id}/assets")
async def add_task_asset(task_id: str, body: TaskAssetCreate, session_factory=Depends(get_session_factory)) -> dict[str, Any]:
    async def _tx(session: AsyncSession):
        task = await session.get(Engagement, task_id)
        if task is None:
            raise APIError(404, "task_not_found", "Task not found")
        if body.asset_id:
            node = await session.get(AssetNode, body.asset_id)
            if node is None:
                raise APIError(404, "asset_not_found", "Asset not found")
        else:
            if not body.node_type or not body.value:
                raise APIError(400, "asset_required", "Provide asset_id or node_type and value")
            try:
                node = await upsert_asset(
                    session, body.node_type, body.value, company=task.company or "",
                    engagement_id=task_id, anchor_to_engagement=False, in_scope=body.in_scope,
                )
            except ValueError as exc:
                raise APIError(400, "invalid_asset", str(exc)) from exc
        now = datetime.now(timezone.utc)
        await session.execute(
            sqlite_insert(EngagementAsset)
            .values(
                engagement_id=task_id,
                asset_node_id=node.id,
                source="manual",
                in_scope=bool(body.in_scope),
                first_seen_at=now,
            )
            .on_conflict_do_update(
                index_elements=["engagement_id", "asset_node_id"],
                set_={"in_scope": bool(body.in_scope), "source": "manual"},
            )
        )
        node.in_scope = bool(body.in_scope)
        await session.flush()
        await record_event(
            session, "asset.upserted", engagement_id=task_id,
            payload={"asset_id": node.id, "node_type": node.node_type, "value": node.value, "company": node.company, "in_scope": bool(body.in_scope)},
        )
        await write_audit(session, action="asset.anchored", target_type="asset", target_id=node.id, diff={"task_id": task_id, "in_scope": bool(body.in_scope)})
        return {**_asset_brief(node), "task_id": task_id, "engagement_id": task_id, "in_scope": bool(body.in_scope)}

    return await run_write_tx(session_factory, _tx)

@router.patch("/api/tasks/{task_id}/assets/{asset_id}")
async def patch_engagement_asset_scope(
    task_id: str, asset_id: str, body: EngagementAssetScopePatch, session_factory=Depends(get_session_factory)
) -> dict[str, Any]:
    """Update only an existing assessment-to-asset membership scope flag.

    Never touches the global AssetNode.in_scope flag shared with other
    assessments and never creates or moves memberships.
    """

    async def _tx(session: AsyncSession):
        task = await session.get(Engagement, task_id)
        if task is None:
            raise APIError(404, "task_not_found", "Task not found")
        node = await session.get(AssetNode, asset_id)
        if node is None:
            raise APIError(404, "asset_not_found", "Asset not found")
        ea = await session.get(EngagementAsset, {"engagement_id": task_id, "asset_node_id": asset_id})
        if ea is None:
            raise APIError(404, "engagement_asset_not_found", "Asset is not associated with this assessment", {"task_id": task_id, "asset_id": asset_id})
        before = bool(ea.in_scope)
        ea.in_scope = bool(body.in_scope)
        await session.flush()
        await write_audit(
            session,
            action="asset.engagement_scope_updated",
            target_type="asset",
            target_id=asset_id,
            diff={"task_id": task_id, "before": before, "after": bool(ea.in_scope)},
        )
        await record_event(
            session,
            "asset.engagement_scope_updated",
            engagement_id=task_id,
            payload={"task_id": task_id, "asset_id": asset_id, "in_scope": bool(ea.in_scope)},
        )
        return {
            **_asset_brief(node),
            "in_scope": bool(ea.in_scope),
            "asset_global_in_scope": bool(node.in_scope),
            "task_id": task_id,
            "engagement_id": task_id,
        }

    return await run_write_tx(session_factory, _tx)
