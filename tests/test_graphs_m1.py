"""Two-graph canonicalization, strict lineage, cycle CTEs, coverage, and FTS."""

from __future__ import annotations

import time

import pytest
import pytest_asyncio
from sqlalchemy import insert, select

from mendicant.db.graph import GraphScopeError, asset_coverage, asset_subgraph, exploration_descendants
from mendicant.db.models import (
    AssetEdge,
    AssetNode,
    Engagement,
    ExplorationEdge,
    Fact,
    Goal,
    Intent,
    TrafficInteraction,
    WorkerStep,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.graphs.asset import link_asset_edge, normalize_asset, upsert_asset
from mendicant.graphs.exploration import (
    asset_graph,
    coverage,
    create_fact,
    exploration_graph,
    link_lineage,
    retract_fact,
    search_facts_fts,
    search_traces_fts,
)
from mendicant.engine.claim import complete_intent


@pytest_asyncio.fixture
async def two_eng(session_factory):
    async def _tx(s):
        ea = Engagement(name="graph-task-A")
        eb = Engagement(name="graph-task-B")
        s.add_all([ea, eb])
        await s.flush()
        return ea.id, eb.id
    return await run_write_tx(session_factory, _tx)


def test_normalize_asset_vectors():
    assert normalize_asset("url", "http://Example.COM:80/a?x=1#frag") == "http://example.com/a?x=1"
    assert normalize_asset("url", "http://Example.com:80/") == "http://example.com"
    assert normalize_asset("url", "https://Example.com:443/Case/Path?q=OK#z") == "https://example.com/Case/Path?q=OK"
    assert normalize_asset("ip", "::ffff:10.0.0.1") == "10.0.0.1"
    assert normalize_asset("domain", "BÜCHER.DE.") == "xn--bcher-kva.de"
    assert normalize_asset("host", "Host1.") == "host1"
    assert normalize_asset("port", "00443") == "443"
    assert normalize_asset("port", "Example.COM:443") == "example.com:443"
    assert normalize_asset("service", " TCP/80 ") == "tcp/80"
    with pytest.raises(ValueError):
        normalize_asset("domain", "bad domain.com")
    with pytest.raises(ValueError):
        normalize_asset("domain", "127.0.0.1/24")
    with pytest.raises(ValueError):
        normalize_asset("port", "70000")
    with pytest.raises(ValueError):
        normalize_asset("credential", "x")


@pytest.mark.asyncio
async def test_cross_engagement_lineage_and_anchor_isolation(session_factory, two_eng):
    ea, eb = two_eng

    async def seed(s):
        fa = await create_fact(s, engagement_id=ea, statement="A fact")
        fb = await create_fact(s, engagement_id=eb, statement="B fact")
        gb_null = Goal(title="legacy null", engagement_id=None)
        s.add(gb_null)
        await s.flush()
        return fa.id, fb.id, gb_null.id

    fa, fb, gb_null = await run_write_tx(session_factory, seed)

    with pytest.raises(GraphScopeError):
        await run_write_tx(
            session_factory,
            lambda s: link_lineage(s, ea, "fact", fa, "fact", fb, "derived_from"),
        )
    with pytest.raises(GraphScopeError):
        await run_write_tx(
            session_factory,
            lambda s: link_lineage(s, ea, "goal", gb_null, "fact", fa, "spawns"),
        )
    async with session_factory() as s:
        cnt = (await s.execute(select(ExplorationEdge).where(ExplorationEdge.engagement_id == ea))).scalars().all()
        # Only create_fact's internal edges? create_fact without source_intent_id has 0 edges.
        assert cnt == []


@pytest.mark.asyncio
async def test_cycle_safe_ctes_and_exploration_graph_shape(session_factory, two_eng):
    ea, _ = two_eng

    async def seed(s):
        a1 = await upsert_asset(s, "domain", "cycle-a.example", anchor_to_engagement=False)
        a2 = await upsert_asset(s, "domain", "cycle-b.example", anchor_to_engagement=False)
        a3 = await upsert_asset(s, "domain", "cycle-c.example", anchor_to_engagement=False)
        await link_asset_edge(s, a1.id, a2.id, "resolves_to")
        await link_asset_edge(s, a2.id, a3.id, "resolves_to")
        await link_asset_edge(s, a3.id, a1.id, "resolves_to")
        i1 = Intent(engagement_id=ea, instruction="cycle root intent", status="queued")
        f1 = Fact(engagement_id=ea, statement="cycle fact one")
        f2 = Fact(engagement_id=ea, statement="cycle fact two")
        s.add_all([i1, f1, f2])
        await s.flush()
        await link_lineage(s, ea, "intent", i1.id, "fact", f1.id, "yields")
        await link_lineage(s, ea, "fact", f1.id, "fact", f2.id, "derived_from")
        await link_lineage(s, ea, "fact", f2.id, "intent", i1.id, "derived_from")
        return a1.id, i1.id

    aid, iid = await run_write_tx(session_factory, seed)

    async def q(s):
        t0 = time.monotonic()
        sub = await asset_subgraph(s, aid)
        desc = await exploration_descendants(s, engagement_id=ea, start_type="intent", start_id=iid)
        eg = await exploration_graph(s, ea, root_type="intent", root_id=iid)
        dt = time.monotonic() - t0
        return sub, desc, eg, dt

    sub, desc, eg, dt = await run_read_tx(session_factory, q)
    assert dt < 0.5
    assert len(sub) == 2 and aid not in {r["asset_id"] for r in sub}
    node_keys = {(n["type"], n["id"]) for n in eg["nodes"]}
    assert len(node_keys) == 3 and len(eg["nodes"]) == 3
    node_ids = {n["id"] for n in eg["nodes"]}
    assert all(e["src"] in node_ids and e["dst"] in node_ids for e in eg["edges"])
    assert all({"id", "type", "kind", "label", "data", "status"} <= set(n) for n in eg["nodes"])
    assert len(desc) == 2  # descendants exclude the start node even in a cycle


@pytest.mark.asyncio
async def test_exact_coverage_formula_and_retraction_and_traffic(session_factory, two_eng):
    ea, _ = two_eng

    async def seed(s):
        a1 = await upsert_asset(s, "ip", "10.30.0.1")
        a2 = await upsert_asset(s, "domain", "two.example.com")
        a3 = await upsert_asset(s, "domain", "three.example.com")
        # Explicit engagement_assets for A3 (untested denominator inclusion).
        from mendicant.db.models import EngagementAsset
        from sqlalchemy.dialects.sqlite import insert as sinsert

        await s.execute(sinsert(EngagementAsset).values(engagement_id=ea, asset_node_id=a3.id, source="manual", in_scope=True).on_conflict_do_nothing())
        await s.execute(sinsert(EngagementAsset).values(engagement_id=ea, asset_node_id=a1.id, source="manual", in_scope=True).on_conflict_do_nothing())
        i1 = Intent(engagement_id=ea, instruction="test a2", status="queued")
        s.add(i1)
        await s.flush()
        from mendicant.db.models import IntentAsset
        await s.execute(sinsert(IntentAsset).values(intent_id=i1.id, asset_node_id=a2.id).on_conflict_do_nothing())
        f1 = await create_fact(s, engagement_id=ea, statement="a1 tested", asset_ids=[a1.id])
        s.add(TrafficInteraction(engagement_id=ea, method="GET", scheme="http", host="two.example.com", port=80, path="/", req_headers={}, res_headers={}))
        return a1.id, a2.id, a3.id, f1.id, i1.id

    a1, a2, a3, f1, i1 = await run_write_tx(session_factory, seed)

    async def cov():
        async def _q(s):
            return await coverage(s, ea)
        return await run_read_tx(session_factory, _q)

    c = await cov()
    assert (c["in_scope_total"], c["tested_count"], c["in_progress_count"], c["untested_count"]) == (3, 1, 1, 1)
    assert c["coverage_pct"] == 33.3
    by_id = {a["asset_id"]: a for a in c["assets"]}
    assert by_id[a2]["state"] == "in_progress"
    assert by_id[a2]["traffic_count"] == 1

    # Complete A2's intent after claim-like running status.
    async def run_and_complete(s):
        from sqlalchemy import update
        await s.execute(update(Intent).where(Intent.id == i1).values(status="running"))
        assert await complete_intent(s, i1, "done") is True
        assert await complete_intent(s, i1, "again") is False
    await run_write_tx(session_factory, run_and_complete)
    c2 = await cov()
    assert c2["tested_count"] == 2 and c2["coverage_pct"] == 66.7

    # Out-of-scope explicit asset excluded from denominator and in out_of_scope.
    async def add_oos(s):
        ao = await upsert_asset(s, "ip", "203.0.113.9")
        from mendicant.db.models import EngagementAsset
        from sqlalchemy.dialects.sqlite import insert as sinsert
        await s.execute(sinsert(EngagementAsset).values(engagement_id=ea, asset_node_id=ao.id, source="import", in_scope=False).on_conflict_do_nothing())
        return ao.id
    ao = await run_write_tx(session_factory, add_oos)
    c3 = await cov()
    assert c3["in_scope_total"] == 3
    assert ao in [x["asset_id"] for x in c3["out_of_scope"]]

    # Retract A1's only fact -> A1 reverts to untested.
    async def retract(s):
        return await retract_fact(s, f1, reason="false positive")
    await run_write_tx(session_factory, retract)
    c4 = await cov()
    assert {x["asset_id"]: x for x in c4["assets"]}[a1]["state"] == "untested"
    assert c4["tested_count"] == 1

    # Legacy asset_coverage delegates with legacy dict shape.
    async def legacy(s):
        return await asset_coverage(s, ea)
    leg = await run_read_tx(session_factory, legacy)
    assert leg["total_anchored_assets"] == 3 and isinstance(leg["assets"], dict)
    ag = await run_read_tx(session_factory, lambda s: asset_graph(s, ea))
    assert "nodes" in ag and "edges" in ag


@pytest.mark.asyncio
async def test_safe_fts_queries_retraction_and_trace_isolation(session_factory, two_eng):
    ea, eb = two_eng

    async def seed(s):
        f_jp = await create_fact(s, engagement_id=ea, statement="日本語 診断 tokenalpha")
        f_q = await create_fact(s, engagement_id=ea, statement='quoted phrase tokenbeta here')
        fb = await create_fact(s, engagement_id=eb, statement="tokenalpha secretB")
        s.add_all([
            WorkerStep(engagement_id=ea, intent_id=None, step_index=1, kind="tool_result", summary="tracesecret commonword A"),
            WorkerStep(engagement_id=eb, intent_id=None, step_index=1, kind="tool_result", summary="tracesecret commonword B"),
        ])
        return f_jp.id, f_q.id, fb.id

    fjp, fq, fb = await run_write_tx(session_factory, seed)
    async with session_factory() as s:
        assert {f.id for f in await search_facts_fts(s, ea, "日本語")} == {fjp}
        assert {f.id for f in await search_facts_fts(s, ea, '"quote"')} == set()  # no matching word 'quote'
        assert {f.id for f in await search_facts_fts(s, ea, '"quoted"')} == {fq}
        assert (await search_facts_fts(s, ea, '" OR * NEAR( NOT')) == []
        assert (await search_facts_fts(s, ea, "'OR 1=1--")) == []
        tr = await search_traces_fts(s, ea, "tracesecret")
        assert len(tr) == 1 and tr[0]["engagement_id"] == ea
        excl = await search_traces_fts(s, ea, "tracesecret", exclude_intent_id="some-other")
        assert len(excl) == 1

    async def retract(s):
        return await retract_fact(s, fjp, reason="stale")
    await run_write_tx(session_factory, retract)
    async with session_factory() as s:
        # FTS row still exists (triggers mirror content), base SQL retraction filter hides it.
        assert (await search_facts_fts(s, ea, "tokenalpha")) == []
        assert (await search_facts_fts(s, ea, "tokenalpha", include_retracted=True))[0].id == fjp


@pytest.mark.asyncio
async def test_asset_subtree_10k_30k_benchmark_smoke(session_factory):
    import uuid

    async def _tx(s):
        node_rows = [{"id": str(uuid.uuid4()), "node_type": "ip", "value": f"10.99.{i // 256}.{i % 256}", "company": "bench", "in_scope": True, "metadata": {}} for i in range(10000)]
        for k in range(0, len(node_rows), 1000):
            await s.execute(insert(AssetNode), node_rows[k : k + 1000])
        ids = [r["id"] for r in node_rows]
        edge_rows = [{"id": str(uuid.uuid4()), "src_id": ids[i % 10000], "dst_id": ids[(i * 7 + 3) % 10000], "edge_type": f"link_{i // 10000}", "company": "bench", "metadata": {}} for i in range(30000)]
        for k in range(0, len(edge_rows), 1000):
            await s.execute(insert(AssetEdge), edge_rows[k : k + 1000])
        return ids[0]

    root_id = await run_write_tx(session_factory, _tx)
    from mendicant.graphs.exploration import asset_subtree

    async def _run(s):
        t0 = time.perf_counter()
        rows = await asset_subtree(s, root_id, max_depth=8)
        return len(rows), (time.perf_counter() - t0) * 1000

    count, ms = await run_read_tx(session_factory, _run)
    print(f"ASSET_CTE_10K nodes_returned={count} elapsed_ms={ms:.2f}")
    assert ms < 2000


@pytest.mark.asyncio
async def test_upsert_asset_preserves_first_raw_value_and_merges_metadata(session_factory):
    async def _tx(s):
        n1 = await upsert_asset(s, "domain", "Example.COM", company="raw-co", metadata={"a": 1})
        n2 = await upsert_asset(s, "domain", "example.com.", company="raw-co", metadata={"b": 2, "raw_value": "SHOULD_NOT_OVERWRITE"})
        return n1.id, n2.id, n2.value, dict(n2.metadata_json)
    id1, id2, value, meta = await run_write_tx(session_factory, _tx)
    assert id1 == id2 and value == "example.com"
    assert meta["raw_value"] == "Example.COM" and meta["a"] == 1 and meta["b"] == 2
