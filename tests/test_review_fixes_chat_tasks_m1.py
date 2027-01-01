"""Batch 2 review fix regression tests (F3-F10 chat, tasks, traffic, steering)."""

from __future__ import annotations

import asyncio
import time
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from mendicant.api.errors import APIError, register_error_handlers
from mendicant.api.routers import chat as chat_router_mod
from mendicant.api.routers import internal, tasks as tasks_router_mod, traffic_actions
from mendicant.db.base import make_engine, session_factory as make_session_factory
from mendicant.db.models import (
    ActivityEvent,
    AssetNode,
    ChatMessage,
    ChatRun,
    ChatSession,
    Engagement,
    EngagementAsset,
    Finding,
    FindingAsset,
    SteeringAction,
    TrafficInteraction,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.chat import ChatManager
from mendicant.engine.scope_ops import apply_scope_change_in_session
from mendicant.llm.turn_runner import TurnRunner
from mendicant.llm.types import ToolDispatchResult
from mendicant.security.middleware import SecurityMiddleware
from tests.m1_auth_helpers import fresh_migrated_db

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", "review2-test-secret-key-0123456789abcdef")
    monkeypatch.setenv("MENDICANT_ARTIFACT_DIR", str(tmp_path / "artifacts"))
    monkeypatch.delenv("MENDICANT_INGEST_PEER_IPS", raising=False)
    url = await fresh_migrated_db(tmp_path, "review2.db")
    engine = make_engine(url)
    sf = make_session_factory(engine)
    try:
        yield sf, engine, tmp_path
    finally:
        await engine.dispose()


def _http_app(sf, *, task_mgr=None, chat_mgr=None) -> FastAPI:
    app = FastAPI()
    app.state.session_factory = sf
    if task_mgr is not None:
        app.state.task_manager = task_mgr
    if chat_mgr is not None:
        app.state.chat_manager = chat_mgr
    register_error_handlers(app)
    app.include_router(tasks_router_mod.router)
    app.include_router(chat_router_mod.router)
    app.include_router(traffic_actions.router)
    app.include_router(internal.router)
    return app


async def _seed_eng(sf, *, name="Task A", mode="guided", cfg=None, sv=0) -> str:
    eid = str(uuid.uuid4())

    async def _tx(session):
        e = Engagement(
            id=eid,
            name=name,
            mode=mode,
            status="draft",
            scope_json={"allowed_domains": ["a.example.com"]},
            config_json=dict(cfg or {}),
            policy_revision=1,
            state_version=sv,
        )
        session.add(e)
        await session.flush()
        return e.id

    return await run_write_tx(sf, _tx)


async def _seed_chat_session(sf, *, eid=None) -> str:
    async def _tx(session):
        row = ChatSession(
            kind="task" if eid else "standalone",
            engagement_id=eid,
            title="chat",
            mode="guided",
            archived=False,
        )
        session.add(row)
        await session.flush()
        return row.id

    return await run_write_tx(sf, _tx)


class _FakeTaskManager:
    def __init__(self, sf):
        self.sf = sf
        self.calls: list[tuple[str, Any]] = []
        self.engines: dict[str, Any] = {}

    async def _call(self, name: str, task_id: str, kwargs: dict[str, Any]) -> dict:
        self.calls.append((name, kwargs))
        async def _tx(session):
            row = await session.get(Engagement, task_id)
            if row is None:
                raise APIError(404, "task_not_found", "Task not found")
            exp = kwargs.get("expected_state_version")
            if exp is not None and exp != row.state_version:
                raise APIError(409, "state_version_conflict", "mismatch")
            row.state_version = int(row.state_version or 0) + 1
            return {}
        await run_write_tx(self.sf, _tx)
        return {}

    async def start_task(self, task_id, *, expected_state_version=None):
        return await self._call("start", task_id, {"expected_state_version": expected_state_version})

    async def pause_task(self, task_id, *, expected_state_version=None):
        return await self._call("pause", task_id, {"expected_state_version": expected_state_version})

    async def resume_task(self, task_id, *, clear_emergency_stop=False, expected_state_version=None):
        return await self._call("resume", task_id, {"expected_state_version": expected_state_version})

    async def stop_task(self, task_id, *, expected_state_version=None):
        return await self._call("stop", task_id, {"expected_state_version": expected_state_version})


async def test_f3_patch_autonomy_config_smuggling_rejected(env):
    sf, _, _ = env
    tid = await _seed_eng(sf, cfg={"autonomy_acknowledged": False})
    app = _http_app(sf, task_mgr=_FakeTaskManager(sf))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r1 = await c.patch(
            f"/api/tasks/{tid}",
            json={"mode": "auto", "config": {"autonomy_acknowledged": True}},
        )
        assert r1.status_code == 400
        assert r1.json()["error"]["code"] == "autonomy_ack_required"

        r2 = await c.patch(f"/api/tasks/{tid}", json={"config": {"autonomy_acknowledged": True}})
        assert r2.status_code == 200
        assert r2.json()["autonomy_acknowledged"] is False
        assert r2.json()["config"]["autonomy_acknowledged"] is False

        r3 = await c.patch(
            f"/api/tasks/{tid}",
            json={
                "mode": "auto",
                "autonomy_acknowledged": True,
                "config": {"autonomy_acknowledged": False, "other": 1},
            },
        )
        assert r3.status_code == 200, r3.text
        assert r3.json()["mode"] == "auto"
        assert r3.json()["autonomy_acknowledged"] is True
        assert r3.json()["config"]["autonomy_acknowledged"] is True

        r4 = await c.patch(f"/api/tasks/{tid}", json={"autonomy_acknowledged": False})
        assert r4.status_code == 400 and r4.json()["error"]["code"] == "autonomy_ack_required"
        # Failed uncheck left ack True; switching to guided keeps ack True.
        assert (await c.patch(f"/api/tasks/{tid}", json={"mode": "guided"})).status_code == 200

    async def _check(session):
        row = await session.get(Engagement, tid)
        return row.mode, bool((row.config_json or {}).get("autonomy_acknowledged"))
    mode, ack = await run_read_tx(sf, _check)
    assert mode == "guided" and ack is True


@pytest.mark.parametrize("bad", ["abc", [1], 1.5, 1.0, True, False, {"v": 1}])
async def test_f8_expected_state_version_bad_types_400_everywhere(env, bad):
    sf, _, _ = env
    tid = await _seed_eng(sf, sv=1)
    fmgr = _FakeTaskManager(sf)
    app = _http_app(sf, task_mgr=fmgr)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r_scope = await c.put(
            f"/api/tasks/{tid}/scope",
            json={"scope": {"allowed_domains": ["b.example.com"]}, "expected_state_version": bad},
        )
        assert r_scope.status_code == 400, (bad, r_scope.text)
        assert r_scope.json()["error"]["code"] == "invalid_precondition"
        for action in ("start", "pause", "resume", "stop"):
            r = await c.post(f"/api/tasks/{tid}/{action}", json={"expected_state_version": bad})
            assert r.status_code == 400, (action, bad, r.text)
            assert r.json()["error"]["code"] == "invalid_precondition"
    assert fmgr.calls == []

    async def _ver(session):
        row = await session.get(Engagement, tid)
        return row.state_version, row.scope_json
    sv, scope = await run_read_tx(sf, _ver)
    assert sv == 1 and scope.get("allowed_domains") == ["a.example.com"]

    # Direct scope_ops guard rejects float before any int() truncation.
    async def _direct(session):
        await apply_scope_change_in_session(
            session, engagement_id=tid, new_scope_dict={}, expected_state_version=1.5
        )
    with pytest.raises(APIError) as ei:
        await run_write_tx(sf, _direct)
    assert ei.value.status_code == 400 and ei.value.code == "invalid_precondition"


async def test_f8_valid_preconditions_still_work(env):
    sf, _, _ = env
    tid = await _seed_eng(sf, sv=0)
    fmgr = _FakeTaskManager(sf)
    app = _http_app(sf, task_mgr=fmgr)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.put(
            f"/api/tasks/{tid}/scope",
            json={"scope": {"allowed_domains": ["ok.example.com"]}, "expected_state_version": 0},
        )
        assert r.status_code == 200 and r.json()["state_version"] == 1
        r_stale = await c.put(
            f"/api/tasks/{tid}/scope",
            json={"scope": {"allowed_domains": ["ok.example.com"]}, "expected_state_version": 0},
        )
        assert r_stale.status_code == 409
        r_start = await c.post(f"/api/tasks/{tid}/start", json={"expected_state_version": 1})
        assert r_start.status_code == 200
        assert fmgr.calls[-1][1]["expected_state_version"] == 1


async def test_f10_tasks_sort_priority(env):
    sf, _, _ = env
    for idx, prio in enumerate((2, 10, 5)):
        eid = await _seed_eng(sf, name=f"P{prio}", cfg={"priority": prio})

        async def _set_ts(session, eid=eid, idx=idx):
            row = await session.get(Engagement, eid)
            from datetime import datetime, timedelta, timezone
            row.updated_at = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=(3 - idx))
        await run_write_tx(sf, _set_ts)

    app = _http_app(sf)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get("/api/tasks?sort=priority")
        assert r.status_code == 200, r.text
        assert [it["config"]["priority"] for it in r.json()["items"]] == [2, 5, 10]
        r_desc = await c.get("/api/tasks?sort=-priority")
        assert [it["config"]["priority"] for it in r_desc.json()["items"]] == [10, 5, 2]


