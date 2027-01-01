"""Two database graphs (asset graph + exploration graph) on SQLite/SQLAlchemy."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, inspect, select

from mendicant.db.assets import upsert_edge, upsert_node
from mendicant.db.base import make_engine
from mendicant.db.graph import (
    GraphScopeError,
    anchor_nodes,
    asset_coverage,
    asset_subgraph,
    exploration_descendants,
    link_nodes,
    lineage_subgraph,
    record_fact,
    search_facts,
)
from mendicant.db.intent_queue import claim_intent
from mendicant.db.migrate import upgrade_database
from mendicant.db.models import (
    AssetNode,
    Base,
    ExplorationEdge,
    Fact,
    Goal,
    Intent,
)


@pytest.mark.asyncio
async def test_wal_and_foreign_keys_enabled_per_connection(migrated_db_url):
    engine = make_engine(migrated_db_url)
    try:
        async with engine.connect() as conn:
            jm = (await conn.exec_driver_sql("PRAGMA journal_mode")).scalar_one()
            fk = (await conn.exec_driver_sql("PRAGMA foreign_keys")).scalar_one()
            bt = (await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar_one()
        assert str(jm).lower() == "wal"
        assert int(fk) == 1
        assert int(bt) >= 10000
    finally:
        await engine.dispose()


def test_alembic_baseline_matches_metadata(tmp_path):
    db_file = tmp_path / "fresh.db"
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    upgrade_database(url)

    import asyncio

    async def _inspect():
        eng = make_engine(url)
        try:
            async with eng.connect() as conn:
                tables = await conn.run_sync(
                    lambda sync_conn: set(inspect(sync_conn).get_table_names())
                )
        finally:
            await eng.dispose()
        return tables

    tables = asyncio.run(_inspect())
    regular_tables = {
        t
        for t in tables
        if not t.startswith(("facts_fts", "worker_steps_fts", "findings_fts"))
    }
    assert set(Base.metadata.tables.keys()) == regular_tables - {"alembic_version"}


@pytest.mark.asyncio
async def test_two_graph_lineage_anchors_and_coverage(session_factory):
    async with session_factory() as session:
        from mendicant.agents.evidence import open_engagement, propose_finding
        from mendicant.agents.evidence import record_evidence

        eng_a = await open_engagement(session, name="graph-a")
        eng_b = await open_engagement(session, name="graph-b")

        # Asset graph: domain -> subdomain -> ip -> service
        root = await upsert_node(session, "domain", "acme.test")
        sub = await upsert_node(session, "subdomain", "app.acme.test")
        ip = await upsert_node(session, "host", "10.10.0.5")
        svc = await upsert_node(session, "service", "https://app.acme.test:443")
        await upsert_edge(session, root.id, sub.id, "has_subdomain")
        await upsert_edge(session, sub.id, ip.id, "resolves_to")
        await upsert_edge(session, ip.id, svc.id, "exposes")
        await session.flush()

        goal = Goal(title="Assess web app", status="active")
        session.add(goal)
        await session.flush()

        i1 = Intent(instruction="Enumerate app.acme.test", status="completed", engagement_id=eng_a.id, goal_id=goal.id)
        i2 = Intent(instruction="Test parameter tampering", status="completed", engagement_id=eng_a.id, goal_id=goal.id)
        session.add_all([i1, i2])
        await session.flush()

        f1 = await record_fact(
            session, engagement_id=eng_a.id, statement="Host 10.10.0.5 serves HTTP 200 on 443",
            source_intent_id=i1.id, asset_ids=[ip.id, sub.id], summary="HTTP 200 on 443",
        )
        f2 = await record_fact(
            session, engagement_id=eng_a.id, statement="Endpoint reflects query parameter q unencoded",
            source_intent_id=i2.id, summary="Reflected parameter q",
        )
        finding = await propose_finding(session, engagement_id=eng_a.id, title="Reflected XSS on q", severity="high")
        await anchor_nodes(session, "intent", i1.id, [sub.id, ip.id])
        await anchor_nodes(session, "finding", finding.id, [ip.id])
        await record_evidence(
            session, engagement_id=eng_a.id, tool_name="curl", content="proof", source="fixture://t", finding_id=finding.id
        )
        await session.flush()

        await link_nodes(session, engagement_id=eng_a.id, src_type="goal", src_id=goal.id, dst_type="intent", dst_id=i1.id, relation="spawns")
        await link_nodes(session, engagement_id=eng_a.id, src_type="intent", src_id=i1.id, dst_type="fact", dst_id=f1.id, relation="yields")
        await link_nodes(session, engagement_id=eng_a.id, src_type="intent", src_id=i2.id, dst_type="fact", dst_id=f2.id, relation="yields")
        await link_nodes(session, engagement_id=eng_a.id, src_type="fact", src_id=f1.id, dst_type="fact", dst_id=f2.id, relation="derived_from")
        await link_nodes(session, engagement_id=eng_a.id, src_type="fact", src_id=f2.id, dst_type="finding", dst_id=finding.id, relation="proves")

        # Idempotent duplicate edge does not create a duplicate row.
        await link_nodes(session, engagement_id=eng_a.id, src_type="fact", src_id=f2.id, dst_type="finding", dst_id=finding.id, relation="proves")
        await session.commit()

        subg = await lineage_subgraph(session, eng_a.id)
        types = {n["type"] for n in subg["nodes"]}
        assert types == {"goal", "intent", "fact", "finding"}
        edge_count = (await session.execute(select(func.count()).select_from(ExplorationEdge))).scalar_one()
        assert edge_count == 5

        # Recursive CTE across lineage chain: i1 -> f1 (d1) -> f2 (d2) -> finding (d3)
        desc = await exploration_descendants(session, engagement_id=eng_a.id, start_type="intent", start_id=i1.id)
        desc_map = {(d["node_type"], d["node_id"]): d["depth"] for d in desc}
        assert desc_map[('fact', f1.id)] == 1
        assert desc_map[("fact", f2.id)] == 2
        assert desc_map[("finding", finding.id)] == 3

        # Recursive CTE across asset graph: domain -> subdomain -> host -> service
        assets_tree = await asset_subgraph(session, root.id)
        by_type = {a["node_type"]: a["depth"] for a in assets_tree}
        assert by_type == {"subdomain": 1, "host": 2, "service": 3}

        cov = await asset_coverage(session, eng_a.id)
        assert cov["total_anchored_assets"] == 2  # sub and ip
        assert cov["tested_assets"] == 2
        assert cov["assets"][ip.id]["finding_count"] == 1
        assert cov["assets"][ip.id]["fact_count"] == 1
        assert cov["assets"][ip.id]["completed_intents"] == 1

        # Cross-engagement lineage link refused.
        foreign_fact = await record_fact(session, engagement_id=eng_b.id, statement="Other engagement fact")
        await session.commit()
        with pytest.raises(GraphScopeError):
            await link_nodes(
                session, engagement_id=eng_a.id, src_type="fact", src_id=f1.id,
                dst_type="fact", dst_id=foreign_fact.id, relation="derived_from",
            )
        await session.rollback()


@pytest.mark.asyncio
async def test_fact_fts5_search_and_trigger_sync(session_factory):
    from mendicant.agents.evidence import open_engagement

    async with session_factory() as session:
        eng = await open_engagement(session, name="fts-eng")
        f1 = await record_fact(session, engagement_id=eng.id, statement="Kerberoasting service account svc-sql vulnerable")
        f2 = await record_fact(session, engagement_id=eng.id, statement="TLS certificate expires next year", summary="TLS note")
        await session.commit()
        eng_id = eng.id
        f1_id, f2_id = f1.id, f2.id

        hits = await search_facts(session, eng_id, "kerberoasting")
        assert [h.id for h in hits] == [f1_id]

        # Update summary: AFTER UPDATE trigger must re-index.
        row = await session.get(Fact, f2_id)
        row.summary = "Kerberos ticket expired"
        await session.commit()
        updated_hits = await search_facts(session, eng_id, "kerberos")
        assert f2_id in {h.id for h in updated_hits}

        # Delete row: AFTER DELETE trigger must remove from index.
        await session.delete(row)
        await session.commit()
        after_del = await search_facts(session, eng_id, "kerberos")
        assert f2_id not in {h.id for h in after_del}
        assert all(h.id != f2_id for h in await search_facts(session, eng_id, "kerberos"))

        # Engagement isolation in search.
        assert await search_facts(session, "00000000-0000-0000-0000-000000000000", "kerberoasting") == []


@pytest.mark.asyncio
async def test_atomic_claim_concurrency_zero_duplicate_execution(session_factory):
    async with session_factory() as session:
        for i in range(80):
            session.add(Intent(instruction=f"job-{i}", status="queued", priority=i % 5, max_attempts=1, skill_tags=[], allowed_mcp_categories=[]))
        await session.commit()

    async def drain(worker_id: str) -> list[str]:
        claimed: list[str] = []
        while True:
            async with session_factory() as s:
                row = await claim_intent(s, worker_id)
            if row is None:
                break
            claimed.append(row.id)
        return claimed

    results = await asyncio.gather(*(drain(f"w-{i}") for i in range(16)))
    all_ids = [cid for sub in results for cid in sub]
    assert len(all_ids) == 80
    assert len(set(all_ids)) == 80  # zero double-claims under concurrency

    # Category-filtered claims via json_each never claim other categories.
    async with session_factory() as session:
        for i in range(12):
            session.add(Intent(instruction=f"recon-{i}", status="queued", allowed_mcp_categories=["recon"], skill_tags=[]))
        for i in range(12):
            session.add(Intent(instruction=f"web-{i}", status="queued", allowed_mcp_categories=["web"], skill_tags=[]))
        await session.commit()

    async def drain_recon(worker_id: str):
        out = []
        while True:
            async with session_factory() as s:
                row = await claim_intent(s, worker_id, categories=["recon"])
            if row is None:
                break
            out.append(row)
        return out

    recon_claims = [r for sub in await asyncio.gather(*(drain_recon(f"rw-{i}") for i in range(6))) for r in sub]
    assert len(recon_claims) == 12
    for r in recon_claims:
        assert "recon" in r.allowed_mcp_categories and "web" not in r.allowed_mcp_categories


@pytest.mark.asyncio
async def test_concurrent_asset_upsert_json_patch_merge(session_factory):
    async def write_meta(i: int):
        async with session_factory() as s:
            await upsert_node(s, "host", "10.10.0.99", metadata={f"k{i}": i})
            await s.commit()

    await asyncio.gather(*(write_meta(i) for i in range(12)))
    async with session_factory() as s:
        rows = (await s.execute(select(AssetNode).where(AssetNode.value == "10.10.0.99"))).scalars().all()
        assert len(rows) == 1
        assert all(rows[0].metadata_json[f"k{i}"] == i for i in range(12))
