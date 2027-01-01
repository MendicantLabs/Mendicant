"""Bounded-chunk import of parsed scan/asset records into the asset graph."""

from __future__ import annotations

from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.agents.scope import EngagementScope
from mendicant.db.models import AssetEdge, AssetNode, EngagementAsset
from mendicant.db.tx import run_write_tx
from mendicant.events.outbox import record_event
from mendicant.graphs.asset import link_asset_edge, normalize_asset, upsert_asset
from mendicant.traffic.parsers import ParseResult, _key

CHUNK_SIZE = 200


def _in_scope_for(node_type: str, canonical: str, meta: dict, scope: EngagementScope | None) -> bool:
    if scope is None:
        return True
    try:
        if node_type == "port" and ":" not in canonical and meta.get("parent_host"):
            return scope.allows(f"{meta['parent_host']}:{canonical}")
        return bool(scope.allows(canonical))
    except Exception:
        return False


async def import_assets_to_graph(
    session_factory,
    parsed_records: Any,
    *,
    engagement_id: str | None = None,
    company: str = "",
    scope: EngagementScope | None = None,
) -> dict[str, Any]:
    parse_warnings: list[str] = []
    extra_links: list[tuple[str, str, str]] = []
    if isinstance(parsed_records, ParseResult):
        raw_records = parsed_records.records
        parse_warnings = list(parsed_records.warnings)
        extra_links = list(parsed_records.links)
    elif isinstance(parsed_records, tuple) and len(parsed_records) == 2 and isinstance(parsed_records[1], list):
        raw_records = list(parsed_records[0])
        parse_warnings = [str(w) for w in parsed_records[1]]
    else:
        raw_records = list(parsed_records or [])

    warnings = parse_warnings
    key_map: dict[str, tuple[str, str, str]] = {}
    canon_records: dict[tuple[str, str, str], tuple[str, str, dict, bool]] = {}
    link_specs: list[tuple[tuple[str, str, str], tuple[str, str, str], str]] = []

    def _ingest_link(src_ref: str, dst_ref: str, edge_type: str) -> None:
        extra_links.append((str(src_ref), str(dst_ref), str(edge_type)))

    for idx, rec in enumerate(raw_records):
        if not isinstance(rec, dict):
            warnings.append(f"record {idx}: expected dict")
            continue
        ntype = str(rec.get("node_type") or rec.get("type") or "")
        raw_val = rec.get("value")
        if raw_val is None or not str(raw_val).strip():
            warnings.append(f"record {idx}: missing value")
            continue
        try:
            canonical = normalize_asset(ntype, str(raw_val))
        except Exception as exc:
            warnings.append(f"record {idx}: invalid asset value skipped ({type(exc).__name__})")
            continue
        comp = company or str(rec.get("company") or "")
        meta = dict(rec.get("metadata") or {})
        in_scope = _in_scope_for(ntype, canonical, meta, scope)
        tup = (comp, ntype, canonical)
        if tup not in canon_records:
            canon_records[tup] = (ntype, canonical, meta, in_scope)
        rec_key = str(rec.get("key") or _key(ntype, str(raw_val)))
        key_map[rec_key] = tup
        key_map[_key(ntype, str(raw_val))] = tup
        for link in rec.get("links") or []:
            if isinstance(link, (list, tuple)) and len(link) == 3:
                _ingest_link(str(link[0]), str(link[1]), str(link[2]))

    # Register all record keys before resolving links so cross-chunk links resolve.
    for src_ref, dst_ref, edge_type in extra_links:
        src_tup = key_map.get(src_ref)
        dst_tup = key_map.get(dst_ref)
        if src_tup and dst_tup and edge_type:
            link_specs.append((src_tup, dst_tup, edge_type[:64]))
        elif src_ref or dst_ref:
            warnings.append(f"dangling import link skipped ({src_ref} -> {dst_ref})")
    # Deduplicate link triples while preserving order.
    seen_links: set[tuple[tuple[str, str, str], tuple[str, str, str], str]] = set()
    unique_links = []
    for spec in link_specs:
        if spec not in seen_links:
            seen_links.add(spec)
            unique_links.append(spec)
    link_specs = unique_links

    items = list(canon_records.items())
    tuple_to_id: dict[tuple[str, str, str], str] = {}
    created = 0
    updated = 0
    skipped_out = 0
    seen_tuples: set[tuple[str, str, str]] = set()

    for start in range(0, len(items), CHUNK_SIZE):
        chunk = items[start : start + CHUNK_SIZE]
        chunk_tuples = [tup for tup, _ in chunk]

        async def _tx(
            session: AsyncSession,
            _chunk=chunk,
            _tuples=chunk_tuples,
        ) -> tuple[int, int, int, dict]:
            comps = {t[0] for t in _tuples}
            ntypes = {t[1] for t in _tuples}
            wanted = set(_tuples)
            existing_rows = (
                await session.execute(
                    select(AssetNode.company, AssetNode.node_type, AssetNode.value).where(
                        AssetNode.company.in_(comps), AssetNode.node_type.in_(ntypes)
                    )
                )
            ).all()
            existing_tuples = {(r[0], r[1], r[2]) for r in existing_rows if (r[0], r[1], r[2]) in wanted}
            c_new = 0
            c_upd = 0
            oos = 0
            local_ids: dict[tuple[str, str, str], str] = {}
            for tup, (ntype, canonical, meta, in_scope) in _chunk:
                comp = tup[0]
                node = await upsert_asset(
                    session,
                    ntype,
                    canonical,
                    company=comp,
                    metadata=meta,
                    in_scope=True,
                    engagement_id=None,
                    anchor_to_engagement=False,
                )
                local_ids[tup] = node.id
                is_created = tup not in existing_tuples and tup not in seen_tuples
                if is_created:
                    c_new += 1
                else:
                    c_upd += 1
                if not in_scope:
                    oos += 1
                if engagement_id:
                    await session.execute(
                        sqlite_insert(EngagementAsset)
                        .values(
                            engagement_id=engagement_id,
                            asset_node_id=node.id,
                            source="import",
                            in_scope=bool(in_scope),
                        )
                        .on_conflict_do_update(
                            index_elements=["engagement_id", "asset_node_id"],
                            set_={"in_scope": bool(in_scope), "source": "import"},
                        )
                    )
            return c_new, c_upd, oos, local_ids

        c_new, c_upd, oos, local_ids = await run_write_tx(session_factory, _tx)
        created += c_new
        updated += c_upd
        skipped_out += oos
        for tup in chunk_tuples:
            seen_tuples.add(tup)
        tuple_to_id.update(local_ids)

    # Ensure standalone (no engagement_id) imports do not emit a dangling event per row;
    # asset.upserted events already committed with engagement_id=None in upsert_asset.

    edges_created = 0
    for start in range(0, len(link_specs), CHUNK_SIZE):
        link_chunk = link_specs[start : start + CHUNK_SIZE]

        async def _link_tx(session: AsyncSession, _links=link_chunk) -> int:
            pairs = {(tuple_to_id[s], tuple_to_id[d], rel) for s, d, rel in _links if s in tuple_to_id and d in tuple_to_id}
            if not pairs:
                return 0
            conds = [
                and_(AssetEdge.src_id == s, AssetEdge.dst_id == d, AssetEdge.edge_type == rel)
                for s, d, rel in pairs
            ]
            existing = {
                (r[0], r[1], r[2])
                for r in (await session.execute(select(AssetEdge.src_id, AssetEdge.dst_id, AssetEdge.edge_type).where(or_(*conds)))).all()
            }
            added = 0
            for src_id, dst_id, rel in sorted(pairs - existing):
                await link_asset_edge(session, src_id, dst_id, rel)
                added += 1
            return added

        edges_created += await run_write_tx(session_factory, _link_tx)

    if engagement_id:
        # Summary audit event per completed import job (single short write tx).
        summary_payload = {
            "created_assets": created,
            "updated_assets": updated,
            "edges_created": edges_created,
            "skipped_out_of_scope": skipped_out,
        }

        async def _summary_tx(session: AsyncSession) -> None:
            await record_event(
                session,
                "asset.import_completed",
                engagement_id=engagement_id,
                payload=summary_payload,
            )

        await run_write_tx(session_factory, _summary_tx)

    return {
        "created_assets": created,
        "updated_assets": updated,
        "edges_created": edges_created,
        "skipped_out_of_scope": skipped_out,
        "warnings": warnings,
    }