async def test_f10_chat_session_and_steering_strict_bools(env):
    sf, _, _ = env
    app = _http_app(sf)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        rs = await c.post("/api/chat/sessions", json={"title": "S1"})
        assert rs.status_code == 200 and rs.json()["mode"] == "recon"
        sid = rs.json()["id"]

        for body in ({"archived": "false"}, {"archived": "true"}, {"archived": 1}, {"archived": 0}):
            r = await c.patch(f"/api/chat/sessions/{sid}", json=body)
            assert r.status_code == 422, (body, r.text)
        r_arch = await c.get(f"/api/chat/sessions/{sid}")
        assert r_arch.json()["archived"] is False
        assert (await c.patch(f"/api/chat/sessions/{sid}", json={"archived": True})).json()["archived"] is True
        assert (await c.patch(f"/api/chat/sessions/{sid}", json={"archived": False})).json()["archived"] is False

        r_bad_mode = await c.post("/api/chat/sessions", json={"mode": "bogus"})
        assert r_bad_mode.status_code == 400 and r_bad_mode.json()["error"]["code"] == "invalid_mode"
        r_auto = await c.post("/api/chat/sessions", json={"mode": "auto"})
        assert r_auto.status_code == 400 and r_auto.json()["error"]["code"] == "autonomy_ack_required"
        r_auto_str = await c.post("/api/chat/sessions", json={"mode": "auto", "autonomy_acknowledged": "true"})
        assert r_auto_str.status_code == 422
        assert (await c.post("/api/chat/sessions", json={"title": ""})).status_code == 400
        assert (await c.post("/api/chat/sessions", json={"title": "x" * 300})).status_code == 400

        # Steering confirm strict bools for approve and confirm keys.
        async def _sa(session):
            sa = SteeringAction(
                id=str(uuid.uuid4()),
                session_id=sid,
                status="pending",
                action_json={"kind": "hint", "text": "check host"},
            )
            session.add(sa)
            await session.flush()
            return sa.id
        aid = await run_write_tx(sf, _sa)
        for body in ({"approve": "false"}, {"confirm": "false"}, {"approve": 0}):
            key_body = {"action_id": aid, **body}
            r = await c.post(f"/api/chat/sessions/{sid}/steering/confirm", json=key_body)
            assert r.status_code == 422, (body, r.text)
        async def _st(session):
            return (await session.get(SteeringAction, aid)).status
        assert await run_read_tx(sf, _st) == "pending"
        r_dec = await c.post(f"/api/chat/sessions/{sid}/steering/confirm", json={"action_id": aid, "confirm": False})
        assert r_dec.status_code == 200
        assert await run_read_tx(sf, _st) == "cancelled"

        r_missing = await c.post(f"/api/chat/sessions/{sid}/steering/confirm", json={"action_id": ""})
        assert r_missing.status_code == 400 and r_missing.json()["error"]["code"] == "invalid_steering_action"


