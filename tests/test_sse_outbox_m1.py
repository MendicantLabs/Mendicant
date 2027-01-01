"""M1 tests for transactional outbox and real Uvicorn SSE."""

from __future__ import annotations

import asyncio
import sqlite3
import time

import httpx
import pytest
from sqlalchemy import func, select

from mendicant.db.base import make_engine, session_factory as make_session_factory
from mendicant.db.models import ActivityEvent
from mendicant.db.seed import ensure_setup_token
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.events.outbox import record_event
from mendicant.events.sse import sse_event_stream

from tests.m1_auth_helpers import SSEBlockReader, fresh_migrated_db, run_uvicorn_server, url_to_db_file


@pytest.mark.asyncio
async def test_outbox_rollback_leaves_contiguous_ids_and_no_phantom_rows(tmp_path):
    url = await fresh_migrated_db(tmp_path, "outbox.db")
    engine = make_engine(url)
    sf = make_session_factory(engine)
    try:
        async def _commit_marker(marker: str):
            async def _tx(session):
                ev = await record_event(session, "task.status_changed", payload={"marker": marker})
                return int(ev.id)

            return await run_write_tx(sf, _tx)

        for i in range(5):
            await _commit_marker(f"first-{i}")

        async def _rollback_tx(session):
            await record_event(session, "task.status_changed", payload={"marker": "ROLLED_BACK_PHANTOM"})
            raise RuntimeError("simulated rollback after outbox insert")

        with pytest.raises(RuntimeError):
            await run_write_tx(sf, _rollback_tx)

        for i in range(5):
            await _commit_marker(f"second-{i}")

        async def _all_rows(session):
            rows = (await session.execute(select(ActivityEvent).order_by(ActivityEvent.id))).scalars().all()
            return [(int(r.id), r.payload) for r in rows]

        rows = await run_read_tx(sf, _all_rows)
        ids = [r[0] for r in rows]
        assert len(ids) == 10
        assert ids == list(range(ids[0], ids[0] + 10)), f"non-contiguous ids: {ids}"
        markers = [r[1].get("marker") for r in rows]
        assert "ROLLED_BACK_PHANTOM" not in markers
    finally:
        await engine.dispose()




@pytest.mark.asyncio
async def test_sse_generator_filters_resync_heartbeat_and_disconnect(tmp_path):
    url = await fresh_migrated_db(tmp_path, "gen.db")
    engine = make_engine(url)
    sf = make_session_factory(engine)
    try:
        async def _seed(session):
            for i in range(4):
                await record_event(
                    session,
                    "chat.delta_batch",
                    engagement_id="eng-A",
                    session_id="s-1" if i % 2 == 0 else "s-2",
                    actor="tester",
                    payload={"text_delta": str(i)},
                )
                await record_event(
                    session,
                    "fact.recorded",
                    engagement_id="eng-B",
                    payload={"i": i},
                )
        await run_write_tx(sf, _seed)

        # Filter by engagement_id and session_id, replay from 0.
        agen = sse_event_stream(sf, last_id=0, explicit_cursor=True, engagement_id="eng-A", session_id="s-1")
        try:
            ids = []
            for _ in range(2):
                block = await asyncio.wait_for(agen.__anext__(), timeout=2.0)
                assert "event: chat.delta_batch\n" in block
                ids.append(int(block.splitlines()[0].split(":", 1)[1]))
            assert len(set(ids)) == 2
        finally:
            await agen.aclose()

        # Resync on history gap: bump ids by 1000 so min_id >> old cursor.
        async with engine.connect() as conn:
            await conn.exec_driver_sql("UPDATE activity_events SET id = id + 1000")
            await conn.commit()

        gap_agen = sse_event_stream(sf, last_id=2, explicit_cursor=True, heartbeat_s=0.05, wait_timeout_s=0.02)
        first = await asyncio.wait_for(gap_agen.__anext__(), timeout=2.0)
        assert first.startswith("event: resync\n") and '"history_gap"' in first

        # Insert a fresh event while generator is paused after resync (proves no session held across yield).
        async def _one(session):
            ev = await record_event(session, "plan.updated", payload={"fresh": True})
            return int(ev.id)
        new_id = await run_write_tx(sf, _one)
        second = await asyncio.wait_for(gap_agen.__anext__(), timeout=2.0)
        assert f"id: {new_id}\n" in second and "event: plan.updated\n" in second
        await gap_agen.aclose()

        # Heartbeat on idle stream.
        max_id = await run_read_tx(sf, lambda s: _max_id(s))
        hb_agen = sse_event_stream(sf, last_id=max_id, explicit_cursor=False, heartbeat_s=0.05, wait_timeout_s=0.02)
        hb_block = await asyncio.wait_for(hb_agen.__anext__(), timeout=1.0)
        assert hb_block.startswith(": ping ")
        await hb_agen.aclose()

        # Disconnect checker stops idle loop promptly.
        calls = 0
        async def _disc() -> bool:
            nonlocal calls
            calls += 1
            return calls >= 2

        disc_agen = sse_event_stream(sf, last_id=max_id, explicit_cursor=False, is_disconnected=_disc, wait_timeout_s=0.02)
        consumed = 0
        async for _ in disc_agen:
            consumed += 1
        assert consumed == 0  # stream ended cleanly via disconnect checker
    finally:
        await engine.dispose()


