"""Tests for internal traffic ingest and traffic action shortcuts (W2-C)."""

from __future__ import annotations

import base64
import secrets
import uuid

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from mendicant.api.errors import APIError, register_error_handlers
from mendicant.api.routers import internal, traffic_actions, traffic_read
from mendicant.db.base import make_engine, session_factory as make_session_factory
from mendicant.db.models import (
    ActivityEvent,
    AuditLog,
    AssetNode,
    ChatSession,
    Engagement,
    Evidence,
    Finding,
    FindingAsset,
    FindingEvidence,
    TrafficInteraction,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.evidence.artifacts import read_artifact_bytes, save_artifact
from mendicant.security.middleware import SecurityMiddleware
from tests.m1_auth_helpers import fresh_migrated_db


@pytest_asyncio.fixture
async def sf_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MENDICANT_ARTIFACT_DIR", str(tmp_path / "artifacts"))
    url = await fresh_migrated_db(tmp_path, "traffic.db")
    engine = make_engine(url)
    sf = make_session_factory(engine)
    try:
        yield sf, tmp_path
    finally:
        await engine.dispose()


def _ingest_app(sf) -> FastAPI:
    app = FastAPI()
    app.state.session_factory = sf
    register_error_handlers(app)
    app.include_router(internal.router)
    app.include_router(traffic_read.router)
    app.add_middleware(SecurityMiddleware)
    return app


def _actions_app(sf, chat_mgr=None) -> FastAPI:
    app = FastAPI()
    app.state.session_factory = sf
    if chat_mgr is not None:
        app.state.chat_manager = chat_mgr
    register_error_handlers(app)
    app.include_router(traffic_actions.router)
    return app


async def _seed_engagement(sf, name: str = "Proxy task") -> str:
    async def _tx(session):
        e = Engagement(name=name, scope_json={"allowed_domains": ["lab.example.com"]}, status="running")
        session.add(e)
        await session.flush()
        return e.id

    return await run_write_tx(sf, _tx)


@pytest.mark.asyncio
async def test_ingest_auth_origin_and_attribution(sf_env, monkeypatch):
    sf, tmp_path = sf_env
    token = secrets.token_hex(24)
    monkeypatch.setenv("MENDICANT_INTERNAL_TOKEN", token)
    eid = await _seed_engagement(sf)
    other_eid = await _seed_engagement(sf, "Second task")

    app = _ingest_app(sf)
    app.state.task_tag_map = {"proxy-slot-7": other_eid}
    auth = {"Authorization": f"Bearer {token}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", timeout=15.0) as client:
        # Missing bearer -> 401; wrong bearer -> 401.
        r_no = await client.post("/internal/traffic/ingest", json={"batch": [{"url": "http://lab.example.com/"}]})
        assert r_no.status_code == 401 and r_no.json()["error"]["code"] == "unauthenticated"
        r_wrong = await client.post(
            "/internal/traffic/ingest",
            json={"batch": []},
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert r_wrong.status_code == 401

        # Valid bearer + browser Origin -> 403 origin_forbidden.
        r_origin = await client.post(
            "/internal/traffic/ingest",
            json={"batch": []},
            headers={**auth, "Origin": "http://evil.example"},
        )
        assert r_origin.status_code == 403 and r_origin.json()["error"]["code"] == "origin_forbidden"

        b64_body = base64.b64encode(b"binary\x00response-body").decode("ascii")
        long_header_val = "h" * 5000
        batch = [
            {
                "method": "post",
                "url": "http://lab.example.com:8080/login?next=/home",
                "status_code": 200,
                "req_headers": {"Content-Type": "application/json", "X-Long": long_header_val},
                "req_body": '{"user":"alice"}',
                "res_headers": {"content-type": "text/plain"},
                "res_body": "welcome-body-text",
                "task_tag": eid,
            },
            {
                "method": "GET",
                "scheme": "https",
                "host": "other.example.com",
                "path": "/api/v1",
                "status_code": 403,
                "res_body_b64": b64_body,
                "task_tag": "proxy-slot-7",
            },
            {
                "method": "GET",
                "url": "https://unresolved.example.net/health",
                "status_code": 200,
                "task_tag": "unknown-proxy-tag-123",
            },
        ]
        r_ok = await client.post("/internal/traffic/ingest", json={"batch": batch}, headers=auth)
        assert r_ok.status_code == 200, r_ok.text
        res = r_ok.json()
        assert res["inserted"] == 3 and len(res["ids"]) == 3 and len(set(res["ids"])) == 3
        ids = res["ids"]

        # Track 3 /api/traffic GET is protected by session middleware (no session -> 401).
        tr = await client.get("/api/traffic")
        assert tr.status_code == 401

        # Explicit nonexistent engagement_id falls back to task_tag if valid, else None.
        r_fb = await client.post(
            "/internal/traffic/ingest",
            json={
                "engagement_id": str(uuid.uuid4()),
                "task_tag": eid,
                "batch": [{"url": "http://lab.example.com/fallback"}],
            },
            headers=auth,
        )
        assert r_fb.status_code == 200
        fb_id = r_fb.json()["ids"][0]

    async def _verify(session):
        rows = [await session.get(TrafficInteraction, tid) for tid in ids]
        ev_rows = list(
            (
                await session.execute(
                    select(ActivityEvent).where(ActivityEvent.kind == "traffic.recorded")
                )
            ).scalars().all()
        )
        art_req = await read_artifact_bytes(session, rows[0].req_body_artifact_id)
        art_res = await read_artifact_bytes(session, rows[0].res_body_artifact_id)
        art_b64 = await read_artifact_bytes(session, rows[1].res_body_artifact_id)
        fb_row = await session.get(TrafficInteraction, fb_id)
        return rows, ev_rows, art_req, art_res, art_b64, fb_row

    rows, ev_rows, art_req, art_res, art_b64, fb_row = await run_read_tx(sf, _verify)
    assert art_req == b'{"user":"alice"}' and art_res == b"welcome-body-text"
    assert art_b64 == b"binary\x00response-body"
    assert len(rows[0].req_headers["X-Long"]) == 4096
    assert rows[0].method == "POST" and rows[0].port == 8080 and rows[0].path == "/login?next=/home"
    assert rows[0].engagement_id == eid and rows[0].proxy_task_tag == eid and rows[0].tool_execution_id is None
    assert rows[1].scheme == "https" and rows[1].port == 443 and rows[1].engagement_id == other_eid
    assert rows[1].proxy_task_tag == "proxy-slot-7"
    assert rows[2].engagement_id is None and rows[2].proxy_task_tag == "unknown-proxy-tag-123"
    assert fb_row.engagement_id == eid

    # Coalesced event: exactly 1 event for batch of 3 (plus 1 for fallback batch).
    ev3 = [e for e in ev_rows if e.payload.get("batch_count") == 3]
    assert len(ev3) == 1 and len(ev_rows) == 2
    payload = ev3[0].payload
    assert payload["sample_ids"] == ids[:5]
    assert isinstance(payload["sample_ids"], list) and all(isinstance(x, int) for x in payload["sample_ids"])
    assert "top_hosts" in payload


@pytest.mark.asyncio
async def test_ingest_atomic_validation_empty_oversized_and_truncation(sf_env, monkeypatch):
    sf, tmp_path = sf_env
    token = secrets.token_hex(24)
    monkeypatch.setenv("MENDICANT_INTERNAL_TOKEN", token)
    auth = {"Authorization": f"Bearer {token}"}
    app = _ingest_app(sf)

    async def _counts(session):
        t_cnt = int((await session.execute(select(func.count()).select_from(TrafficInteraction))).scalar_one())
        ev_cnt = int((await session.execute(select(func.count()).select_from(ActivityEvent).where(ActivityEvent.kind == "traffic.recorded"))).scalar_one())
        return t_cnt, ev_cnt

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", timeout=30.0) as client:
        for bad in ([{"url": "http://a.test"}], {"batch": "not-a-list"}, {}):
            r = await client.post("/internal/traffic/ingest", json=bad, headers=auth)
            assert r.status_code == 400, (bad, r.text)

        r_empty = await client.post("/internal/traffic/ingest", json={"batch": []}, headers=auth)
        assert r_empty.status_code == 200 and r_empty.json() == {"inserted": 0, "ids": []}

        before = await run_read_tx(sf, _counts)

        # Invalid scheme mixed after valid item -> entire batch 400, nothing inserted.
        r_bad_scheme = await client.post(
            "/internal/traffic/ingest",
            json={
                "batch": [
                    {"url": "http://valid.example.com/ok"},
                    {"url": "ftp://bad.example.com/pub"},
                ]
            },
            headers=auth,
        )
        assert r_bad_scheme.status_code == 400 and r_bad_scheme.json()["error"]["code"] == "invalid_traffic_url"

        r_file_scheme = await client.post(
            "/internal/traffic/ingest",
            json={"batch": [{"scheme": "file", "host": "localhost", "path": "/etc/passwd"}]},
            headers=auth,
        )
        assert r_file_scheme.status_code == 400

        # Oversized batch 501 items -> 400 and nothing inserted.
        big_batch = [{"url": "http://ok.example.com/x"} for _ in range(501)]
        r_big = await client.post("/internal/traffic/ingest", json={"batch": big_batch}, headers=auth)
        assert r_big.status_code == 400 and r_big.json()["error"]["code"] == "batch_too_large"
        assert await run_read_tx(sf, _counts) == before

        # Oversized body (>2 MiB) truncated and flagged; batch of 201 chunks into 200 + 1 cleanly.
        large_text = "A" * (2 * 1024 * 1024 + 500)
        chunk_batch = [{"method": "GET", "url": f"http://bulk.example.com/{i}"} for i in range(201)]
        r_chunk = await client.post("/internal/traffic/ingest", json={"batch": chunk_batch}, headers=auth)
        assert r_chunk.status_code == 200 and r_chunk.json()["inserted"] == 201

        r_trunc = await client.post(
            "/internal/traffic/ingest",
            json={"batch": [{"method": "PUT", "url": "http://bulk.example.com/big", "res_body": large_text}]},
            headers=auth,
        )
        assert r_trunc.status_code == 200
        tid = r_trunc.json()["ids"][0]

    async def _verify_all(session):
        t = await session.get(TrafficInteraction, tid)
        raw = await read_artifact_bytes(session, t.res_body_artifact_id)
        evs = list((await session.execute(select(ActivityEvent).where(ActivityEvent.kind == "traffic.recorded"))).scalars().all())
        return t, raw, evs

    t_trunc, raw_body, evs = await run_read_tx(sf, _verify_all)
    assert t_trunc.res_truncated is True and len(raw_body) == 2 * 1024 * 1024
    assert raw_body[:10] == b"A" * 10
    batch_counts = sorted(int(e.payload["batch_count"]) for e in evs)
    assert batch_counts == [1, 1, 200]


class FakeChatManager:
    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.raise_active = False

    async def enqueue_message(self, session_id: str, *, content: str, steer_active_run: bool = False, **kwargs):
        self.calls.append((session_id, content, {"steer_active_run": steer_active_run, **kwargs}))
        if self.raise_active and not steer_active_run:
            raise APIError(409, "chat_run_active", "A chat run is already active for this session")
        return {"run_id": "run-x", "message_id": 42}


@pytest.mark.asyncio
async def test_traffic_send_to_chat_and_finding_shortcuts(sf_env):
    sf, tmp_path = sf_env
    eid = await _seed_engagement(sf, "Finding task")
    chat_mgr = FakeChatManager()
    app = _actions_app(sf, chat_mgr)

    async def _seed_traffic(session):
        art = await save_artifact(session, b"<html>csrf value</html>", engagement_id=eid, kind="http_res_body", mime_type="text/html")
        req_art = await save_artifact(session, b"GET /id=1", engagement_id=eid, kind="http_req_body", mime_type="text/plain")
        t1 = TrafficInteraction(
            engagement_id=eid,
            method="GET",
            scheme="http",
            host="vuln.example.com",
            port=8080,
            path="/view?item=7",
            status_code=200,
            req_headers={},
            res_headers={"content-type": "text/html"},
            res_body_artifact_id=art.id,
            req_body_artifact_id=req_art.id,
        )
        t_empty = TrafficInteraction(
            engagement_id=eid,
            method="POST",
            scheme="http",
            host="192.168.50.9",
            port=80,
            path="/ping",
            status_code=204,
            req_headers={},
            res_headers={},
        )
        cs = ChatSession(kind="task", title="Investigate", engagement_id=eid, archived=False)
        cs_arch = ChatSession(kind="standalone", title="Archived", archived=True)
        cs_retest = ChatSession(
            kind="retest",
            participant_role="retester",
            participant_subject_id="retest-1",
            participant_incarnation_id="retest-1",
            title="Historical retest",
            engagement_id=eid,
            archived=False,
        )
        session.add_all([t1, t_empty, cs, cs_arch, cs_retest])
        await session.flush()
        return t1.id, t_empty.id, cs.id, cs_arch.id, cs_retest.id, art.sha256

    tid, t_empty_id, cs_id, cs_arch_id, cs_retest_id, art_sha = await run_write_tx(sf, _seed_traffic)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r_missing_t = await client.post("/api/traffic/999999/send-to-chat", json={"chat_session_id": cs_id})
        assert r_missing_t.status_code == 404 and r_missing_t.json()["error"]["code"] == "traffic_not_found"

        r_missing_cs = await client.post(f"/api/traffic/{tid}/send-to-chat", json={"chat_session_id": str(uuid.uuid4())})
        assert r_missing_cs.status_code == 404 and r_missing_cs.json()["error"]["code"] == "chat_session_not_found"
        r_arch_cs = await client.post(f"/api/traffic/{tid}/send-to-chat", json={"chat_session_id": cs_arch_id})
        assert r_arch_cs.status_code == 404
        r_retest = await client.post(
            f"/api/traffic/{tid}/send-to-chat", json={"chat_session_id": cs_retest_id}
        )
        assert r_retest.status_code == 409
        assert r_retest.json()["error"]["code"] == "participant_route_required"
        assert chat_mgr.calls == []

        r_ok = await client.post(f"/api/traffic/{tid}/send-to-chat", json={"chat_session_id": cs_id})
        assert r_ok.status_code == 202, r_ok.text
        j = r_ok.json()
        assert j == {"chat_session_id": cs_id, "run_id": "run-x", "message_id": 42, "traffic_id": tid}
        assert len(chat_mgr.calls) == 1
        called_sid, content, extra = chat_mgr.calls[0]
        assert called_sid == cs_id and extra["steer_active_run"] is False
        assert "vuln.example.com" in content and "/view?item=7" in content and "200" in content and str(tid) in content

        chat_mgr.raise_active = True
        r_409 = await client.post(f"/api/traffic/{tid}/send-to-chat", json={"chat_session_id": cs_id})
        assert r_409.status_code == 409 and r_409.json()["error"]["code"] == "chat_run_active"
        r_steer = await client.post(
            f"/api/traffic/{tid}/send-to-chat",
            json={"chat_session_id": cs_id, "steer_active_run": True},
        )
        assert r_steer.status_code == 202 and chat_mgr.calls[-1][2]["steer_active_run"] is True

        r_f = await client.post(
            f"/api/traffic/{tid}/finding",
            json={"title": "Reflected XSS candidate", "severity": "high"},
        )
        assert r_f.status_code == 200, r_f.text
        fbody = r_f.json()
        assert fbody["status"] == "candidate" and fbody["finding_id"] == fbody["id"]
        assert len(fbody["evidence_ids"]) == 1

        r_f2 = await client.post(f"/api/traffic/{t_empty_id}/finding", json={})
        assert r_f2.status_code == 200 and r_f2.json()["evidence_ids"] == []

        assert (await client.post(f"/api/traffic/{tid}/finding", json={"severity": "bogus"})).status_code == 400
        assert (await client.post("/api/traffic/999999/finding", json={})).status_code == 404

    async def _verify_finding(session):
        f = await session.get(Finding, fbody["finding_id"])
        ev = await session.get(Evidence, fbody["evidence_ids"][0])
        fa_cnt = int((await session.execute(select(func.count()).select_from(FindingAsset).where(FindingAsset.finding_id == f.id))).scalar_one())
        fe_cnt = int((await session.execute(select(func.count()).select_from(FindingEvidence).where(FindingEvidence.finding_id == f.id, FindingEvidence.evidence_id == ev.id))).scalar_one())
        host_asset = (await session.execute(select(AssetNode).where(AssetNode.node_type == "domain", AssetNode.value == "vuln.example.com"))).scalars().first()
        ip_node = (await session.execute(select(AssetNode).where(AssetNode.node_type == "ip", AssetNode.value == "192.168.50.9"))).scalars().first()
        ip_link = int((await session.execute(select(func.count()).select_from(FindingAsset).where(FindingAsset.finding_id == r_f2.json()["finding_id"], FindingAsset.asset_node_id == ip_node.id))).scalar_one()) if ip_node else 0
        audits = int((await session.execute(select(func.count()).select_from(AuditLog).where(AuditLog.action.in_(("traffic.sent_to_chat", "traffic.finding_created"))))).scalar_one())
        return f, ev, fa_cnt, fe_cnt, host_asset, ip_link, audits

    f, ev, fa_cnt, fe_cnt, host_asset, ip_link, audits = await run_read_tx(sf, _verify_finding)
    assert f.status == "candidate" and f.severity == "high" and f.engagement_id == eid
    assert ev.sha256 == art_sha and ev.artifact_id is not None
    assert ev.traffic_interaction_id == tid and ev.engagement_id == eid
    assert ev.tool_name == "http_request" and ev.source == f"traffic_interaction:{tid}"
    assert fa_cnt == 1 and fe_cnt == 1 and host_asset is not None and ip_link == 1
    assert audits >= 4