def _ingest_app(sf, tag_map=None) -> FastAPI:
    app = FastAPI()
    app.state.session_factory = sf
    if tag_map is not None:
        app.state.task_tag_map = tag_map
    register_error_handlers(app)
    app.include_router(internal.router)
    app.add_middleware(SecurityMiddleware)
    return app


async def test_f9_internal_path_prefix_body_cap_and_peer_firewall(env, monkeypatch):
    sf, _, _ = env
    token = "internal-review2-token-abcdef0123456789"
    monkeypatch.setenv("MENDICANT_INTERNAL_TOKEN", token)
    auth = {"Authorization": f"Bearer {token}"}
    app = _ingest_app(sf)

    async with AsyncClient(
        transport=ASGITransport(app=app, client=("10.9.9.9", 4321)),
        base_url="http://test",
        timeout=30.0,
    ) as c:
        # /internals must NOT match the internal bearer/origin branch.
        r_sibling = await c.get("/internals", headers={"Origin": "http://evil.example"})
        assert r_sibling.status_code == 404, r_sibling.text
        r_sibling2 = await c.get("/internals", headers=auth)
        assert r_sibling2.status_code == 404

        # Content-Length pre-check over 4 MiB -> 413 even with valid bearer.
        r_cl = await c.post(
            "/internal/traffic/ingest",
            content=b"{}",
            headers={**auth, "Content-Length": str(4 * 1024 * 1024 + 1)},
        )
        assert r_cl.status_code == 413 and r_cl.json()["error"]["code"] == "payload_too_large"

        # Streamed body exceeding 4 MiB -> 413 as well.
        r_big = await c.post(
            "/internal/traffic/ingest",
            content=b"x" * (4 * 1024 * 1024 + 64),
            headers=auth,
        )
        assert r_big.status_code == 413

        # Origin and bearer rules remain intact on exact /internal/ paths.
        assert (await c.post("/internal/traffic/ingest", json={"batch": []})).status_code == 401
        r_origin = await c.post(
            "/internal/traffic/ingest",
            json={"batch": []},
            headers={**auth, "Origin": "http://localhost:8787"},
        )
        assert r_origin.status_code == 403 and r_origin.json()["error"]["code"] == "origin_forbidden"
        r_ok = await c.post("/internal/traffic/ingest", json={"batch": []}, headers=auth)
        assert r_ok.status_code == 200

        # Peer IP firewall: mismatch 403 (X-Forwarded-For spoof does not help), match 200.
        monkeypatch.setenv("MENDICANT_INGEST_PEER_IPS", "127.0.0.1, 192.168.1.5")
        r_peer_no = await c.post(
            "/internal/traffic/ingest",
            json={"batch": []},
            headers={**auth, "X-Forwarded-For": "127.0.0.1"},
        )
        assert r_peer_no.status_code == 403, r_peer_no.text
        monkeypatch.setenv("MENDICANT_INGEST_PEER_IPS", "10.9.9.9, 127.0.0.1")
        r_peer_yes = await c.post("/internal/traffic/ingest", json={"batch": []}, headers=auth)
        assert r_peer_yes.status_code == 200
        monkeypatch.delenv("MENDICANT_INGEST_PEER_IPS", raising=False)
        r_peer_default = await c.post("/internal/traffic/ingest", json={"batch": []}, headers=auth)
        assert r_peer_default.status_code == 200


