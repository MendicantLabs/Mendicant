"""ORM/repository behavior checks for M0 schema extensions."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from mendicant.agents.evidence import open_engagement
from mendicant.db.assets import upsert_node
from mendicant.db.graph import lineage_subgraph, record_fact, search_facts
from mendicant.db.models import ASSET_NODE_TYPES, AssetNode, Fact


def test_asset_node_types_match_prd_and_company_upsert():
    assert ASSET_NODE_TYPES == (
        "root_domain",
        "subdomain",
        "domain",
        "ip",
        "host",
        "port",
        "service",
        "app",
        "endpoint",
        "url",
    )


@pytest.mark.asyncio
async def test_company_scoped_upsert_json_merge_and_credential_legacy_read(session_factory):
    async with session_factory() as session:
        n_a = await upsert_node(
            session, "domain", "Example.COM", company="acme", metadata={"a": 1, "raw_value": "Example.COM"}
        )
        await session.flush()
        n_b = await upsert_node(session, "domain", "Example.COM", company="other", metadata={"b": 2})
        await session.commit()
        assert n_a.id != n_b.id

        # Same company merges metadata via json_patch and preserves conflict key.
        n_a2 = await upsert_node(
            session, "domain", "Example.COM", company="acme", metadata={"c": 3}
        )
        await session.commit()
        assert n_a2.id == n_a.id
        assert n_a2.metadata_json["a"] == 1
        assert n_a2.metadata_json["c"] == 3
        assert n_a2.metadata_json["raw_value"] == "Example.COM"
        assert n_a2.last_seen_at is not None

        # Legacy credential node_type remains readable in DB but rejected on new upserts.
        legacy = AssetNode(node_type="credential", value="user:legacy", metadata_json={})
        session.add(legacy)
        await session.commit()
        loaded = (await session.execute(select(AssetNode).where(AssetNode.node_type == "credential"))).scalar_one()
        assert loaded.value == "user:legacy"
        with pytest.raises(ValueError):
            await upsert_node(session, "credential", "user:new")


@pytest.mark.asyncio
async def test_retracted_facts_excluded_from_search_and_lineage(session_factory, monkeypatch):
    async with session_factory() as session:
        eng = await open_engagement(session, name="retract-search")
        f_active = await record_fact(session, engagement_id=eng.id, statement="KerbStrike active fact token")
        f_ret = await record_fact(session, engagement_id=eng.id, statement="KerbStrike retracted fact token")
        f_ret.retracted_at = datetime.now(timezone.utc)
        f_ret.retracted_by = "operator"
        await session.commit()

        hits = await search_facts(session, eng.id, "KerbStrike")
        assert {h.id for h in hits} == {f_active.id}

        # LIKE fallback path also excludes retracted facts.
        like_only = await search_facts(session, eng.id, "KerbStrike active")
        assert {h.id for h in like_only} == {f_active.id}

        # Force LIKE fallback branch (no FTS) and verify retraction filter too.
        import mendicant.db.graph as graph_mod

        async def _no_fts(_session):
            return False

        monkeypatch.setattr(graph_mod, "_fts5_available", _no_fts)
        like_hits = await search_facts(session, eng.id, "KerbStrike")
        assert {h.id for h in like_hits} == {f_active.id}

        subgraph = await lineage_subgraph(session, eng.id)
        fact_ids = {n["id"] for n in subgraph["nodes"] if n["type"] == "fact"}
        assert fact_ids == {f_active.id}
        assert await session.get(Fact, f_ret.id) is not None  # audit row retained
