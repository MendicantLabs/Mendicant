"""L2 direct WAL concurrency gates, atomic claims, leases, and rollback IDs."""

from __future__ import annotations

import asyncio
import time
import uuid

import pytest
from sqlalchemy import func, select

from mendicant.db.base import make_engine, session_factory as make_session_factory
from mendicant.db.migrate import upgrade_database
from mendicant.db.models import ActivityEvent, AssetNode, Engagement, Fact, FactAsset, Intent, RuntimeLease
from mendicant.db.tx import run_write_tx, tx_stats
from mendicant.engine.claim import (
    acquire_runtime_lease,
    claim_next_intent,
    heartbeat_runtime_lease,
    recover_running_intents,
    release_runtime_lease,
)
from mendicant.events.outbox import record_event


async def _make_fresh(tmp_path, name: str):
    db_file = tmp_path / f"{name}-{uuid.uuid4().hex[:8]}.db"
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    await asyncio.to_thread(upgrade_database, url)
    engine = make_engine(url)
    return engine, make_session_factory(engine)


@pytest.mark.asyncio
async def test_l2_16_writers_320_facts_outbox_integrity_and_p95(tmp_path):
    engine, sf = await _make_fresh(tmp_path, "l2wal")
    try:
        async def seed(s):
            e = Engagement(name="l2-wal-gate")
            s.add(e)
            await s.flush()
            assets = []
            for i in range(32):
                a = AssetNode(node_type="ip", value=f"10.20.0.{i + 1}", metadata_json={}, company="")
                s.add(a)
                assets.append(a)
            await s.flush()
            return e.id, [a.id for a in assets]

        eid, asset_ids = await run_write_tx(sf, seed)
        before_retries = tx_stats()["lock_retries"]

        async def writer(widx: int):
            for cycle in range(20):
                # 50ms simulated thinking OUTSIDE any transaction.
                await asyncio.sleep(0.05)
                pair_idx = (widx * 2 + cycle) % 32
                a1 = asset_ids[pair_idx]
                a2 = asset_ids[(pair_idx + 1) % 32]
                marker = f"l2-{widx:02d}-{cycle:02d}"

                async def _tx(s, _w=widx, _m=marker, _a1=a1, _a2=a2):
                    fact = Fact(
                        engagement_id=eid,
                        statement=f"Observation {_m}",
                        summary=_m,
                        provenance="agent_reported",
                        importance=5,
                        metadata_json={"l2_marker": _m},
                    )
                    s.add(fact)
                    await s.flush()
                    s.add_all([
                        FactAsset(fact_id=fact.id, asset_node_id=_a1),
                        FactAsset(fact_id=fact.id, asset_node_id=_a2),
                    ])
                    await record_event(s, "fact.created", engagement_id=eid, payload={"fact_id": fact.id, "marker": _m})
                    return fact.id

                await run_write_tx(sf, _tx)

        start = time.monotonic()
        await asyncio.gather(*(writer(i) for i in range(16)))
        elapsed = time.monotonic() - start

        async with sf() as s:
            fact_count = (await s.execute(select(func.count()).select_from(Fact).where(Fact.engagement_id == eid))).scalar_one()
            anchor_count = (await s.execute(select(func.count()).select_from(FactAsset).join(Fact, Fact.id == FactAsset.fact_id).where(Fact.engagement_id == eid))).scalar_one()
            event_count = (await s.execute(select(func.count()).select_from(ActivityEvent).where(ActivityEvent.kind == "fact.created"))).scalar_one()
            assert fact_count == 320
            assert anchor_count == 640
            assert event_count == 320

        async with engine.connect() as conn:
            integrity = (await conn.exec_driver_sql("PRAGMA integrity_check")).scalar_one()
            fk_rows = (await conn.exec_driver_sql("PRAGMA foreign_key_check")).all()
        assert integrity == "ok"
        assert list(fk_rows) == []

        stats = tx_stats()
        lock_retries = stats["lock_retries"] - before_retries
        base_work_s = 16 * 20 * 0.05 / 16.0
        overhead_s = max(0.0, elapsed - base_work_s)
        commits_per_sec = 320.0 / elapsed
        print(
            f"L2_WAL elapsed_s={elapsed:.3f} overhead_s={overhead_s:.3f} "
            f"commits_per_sec={commits_per_sec:.1f} p50_ms={stats['p50_ms']} "
            f"p95_ms={stats['p95_ms']} lock_retries={lock_retries}"
        )
        assert overhead_s < 3.0
        assert stats["p95_ms"] < 1000.0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_l2_rollback_outbox_sequence_has_no_gaps(tmp_path):
    engine, sf = await _make_fresh(tmp_path, "rollbackids")
    try:
        committed_ids: list[int] = []
        for cycle in range(20):
            async def _tx(s, c=cycle):
                ev = await record_event(s, "test.rollback_seq", payload={"cycle": c})
                if c % 2 == 1:
                    raise RuntimeError("injected rollback after event insert")
                return ev.id

            if cycle % 2 == 1:
                with pytest.raises(RuntimeError):
                    await run_write_tx(sf, _tx)
            else:
                eid = await run_write_tx(sf, _tx)
                committed_ids.append(eid)

        assert len(committed_ids) == 10
        assert committed_ids == sorted(committed_ids)
        assert committed_ids == list(range(committed_ids[0], committed_ids[0] + 10))
        async with sf() as s:
            stored_cycles = (await s.execute(select(ActivityEvent.payload).where(ActivityEvent.kind == "test.rollback_seq"))).scalars().all()
        assert sorted(p["cycle"] for p in stored_cycles) == [0, 2, 4, 6, 8, 10, 12, 14, 16, 18]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_atomic_claim_race_32_coroutines_and_category_overlap(tmp_path):
    engine, sf = await _make_fresh(tmp_path, "claimrace")
    try:
        async def seed(s):
            e = Engagement(name="claim-race")
            s.add(e)
            await s.flush()
            a_items = [
                Intent(engagement_id=e.id, instruction=f"A{i}", status="queued", priority=i % 3, allowed_mcp_categories=["group_a"], attempts=0, state_version=0)
                for i in range(10)
            ]
            b_items = [
                Intent(engagement_id=e.id, instruction=f"B{i}", status="queued", priority=0, allowed_mcp_categories=["group_b"], attempts=0, state_version=0)
                for i in range(5)
            ]
            s.add_all(a_items + b_items)
            await s.flush()
            return e.id, {i.id for i in a_items}, {i.id for i in b_items}

        eid, a_ids, b_ids = await run_write_tx(sf, seed)
        winners = await asyncio.gather(*(claim_next_intent(sf, eid, f"worker-{i}", categories=["group_a"]) for i in range(32)))
        non_null = [w for w in winners if w is not None]
        assert len(non_null) == 10
        won_ids = {w.id for w in non_null}
        assert won_ids == a_ids
        assert all(w.status == "running" and w.attempts == 1 and w.state_version == 1 for w in non_null)

        async with sf() as s:
            b_rows = list((await s.execute(select(Intent).where(Intent.id.in_(b_ids)))).scalars().all())
        assert all(b.status == "queued" and b.attempts == 0 and b.state_version == 0 for b in b_rows)

        # B pool race: 32 racers, 5 distinct winners.
        winners_b = await asyncio.gather(*(claim_next_intent(sf, eid, f"b-{i}", categories=["group_b"]) for i in range(32)))
        assert len([w for w in winners_b if w is not None]) == 5
        assert len({w.id for w in winners_b if w is not None}) == 5

        # Category overlap includes empty-category intents and rejects non-overlapping.
        async def add_intents(s):
            empty_cat = Intent(engagement_id=eid, instruction="any", allowed_mcp_categories=[], priority=100)
            other_cat = Intent(engagement_id=eid, instruction="other", allowed_mcp_categories=["group_c"], priority=99)
            s.add_all([empty_cat, other_cat])
            await s.flush()
            return empty_cat.id, other_cat.id

        empty_id, other_id = await run_write_tx(sf, add_intents)
        c1 = await claim_next_intent(sf, eid, "wcat", categories=["group_c"])
        assert c1 is not None and c1.id == empty_id
        # Only other_id remains queued; worker without group_c cannot claim it.
        c2 = await claim_next_intent(sf, eid, "wcat2", categories=["group_a"])
        assert c2 is None
        c3 = await claim_next_intent(sf, eid, "wcat3", categories=["group_c"])
        assert c3 is not None and c3.id == other_id

        # Recovery marks running -> interrupted, never queued.
        n_rec = await recover_running_intents(sf, engagement_id=eid)
        assert n_rec == 17  # 10 A + 5 B + 2 category-check intents currently running

    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_runtime_lease_semaphore_limit_8_and_expiry(tmp_path):
    engine, sf = await _make_fresh(tmp_path, "leases")
    try:
        leases = await asyncio.gather(*(acquire_runtime_lease(sf, "worker", f"h{i}", 8, ttl_s=120.0) for i in range(30)))
        won = [lease for lease in leases if lease is not None]
        assert len(won) == 8
        for lid in [w.id for w in won[:3]]:
            assert await release_runtime_lease(sf, lid) is True
        more = await asyncio.gather(*(acquire_runtime_lease(sf, "worker", f"m{i}", 8, ttl_s=120.0) for i in range(6)))
        assert len([m for m in more if m is not None]) == 3
        await heartbeat_runtime_lease(sf, won[3].id, ttl_s=300)

        # Expired lease rows cleaned by next acquire first write statement.
        expired = await acquire_runtime_lease(sf, "other", "short", 1, ttl_s=0.01)
        assert expired is not None
        await asyncio.sleep(0.03)
        assert await acquire_runtime_lease(sf, "other", "next", 1, ttl_s=10) is not None

        async with sf() as s:
            active_worker = (await s.execute(select(func.count()).select_from(RuntimeLease).where(RuntimeLease.lease_kind == "worker"))).scalar_one()
            assert active_worker == 8
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_complete_and_fail_intent_session_cas_no_internal_commit(session_factory):
    from mendicant.engine.claim import complete_intent as complete_fn, fail_intent as fail_fn

    async def seed(s):
        i1 = Intent(instruction="standalone", status="running", attempts=1, max_attempts=2, engagement_id=None)
        i2 = Intent(instruction="one-shot", status="running", attempts=1, max_attempts=1, engagement_id=None)
        s.add_all([i1, i2])
        await s.flush()
        return i1.id, i2.id

    i1, i2 = await run_write_tx(session_factory, seed)
    s = session_factory()
    try:
        assert await complete_fn(s, i1, "ok summary") is True
        assert s.in_transaction()  # no internal commit
        await s.commit()
        assert await complete_fn(s, i1, "again") is False
        await s.rollback()
        assert await fail_fn(s, i1, "already done") == "completed"
        assert await fail_fn(s, i2, "fatal") == "failed"
        assert s.in_transaction()
        await s.commit()
    finally:
        await s.rollback()
        await s.close()