async def test_f9_ingest_strict_types_atomic_and_tag_map_precedence(env, monkeypatch):
    sf, _, _ = env
    token = "internal-review2-token-abcdef0123456789"
    monkeypatch.setenv("MENDICANT_INTERNAL_TOKEN", token)
    auth = {"Authorization": f"Bearer {token}"}
    eng_a = await _seed_eng(sf, name="EngA")
    eng_b = await _seed_eng(sf, name="EngB")
    app = _ingest_app(sf, tag_map={"slot-9": eng_b})

    async def _count(session):
        return int((await session.execute(select(func.count()).select_from(TrafficInteraction))).scalar_one())

    with pytest.raises(APIError) as eh:
        internal._clean_headers({1: "bad-key"})
    assert eh.value.status_code == 400 and eh.value.code == "invalid_batch_item"

    bad_items = [
        {"url": "http://ok.example.com/ok"},
        {"host": ["bad.example.com"], "path": "/x"},
    ]
    other_bad_items = [
        [{"method": 123, "url": "http://ok.example.com"}],
        [{"status_code": True, "url": "http://ok.example.com"}],
        [{"port": 80.5, "host": "ok.example.com"}],
        [{"duration_ms": False, "host": "ok.example.com"}],
        [{"scheme": ["http"], "host": "ok.example.com"}],
        [{"path": {"p": 1}, "host": "ok.example.com"}],
        [{"url": ["http://ok.example.com"]}],
        [{"host": "ok.example.com", "req_headers": {"X-Bad": {"nested": 1}}}],
        [{"host": "ok.example.com", "res_headers": {"X-Bad": [{"k": "v"}]}}],
        [{"host": "ok.example.com", "req_headers": ["not-a-dict"]}],
    ]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        before = await run_read_tx(sf, _count)
        r_bad = await c.post("/internal/traffic/ingest", json={"batch": bad_items}, headers=auth)
        assert r_bad.status_code == 400 and r_bad.json()["error"]["code"] == "invalid_batch_item"
        assert await run_read_tx(sf, _count) == before
        for b in other_bad_items:
            rb = await c.post("/internal/traffic/ingest", json={"batch": b}, headers=auth)
            assert rb.status_code == 400 and rb.json()["error"]["code"] == "invalid_batch_item", (b, rb.text)
            assert await run_read_tx(sf, _count) == before

        # Header list of str is normalized and accepted.
        r_hdr = await c.post(
            "/internal/traffic/ingest",
            json={"batch": [{"url": "http://ok.example.com/h", "req_headers": {"X-Multi": ["a", "b"]}}]},
            headers=auth,
        )
        assert r_hdr.status_code == 200
        hid = r_hdr.json()["ids"][0]
        async def _h(session):
            return (await session.get(TrafficInteraction, hid)).req_headers
        hdrs = await run_read_tx(sf, _h)
        assert hdrs["X-Multi"] == "a, b"

        # tag_map mismatch rejected atomically with 400 engagement_tag_mismatch.
        cnt_before_mismatch = await run_read_tx(sf, _count)
        r_mm = await c.post(
            "/internal/traffic/ingest",
            json={
                "batch": [
                    {"url": "http://ok.example.com/first"},
                    {"url": "http://ok.example.com/mismatch", "task_tag": "slot-9", "engagement_id": eng_a},
                ]
            },
            headers=auth,
        )
        assert r_mm.status_code == 400 and r_mm.json()["error"]["code"] == "engagement_tag_mismatch"
        assert await run_read_tx(sf, _count) == cnt_before_mismatch

        # tag_map match without explicit engagement_id and with matching id both attribute to mapped eng.
        r_map_ok = await c.post(
            "/internal/traffic/ingest",
            json={
                "batch": [
                    {"url": "http://ok.example.com/m1", "task_tag": "slot-9"},
                    {"url": "http://ok.example.com/m2", "task_tag": "slot-9", "engagement_id": eng_b},
                ]
            },
            headers=auth,
        )
        assert r_map_ok.status_code == 200
        async def _ids(session):
            return [
                (await session.get(TrafficInteraction, tid)).engagement_id
                for tid in r_map_ok.json()["ids"]
            ]
        assert await run_read_tx(sf, _ids) == [eng_b, eng_b]


async def test_f6_traffic_finding_cross_engagement_asset_rejected(env):
    sf, _, _ = env
    eng_a = await _seed_eng(sf, name="TaskA")
    eng_b = await _seed_eng(sf, name="TaskB")

    async def _seed(session):
        node_b = AssetNode(node_type="domain", value="only-b.example.com", company="")
        node_free = AssetNode(node_type="domain", value="unanchored.example.com", company="")
        session.add_all([node_b, node_free])
        await session.flush()
        session.add(EngagementAsset(engagement_id=eng_b, asset_node_id=node_b.id, source="agent", in_scope=True))
        t = TrafficInteraction(
            engagement_id=eng_a, method="GET", scheme="http", host="a.example.com", port=80,
            path="/", status_code=200, req_headers={}, res_headers={},
        )
        session.add(t)
        await session.flush()
        return node_b.id, node_free.id, t.id
    id_b, id_free, traffic_id = await run_write_tx(sf, _seed)

    app = _http_app(sf)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r_cross = await c.post(f"/api/traffic/{traffic_id}/finding", json={"asset_ids": [id_b], "title": "Cross"})
        assert r_cross.status_code == 409 and r_cross.json()["error"]["code"] == "cross_engagement_asset"

        r_missing = await c.post(
            f"/api/traffic/{traffic_id}/finding",
            json={"asset_ids": [str(uuid.uuid4())], "title": "Missing"},
        )
        assert r_missing.status_code == 400 and r_missing.json()["error"]["code"] == "invalid_finding"

        r_free = await c.post(
            f"/api/traffic/{traffic_id}/finding",
            json={"asset_ids": [id_free], "title": "Free asset"},
        )
        assert r_free.status_code == 200, r_free.text
        fid_free = r_free.json()["finding_id"]

    async def _verify(session):
        cnt_a = int((await session.execute(select(func.count()).select_from(Finding).where(Finding.engagement_id == eng_a))).scalar_one())
        ea = await session.get(EngagementAsset, (eng_a, id_free))
        fa = (await session.execute(select(func.count()).select_from(FindingAsset).where(FindingAsset.finding_id == fid_free, FindingAsset.asset_node_id == id_free))).scalar_one()
        # Ensure cross-engagement asset was never linked to any A finding.
        bad_links = int((await session.execute(select(func.count()).select_from(FindingAsset).join(Finding, Finding.id == FindingAsset.finding_id).where(Finding.engagement_id == eng_a, FindingAsset.asset_node_id == id_b))).scalar_one())
        return cnt_a, ea, fa, bad_links
    cnt_a, ea, fa, bad_links = await run_read_tx(sf, _verify)
    assert cnt_a == 1  # only the unanchored success finding committed
    assert ea is not None and bool(ea.in_scope) is True
    assert int(fa) == 1 and bad_links == 0