async def _max_id(session):
    return int((await session.execute(select(func.max(ActivityEvent.id)))).scalar_one() or 0)


@pytest.mark.asyncio
async def test_real_uvicorn_cross_process_sse_replay_live_filters_and_resync(tmp_path):
    url = await fresh_migrated_db(tmp_path / "live", "sse.db")
    engine = make_engine(url)
    sf = make_session_factory(engine)
    token_path = await ensure_setup_token(sf)
    setup_token = token_path.read_text(encoding="utf-8").strip()
    await engine.dispose()

    test_engine = make_engine(url)
    test_sf = make_session_factory(test_engine)
    try:
        async with run_uvicorn_server(url) as base_url:
            async with httpx.AsyncClient(base_url=base_url, timeout=10.0, trust_env=False) as client:
                setup_resp = await client.post(
                    "/api/setup", json={"token": setup_token, "password": "Mendicant-Str0ng!Passphrase42"}
                )
                assert setup_resp.status_code == 200

                # Unauthenticated SSE rejected with 401 envelope.
                async with httpx.AsyncClient(base_url=base_url, timeout=5.0, trust_env=False) as anon:
                    unauth = await anon.get("/api/events")
                    assert unauth.status_code == 401 and unauth.json()["error"]["code"] == "unauthenticated"

                cursor_before = await run_read_tx(test_sf, _max_id)

                async def _seed_20(session):
                    for i in range(20):
                        await record_event(
                            session,
                            "chat.delta_batch" if i % 2 == 0 else "task.status_changed",
                            actor="cross-process",
                            payload={"seq": i, "text": f"v{i}"},
                        )
                await run_write_tx(test_sf, _seed_20)
                expected_ids = await run_read_tx(
                    test_sf,
                    lambda s: _ids_between(s, cursor_before),
                )
                assert len(expected_ids) == 20

                # Header Last-Event-ID takes precedence over query param last_event_id=0.
                async with client.stream(
                    "GET",
                    "/api/events?last_event_id=0",
                    headers={"Last-Event-ID": str(cursor_before)},
                ) as resp:
                    assert resp.status_code == 200
                    assert resp.headers["content-type"].startswith("text/event-stream")
                    assert resp.headers["cache-control"] == "no-cache"
                    assert resp.headers["x-accel-buffering"] == "no"
                    reader = SSEBlockReader(resp)
                    seen_ids = []
                    for i in range(20):
                        event_name, ev_id, _, data = await reader.next_event_block(timeout=5.0)
                        assert event_name == data["kind"]
                        assert event_name in {"chat.delta_batch", "task.status_changed"}
                        assert ev_id == expected_ids[i]
                        for key in ("id", "kind", "engagement_id", "session_id", "actor", "created_at", "payload"):
                            assert key in data
                        assert data["payload"]["seq"] == i
                        seen_ids.append(ev_id)
                    assert seen_ids == expected_ids and len(set(seen_ids)) == 20

                    # Live push from test process across processes: 2s fallback poll must deliver <2.5s.
                    t0 = time.monotonic()

                    async def _live3(session):
                        for j in range(3):
                            await record_event(session, "approval.decided", payload={"live": j})
                    await run_write_tx(test_sf, _live3)
                    live_ids = []
                    for _ in range(3):
                        event_name, ev_id, _, data = await reader.next_event_block(timeout=3.0)
                        assert event_name == "approval.decided"
                        assert "live" in data["payload"]
                        live_ids.append(ev_id)
                    elapsed = time.monotonic() - t0
                    assert elapsed < 2.5, f"cross-process SSE delivery too slow: {elapsed:.3f}s"
                    assert live_ids == sorted(set(live_ids))

                # engagement_id and session_id filters over real HTTP SSE.
                cursor_filtered = await run_read_tx(test_sf, _max_id)

                async def _filtered_seed(session):
                    await record_event(session, "fact.recorded", engagement_id="eng-A", session_id="sess-1", payload={"tag": "a1"})
                    await record_event(session, "fact.recorded", engagement_id="eng-B", session_id="sess-1", payload={"tag": "b1"})
                    await record_event(session, "fact.recorded", engagement_id="eng-A", session_id="sess-2", payload={"tag": "a2"})
                    await record_event(session, "fact.recorded", engagement_id="eng-A", session_id="sess-1", payload={"tag": "a1b"})
                await run_write_tx(test_sf, _filtered_seed)

                async with client.stream(
                    "GET", f"/api/events?last_event_id={cursor_filtered}&engagement_id=eng-A&session_id=sess-1"
                ) as fresp:
                    assert fresp.status_code == 200
                    freader = SSEBlockReader(fresp)
                    _, id1, _, d1 = await freader.next_event_block(timeout=5.0)
                    _, id2, _, d2 = await freader.next_event_block(timeout=5.0)
                    assert [d1["payload"]["tag"], d2["payload"]["tag"]] == ["a1", "a1b"]
                    assert id1 < id2 and d1["engagement_id"] == "eng-A" and d2["session_id"] == "sess-1"

                # Simulate history compaction / sequence jump -> resync frame on reconnect with old cursor.
                db_file = url_to_db_file(url)
                conn = sqlite3.connect(str(db_file), timeout=10)
                try:
                    conn.execute("UPDATE activity_events SET id = id + 5000")
                    conn.commit()
                finally:
                    conn.close()

                async with client.stream("GET", "/api/events", headers={"Last-Event-ID": "3"}) as rresp:
                    assert rresp.status_code == 200
                    rreader = SSEBlockReader(rresp)
                    event_name, _, _, data = await rreader.next_event_block(timeout=5.0)
                    assert event_name == "resync" and data == {"reason": "history_gap"}

                # Disconnect left no open write locks: a write tx completes right away.
                async def _after_disconnect(session):
                    ev = await record_event(session, "task.status_changed", payload={"after_disconnect": True})
                    return int(ev.id)
                after_id = await run_write_tx(test_sf, _after_disconnect)
                assert after_id > 0
    finally:
        await test_engine.dispose()


async def _ids_between(session, after_id: int) -> list[int]:
    rows = await session.execute(select(ActivityEvent.id).where(ActivityEvent.id > after_id).order_by(ActivityEvent.id))
    return [int(r[0]) for r in rows.all()]