async def test_f7_turn_runner_steering_on_final_text_turn_continues():
    steer_q: asyncio.Queue = asyncio.Queue()
    calls: list[list[dict]] = []

    class FakePool:
        async def complete(self, *, messages, on_delta=None, **kwargs):
            idx = len(calls)
            calls.append([dict(m) for m in messages])
            if idx == 0:
                await asyncio.sleep(0.05)
                if on_delta is not None:
                    await on_delta("Draft answer")
                return SimpleNamespace(content="Draft answer", tool_calls=None, finish_reason="stop", input_tokens=1, output_tokens=2)
            if on_delta is not None:
                await on_delta("Final steered answer")
            return SimpleNamespace(content="Final steered answer", tool_calls=None, finish_reason="stop", input_tokens=1, output_tokens=3)

    async def _push_steer():
        await asyncio.sleep(0.01)
        steer_q.put_nowait("Also check port 8443")

    async def _disp(inv):
        return ToolDispatchResult(content="ok")

    push_task = asyncio.create_task(_push_steer())
    runner = TurnRunner(FakePool(), tool_dispatcher=_disp)
    events = [
        ev
        async for ev in runner.run(
            role="main_agent",
            system_prompt="sys",
            messages=[{"role": "user", "content": "initial"}],
            tools=[],
            operator_messages=steer_q,
        )
    ]
    await push_task

    assert len(calls) == 2
    second_texts = [str(m.get("content")) for m in calls[1] if m.get("role") == "user"]
    assert any("[Operator steering]: Also check port 8443" in t for t in second_texts)
    assert sum(1 for e in events if e["type"] == "operator_steer") == 1
    completed = [e for e in events if e["type"] == "turn_completed"]
    assert len(completed) == 1 and completed[0]["content"] == "Final steered answer"


async def test_f7_turn_runner_steering_continuation_cap_stops_loop():
    steer_q: asyncio.Queue = asyncio.Queue()
    calls = []

    class LoopPool:
        async def complete(self, **kwargs):
            calls.append(1)
            steer_q.put_nowait(f"steer-{len(calls)}")
            return SimpleNamespace(content=f"reply-{len(calls)}", tool_calls=None, finish_reason="stop", input_tokens=1, output_tokens=1)

    runner = TurnRunner(LoopPool(), tool_dispatcher=lambda inv: "ok")
    events = [
        ev
        async for ev in runner.run(
            role="main_agent",
            system_prompt="",
            messages=[{"role": "user", "content": "go"}],
            tools=[],
            operator_messages=steer_q,
        )
    ]
    assert len(calls) == 9  # initial turn + at most 8 steering continuations
    assert events[-1]["type"] == "turn_completed"
    assert sum(1 for e in events if e["type"] == "turn_completed") == 1


from datetime import datetime, timezone  # noqa: E402

from mendicant.engine import chat as chat_mod  # noqa: E402


class _FakeToolRuntime:
    async def list_tool_defs(self, engagement_id=None):
        return []


class _FakeToolGate:
    async def invoke(self, invocation, **kwargs):
        return ToolDispatchResult(content="tool-result-ok")


class _BaseFakePool:
    async def reload_from_db(self):
        return None

    async def resolve_profile(self, **kwargs):
        return SimpleNamespace(model="fake-model")


async def _seed_run(sf, sid, status="queued") -> str:
    rid = str(uuid.uuid4())

    async def _tx(session):
        session.add(ChatRun(id=rid, session_id=sid, status=status, created_at=datetime.now(timezone.utc)))
        await session.flush()
    await run_write_tx(sf, _tx)
    return rid


async def _run_status_map(sf, sid) -> dict[str, tuple[str, Any]]:
    async def _q(session):
        rows = (await session.execute(select(ChatRun).where(ChatRun.session_id == sid))).scalars().all()
        return {r.id: (r.status, r.finished_at) for r in rows}
    return await run_read_tx(sf, _q)


async def _assistant_rows(sf, sid) -> list[Any]:
    async def _q(session):
        return list(
            (
                await session.execute(
                    select(ChatMessage).where(ChatMessage.session_id == sid, ChatMessage.role == "assistant").order_by(ChatMessage.id.asc())
                )
            ).scalars().all()
        )
    return await run_read_tx(sf, _q)


async def _joined_deltas(sf, sid, rid) -> str:
    async def _q(session):
        rows = (
            await session.execute(
                select(ActivityEvent).where(ActivityEvent.session_id == sid, ActivityEvent.kind == "chat.delta_batch").order_by(ActivityEvent.id.asc())
            )
        ).scalars().all()
        return "".join(str((r.payload or {}).get("text_delta", "")) for r in rows if (r.payload or {}).get("run_id") == rid)
    return await run_read_tx(sf, _q)


async def _wait_for(predicate, timeout: float = 6.0, interval: float = 0.05) -> bool:
    import inspect

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = predicate()
        if inspect.isawaitable(res):
            res = await res
        if res:
            return True
        await asyncio.sleep(interval)
    res = predicate()
    if inspect.isawaitable(res):
        res = await res
    return bool(res)


async def test_f5_multi_turn_and_nonstream_delta_content_match(env):
    sf, _, _ = env
    sid = await _seed_chat_session(sf)

    class MultiTurnPool(_BaseFakePool):
        def __init__(self):
            self.n = 0

        async def complete(self, *, messages, on_delta=None, **kwargs):
            self.n += 1
            if self.n == 1:
                if on_delta:
                    await on_delta("Alpha ")
                tc = SimpleNamespace(id="tc-1", name="fake_tool", arguments={"a": 1}, raw_arguments=None, parse_error=None)
                return SimpleNamespace(content="Alpha ", tool_calls=[tc], finish_reason="tool_calls", input_tokens=2, output_tokens=2)
            if on_delta:
                await on_delta("Om")
                await on_delta("ega")
            return SimpleNamespace(content="Omega", tool_calls=None, finish_reason="stop", input_tokens=2, output_tokens=2)

    cm = ChatManager(sf, pool=MultiTurnPool(), tool_runtime=_FakeToolRuntime(), tool_gate=_FakeToolGate())
    try:
        rid1 = await _seed_run(sf, sid, status="running")
        entry = {"run_id": rid1, "partial_text": "", "cancel_event": asyncio.Event(), "operator_messages": asyncio.Queue(), "approval_ids": []}
        await cm._execute_run(sid, rid1, entry)
        st1 = await _run_status_map(sf, sid)
        assert st1[rid1][0] == "completed", st1
        msgs1 = [m for m in await _assistant_rows(sf, sid) if m.run_id == rid1]
        assert len(msgs1) == 1
        assert msgs1[0].content == "Alpha Omega"
        assert await _joined_deltas(sf, sid, rid1) == msgs1[0].content

        # Zero-delta fallback emits one delta_batch matching persisted content.
        class NoDeltaPool(_BaseFakePool):
            async def complete(self, **kwargs):
                return SimpleNamespace(content="OnlyFinalText", tool_calls=None, finish_reason="stop", input_tokens=1, output_tokens=1)

        cm.pool = NoDeltaPool()
        rid2 = await _seed_run(sf, sid, status="running")
        entry2 = {"run_id": rid2, "partial_text": "", "cancel_event": asyncio.Event(), "operator_messages": asyncio.Queue(), "approval_ids": []}
        await cm._execute_run(sid, rid2, entry2)
        msgs2 = [m for m in await _assistant_rows(sf, sid) if m.run_id == rid2]
        assert len(msgs2) == 1 and msgs2[0].content == "OnlyFinalText"
        assert await _joined_deltas(sf, sid, rid2) == "OnlyFinalText"

        # Suffix remainder after streamed deltas is appended to both streamed and pending.
        class PrefixPool(_BaseFakePool):
            async def complete(self, **kwargs):
                on_delta = kwargs.get("on_delta")
                if on_delta:
                    await on_delta("Hello")
                return SimpleNamespace(content="Hello world", tool_calls=None, finish_reason="stop", input_tokens=1, output_tokens=1)

        cm.pool = PrefixPool()
        rid3 = await _seed_run(sf, sid, status="running")
        entry3 = {"run_id": rid3, "partial_text": "", "cancel_event": asyncio.Event(), "operator_messages": asyncio.Queue(), "approval_ids": []}
        await cm._execute_run(sid, rid3, entry3)
        msgs3 = [m for m in await _assistant_rows(sf, sid) if m.run_id == rid3]
        assert len(msgs3) == 1 and msgs3[0].content == "Hello world"
        assert await _joined_deltas(sf, sid, rid3) == "Hello world"
    finally:
        await cm.aclose()


async def test_f5_flush_retry_recovers_and_persistent_failure_keeps_run_completed(env, monkeypatch):
    sf, _, _ = env
    sid = await _seed_chat_session(sf)
    orig_write = chat_mod.run_write_tx
    fail_state = {"remaining": 0}

    async def _wrapped_write(session_factory, fn):
        if fail_state["remaining"] > 0 and getattr(fn, "__name__", "") == "_batch_tx":
            fail_state["remaining"] -= 1
            raise RuntimeError("injected transient delta write failure")
        return await orig_write(session_factory, fn)

    monkeypatch.setattr(chat_mod, "run_write_tx", _wrapped_write)

    class StreamPool(_BaseFakePool):
        async def complete(self, *, on_delta=None, **kwargs):
            if on_delta:
                await on_delta("ChunkA-")
                await on_delta("ChunkB")
            return SimpleNamespace(content="ChunkA-ChunkB", tool_calls=None, finish_reason="stop", input_tokens=1, output_tokens=1)

    cm = ChatManager(sf, pool=StreamPool(), tool_runtime=_FakeToolRuntime(), tool_gate=_FakeToolGate())
    try:
        # Two transient failures absorbed by bounded retry -> deltas intact and equal content.
        rid1 = await _seed_run(sf, sid, status="running")
        fail_state["remaining"] = 2
        entry1 = {"run_id": rid1, "partial_text": "", "cancel_event": asyncio.Event(), "operator_messages": asyncio.Queue(), "approval_ids": []}
        await cm._execute_run(sid, rid1, entry1)
        st1 = await _run_status_map(sf, sid)
        assert st1[rid1][0] == "completed"
        msgs1 = [m for m in await _assistant_rows(sf, sid) if m.run_id == rid1]
        assert len(msgs1) == 1 and msgs1[0].content == "ChunkA-ChunkB"
        assert await _joined_deltas(sf, sid, rid1) == "ChunkA-ChunkB"

        # Persistent delta write failure (all attempts fail) does not fail a healthy run.
        fail_state["remaining"] = 10
        rid2 = await _seed_run(sf, sid, status="running")
        entry2 = {"run_id": rid2, "partial_text": "", "cancel_event": asyncio.Event(), "operator_messages": asyncio.Queue(), "approval_ids": []}
        await cm._execute_run(sid, rid2, entry2)
        fail_state["remaining"] = 0
        st2 = await _run_status_map(sf, sid)
        assert st2[rid2][0] == "completed"
        msgs2 = [m for m in await _assistant_rows(sf, sid) if m.run_id == rid2]
        assert len(msgs2) == 1 and msgs2[0].content == "ChunkA-ChunkB"
    finally:
        fail_state["remaining"] = 0
        await cm.aclose()


async def test_f4_dead_loop_409_revives_and_drains_queued_row(env, monkeypatch):
    sf, _, _ = env
    sid = await _seed_chat_session(sf)
    rid_existing = await _seed_run(sf, sid, status="queued")
    executed: list[str] = []

    cm = ChatManager(sf, tool_runtime=_FakeToolRuntime(), tool_gate=_FakeToolGate())

    async def _fake_exec(session_id, run_id, entry):
        executed.append(run_id)
        async def _tx(session):
            row = await session.get(ChatRun, run_id)
            if row is not None and row.status in ("queued", "running"):
                row.status = "completed"
                row.finished_at = datetime.now(timezone.utc)
        await run_write_tx(sf, _tx)

    monkeypatch.setattr(cm, "_execute_run", _fake_exec)
    try:
        # No loop in _session_tasks: DB queued row would wedge session with 409 forever on base.
        assert sid not in cm._session_tasks
        with pytest.raises(APIError) as ei:
            await cm.enqueue_message(sid, content="second message")
        assert ei.value.status_code == 409 and ei.value.code == "chat_run_active"

        assert await _wait_for(lambda: _status_is(sf, rid_existing, "completed"))
        assert rid_existing in executed

        # Session accepts new messages again once drained.
        res = await cm.enqueue_message(sid, content="after revival")
        assert res["run_id"] and await _wait_for(lambda: _status_is(sf, res["run_id"], "completed"))
        assert await _wait_for(lambda: _wait_idle(cm, sid))

        # Branch 1 (_active entry present, dead loop) also calls _ensure_session_loop before 409.
        rid_b1 = await _seed_run(sf, sid, status="queued")
        cm._active[sid] = {"run_id": "synthetic-active", "cancel_event": asyncio.Event()}
        with pytest.raises(APIError) as ei1:
            await cm.enqueue_message(sid, content="third message")
        assert ei1.value.status_code == 409 and ei1.value.code == "chat_run_active"
        assert sid in cm._session_tasks
        assert await _wait_for(lambda: _status_is(sf, rid_b1, "completed"))
        assert await _wait_for(lambda: _wait_idle(cm, sid))
    finally:
        await cm.aclose()


async def _wait_idle(cm: ChatManager, sid: str) -> bool:
    return sid not in cm._active


async def _status_is(sf, run_id: str, expected: str) -> bool:
    async def _q(session):
        return await session.scalar(select(ChatRun.status).where(ChatRun.id == run_id))
    return await run_read_tx(sf, _q) == expected


async def test_f4_claim_transient_errors_backoff_and_keep_loop_alive(env, monkeypatch):
    sf, _, _ = env
    sid = await _seed_chat_session(sf)
    rid = await _seed_run(sf, sid, status="queued")
    orig_claim = ChatManager._claim_next_run
    failures = {"n": 0}

    async def _flaky_claim(self, session_id):
        if failures["n"] < 2:
            failures["n"] += 1
            raise RuntimeError("simulated claim DB failure")
        return await orig_claim(self, session_id)

    monkeypatch.setattr(ChatManager, "_claim_next_run", _flaky_claim)
    cm = ChatManager(sf, tool_runtime=_FakeToolRuntime(), tool_gate=_FakeToolGate())

    async def _fake_exec(session_id, run_id, entry):
        async def _tx(session):
            row = await session.get(ChatRun, run_id)
            if row is not None:
                row.status = "completed"
                row.finished_at = datetime.now(timezone.utc)
        await run_write_tx(sf, _tx)

    monkeypatch.setattr(cm, "_execute_run", _fake_exec)
    try:
        t = asyncio.create_task(cm._session_loop(sid))
        assert await _wait_for(lambda: _status_is(sf, rid, "completed"), timeout=6.0)
        assert failures["n"] == 2
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
    finally:
        await cm.aclose()


async def test_f4_cancel_during_claim_and_execute_no_orphans_and_revival(env, monkeypatch):
    sf, _, _ = env
    sid = await _seed_chat_session(sf)
    rid1 = await _seed_run(sf, sid, status="queued")
    claim_calls = {"n": 0}
    claim_entered = asyncio.Event()
    orig_claim = ChatManager._claim_next_run

    async def _blocking_second_claim(self, session_id):
        claim_calls["n"] += 1
        if claim_calls["n"] == 3:
            # After first run completes, loop claims None (sleep 0.2) then third claim blocks.
            claim_entered.set()
            await asyncio.sleep(60)
        return await orig_claim(self, session_id)

    monkeypatch.setattr(ChatManager, "_claim_next_run", _blocking_second_claim)
    cm = ChatManager(sf, tool_runtime=_FakeToolRuntime(), tool_gate=_FakeToolGate())
    done_exec: list[str] = []

    async def _fast_exec(session_id, run_id, entry):
        done_exec.append(run_id)
        async def _tx(session):
            row = await session.get(ChatRun, run_id)
            if row is not None and row.status in ("queued", "running"):
                row.status = "completed"
                row.finished_at = datetime.now(timezone.utc)
        await run_write_tx(sf, _tx)

    monkeypatch.setattr(cm, "_execute_run", _fast_exec)
    try:
        loop_task = asyncio.create_task(cm._session_loop(sid))
        cm._session_tasks[sid] = loop_task
        assert await _wait_for(claim_entered.is_set, timeout=5.0)
        # Queue a new message (queued row) while loop is blocked mid-claim, then cancel loop.
        rid2 = await _seed_run(sf, sid, status="queued")
        loop_task.cancel()
        await asyncio.gather(loop_task, return_exceptions=True)
        # First run completed normally, was NOT cancelled by claim cancellation cleanup.
        assert await _status_is(sf, rid1, "completed")
        # Remaining queued row must get a revived live loop via finally revival check.
        assert await _wait_for(lambda: _status_is(sf, rid2, "completed"), timeout=6.0)
    finally:
        await cm.aclose()

    # Case: cancel during running _execute_run marks row cancelled (not left running).
    sid2 = await _seed_chat_session(sf)
    r_run = await _seed_run(sf, sid2, status="queued")
    started = asyncio.Event()
    cm2 = ChatManager(sf, tool_runtime=_FakeToolRuntime(), tool_gate=_FakeToolGate())

    async def _slow_exec(session_id, run_id, entry):
        started.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(cm2, "_execute_run", _slow_exec)
    try:
        cm2._ensure_session_loop(sid2)
        assert await _wait_for(started.is_set, timeout=5.0)
        task = cm2._session_tasks[sid2]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        st = await _run_status_map(sf, sid2)
        assert st[r_run][0] == "cancelled" and st[r_run][1] is not None

        # User-cancelled queued row must NOT resurrect a loop or get executed.
        r_q = await _seed_run(sf, sid2, status="queued")
        res_cancel = await cm2.cancel_run(r_q)
        assert res_cancel["status"] == "cancelled"
        cm2._schedule_queued_revival(sid2)
        await asyncio.sleep(0.5)
        assert await _status_is(sf, r_q, "cancelled")
    finally:
        await cm2.aclose()


async def test_f4_aclose_marks_leftover_queued_cancelled_and_idempotent(env, monkeypatch):
    sf, _, _ = env
    sid = await _seed_chat_session(sf)
    sid_q = await _seed_chat_session(sf)
    rid_running = await _seed_run(sf, sid, status="queued")
    # Separate session with a purely queued row and a tracked loop task in _session_tasks.
    rid_queued = await _seed_run(sf, sid_q, status="queued")
    started = asyncio.Event()
    cm = ChatManager(sf, tool_runtime=_FakeToolRuntime(), tool_gate=_FakeToolGate())

    async def _hang_exec(session_id, run_id, entry):
        started.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(cm, "_execute_run", _hang_exec)
    cm._ensure_session_loop(sid)
    dummy_q_loop = asyncio.create_task(asyncio.sleep(60))
    cm._session_tasks[sid_q] = dummy_q_loop
    assert await _wait_for(started.is_set, timeout=5.0)
    assert cm._session_tasks and cm._active

    await cm.aclose()
    st = await _run_status_map(sf, sid)
    st_q = await _run_status_map(sf, sid_q)
    assert st[rid_running][0] == "cancelled"
    assert st_q[rid_queued][0] == "cancelled"
    assert st_q[rid_queued][1] is not None
    assert cm._session_tasks == {} and cm._active == {}

    # Idempotent and safe with zero active sessions.
    await cm.aclose()
    fresh = ChatManager(sf, tool_runtime=_FakeToolRuntime(), tool_gate=_FakeToolGate())
    await fresh.aclose()
    await fresh.aclose()
