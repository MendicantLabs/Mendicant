"""L3 real-Uvicorn cross-router auth, CSRF, isolation, and SSE socket tests (W2-C).

Each test spawns a real ``uvicorn.Server`` subprocess bound to an ephemeral
loopback port. The subprocess bootstrap builds ``create_app(url)`` with all
routers and ``SecurityMiddleware`` registered exactly once before serving.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from mendicant.db.base import make_engine, session_factory as make_session_factory
from mendicant.db.models import (
    EngagementAsset,
    Fact,
    FactAsset,
    Finding,
    FindingEvidence,
    Goal,
    Intent,
    ToolApproval,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.evidence.service import link_evidence_to_finding
from tests.m1_auth_helpers import (
    SSEBlockReader,
    STRONG_PASSWORD,
    TEST_SECRET_KEY,
    csrf_header,
    free_port,
)

BOOTSTRAP_CODE = r"""
import asyncio
import json
import sys
from pathlib import Path

import uvicorn

from mendicant.api.app import create_app
from mendicant.db.base import make_engine, session_factory as make_session_factory
from mendicant.db.migrate import async_upgrade_database
from mendicant.db.seed import ensure_setup_token, recover_platform_state

url = sys.argv[1]
port = int(sys.argv[2])
db_parent = Path(sys.argv[3])


async def _main():
    await async_upgrade_database(url)
    tmp_engine = make_engine(url)
    tmp_sf = make_session_factory(tmp_engine)
    try:
        token_path = await ensure_setup_token(tmp_sf)
        await recover_platform_state(tmp_sf)
        (db_parent / "token_path_info.txt").write_text(str(token_path), encoding="utf-8")
    finally:
        await tmp_engine.dispose()

    app = create_app(url)

    pairs = []
    for route in app.routes:
        methods = getattr(route, "methods", None)
        path = getattr(route, "path", None)
        if methods and path:
            for m in methods:
                if m not in ("HEAD", "OPTIONS"):
                    pairs.append([m, path])
    (db_parent / "route_pairs.json").write_text(json.dumps(pairs), encoding="utf-8")
    (db_parent / "openapi_paths.json").write_text(json.dumps(sorted(app.openapi()["paths"].keys())), encoding="utf-8")

    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            workers=1,
            proxy_headers=False,
            log_level="warning",
        )
    )
    await server.serve()


asyncio.run(_main())
"""


@asynccontextmanager
async def running_l3_server(tmp_path: Path, monkeypatch):
    db_dir = tmp_path / "l3db"
    db_dir.mkdir(parents=True, exist_ok=True)
    db_file = db_dir / "app.db"
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    port = free_port()
    log_path = tmp_path / "uvicorn.log"
    log_fh = open(log_path, "wb")
    env = dict(os.environ)
    env["MENDICANT_SECRET_KEY"] = TEST_SECRET_KEY
    env["MENDICANT_DATA_DIR"] = str(db_dir / "data")
    env["MENDICANT_ARTIFACT_DIR"] = str(db_dir / "artifacts")
    env.pop("MENDICANT_DEV_LOCAL_EXECUTOR", None)
    env.pop("MENDICANT_PUBLIC_ORIGIN", None)
    env.pop("MENDICANT_SETUP_TOKEN", None)
    repo_root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = repo_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    proc = subprocess.Popen(
        [sys.executable, "-c", BOOTSTRAP_CODE, url, str(port), str(db_dir)],
        env=env,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
    )
    base_url = f"http://127.0.0.1:{port}"
    engine = make_engine(url)
    sf = make_session_factory(engine)

    try:
        deadline = asyncio.get_running_loop().time() + 35.0
        ready = False
        async with httpx.AsyncClient(base_url=base_url, timeout=2.0, trust_env=False) as probe:
            while asyncio.get_running_loop().time() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    resp = await probe.get("/api/ready")
                    if resp.status_code == 200 and resp.json().get("ready") is True:
                        ready = True
                        break
                except (httpx.HTTPError, OSError):
                    pass
                await asyncio.sleep(0.1)
        if not ready:
            proc.kill()
            proc.wait(timeout=10)
            log_fh.flush()
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
            raise RuntimeError(f"L3 Uvicorn server failed to become ready (rc={proc.poll()}):\n{tail}")

        # Verify materialized route pairs in the live subprocess have no duplicates.
        pairs_raw = json.loads((db_dir / "route_pairs.json").read_text(encoding="utf-8"))
        pairs = {(p[0], p[1]) for p in pairs_raw}
        assert len(pairs) == len(pairs_raw), "Duplicate (method, path) routes materialized in Uvicorn app"
        paths = set(json.loads((db_dir / "openapi_paths.json").read_text(encoding="utf-8")))
        assert "/api/tasks" in paths and "/api/tasks/{task_id}/overview" in paths
        assert "/api/tasks/{task_id}/graph/exploration" in paths and "/internal/traffic/ingest" in paths

        yield base_url, url, sf, db_dir
    finally:
        try:
            await engine.dispose()
        except Exception:
            pass
        if proc.poll() is None:
            proc.terminate()
            try:
                await asyncio.to_thread(proc.wait, 15)
            except subprocess.TimeoutExpired:
                proc.kill()
                await asyncio.to_thread(proc.wait, 10)
        log_fh.close()


async def _setup_admin(client: httpx.AsyncClient, db_dir: Path) -> None:
    token_file = db_dir / "setup_token.txt"
    assert token_file.is_file(), f"setup token file missing at {token_file}"
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    token = token_file.read_text(encoding="utf-8").strip()

    bad = await client.post("/api/setup", json={"token": "wrong-setup-token-0000", "password": STRONG_PASSWORD})
    assert bad.status_code == 403, bad.text
    ok = await client.post("/api/setup", json={"token": token, "password": STRONG_PASSWORD})
    assert ok.status_code == 200, ok.text
    set_cookies = ok.headers.get_list("set-cookie")
    joined = "\n".join(set_cookies).lower()
    assert "mendicant_session=" in joined and "httponly" in joined
    assert any(c.name == "mendicant_csrf" for c in client.cookies.jar)


async def _create_task_http(client: httpx.AsyncClient, name: str, domain: str) -> str:
    r = await client.post(
        "/api/tasks",
        json={
            "name": name,
            "scope": {"allowed_domains": [domain]},
            "objective": f"Objective for {name}",
        },
        headers=csrf_header(client),
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _client_with_cookies(base_url: str, cookies: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base_url,
        cookies=httpx.Cookies(cookies),
        timeout=httpx.Timeout(15.0, read=None),
        trust_env=False,
    )


@pytest.mark.asyncio
async def test_l3_first_run_auth_csrf_origin_and_protected_sweep(tmp_path, monkeypatch):
    monkeypatch.delenv("MENDICANT_PUBLIC_ORIGIN", raising=False)
    async with running_l3_server(tmp_path, monkeypatch) as (base_url, _url, _sf, db_dir):
        async with httpx.AsyncClient(base_url=base_url, timeout=10.0, trust_env=False) as anon:
            ready = await anon.get("/api/ready")
            assert ready.status_code == 200 and ready.json().get("setup_required") is True

            # Unauthenticated SSE request -> 401 JSON envelope, not SSE stream.
            sse_unauth = await anon.get("/api/events")
            assert sse_unauth.status_code == 401
            assert sse_unauth.headers["content-type"].startswith("application/json")
            assert sse_unauth.json()["error"]["code"] == "unauthenticated"

            sweep_paths = [
                "/api/tasks",
                "/api/tasks/some-task-id",
                "/api/dashboard/summary",
                "/api/findings",
                "/api/approvals",
                "/api/llm-profiles",
                "/api/mcp-servers",
                "/api/custom-tools",
                "/api/skills",
                "/api/workspace",
                "/api/system/audit-log",
                "/api/settings/system",
                "/api/settings/proxy",
                "/api/roles",
                "/api/events",
                "/api/traffic",
                "/api/tool-executions",
                "/api/llm-calls",
            ]
            for path in sweep_paths:
                resp = await anon.get(path)
                assert resp.status_code == 401, (path, resp.status_code, resp.text[:200])
                ct = resp.headers.get("content-type", "")
                assert ct.startswith("application/json"), (path, ct)
                body = resp.json()
                assert body["error"]["code"] == "unauthenticated", (path, body)

        # Authenticated session client after first-run setup.
        async with httpx.AsyncClient(base_url=base_url, timeout=10.0, trust_env=False) as client:
            await _setup_admin(client, db_dir)
            ready_after = await client.get("/api/ready")
            assert ready_after.json().get("setup_required") is False

            # CSRF missing / wrong / Origin evil -> 403.
            r_no_csrf = await client.post("/api/tasks", json={"name": "No CSRF"})
            assert r_no_csrf.status_code == 403
            r_wrong_csrf = await client.post(
                "/api/tasks", json={"name": "Wrong CSRF"}, headers={"X-CSRF-Token": "invalid-token-value"}
            )
            assert r_wrong_csrf.status_code == 403
            good_csrf = csrf_header(client)
            r_evil_origin = await client.post(
                "/api/tasks",
                json={"name": "Evil origin"},
                headers={**good_csrf, "Origin": "https://evil.example"},
            )
            assert r_evil_origin.status_code == 403 and r_evil_origin.json()["error"]["code"] == "origin_forbidden"

            # Valid CSRF + matching loopback Origin -> 200.
            r_ok = await client.post(
                "/api/tasks",
                json={"name": "Loopback origin task", "scope": {"allowed_domains": ["origin.example"]}},
                headers={**good_csrf, "Origin": base_url},
            )
            assert r_ok.status_code == 200, r_ok.text
            assert r_ok.json()["status"] == "draft"


@pytest.mark.asyncio
async def test_l3_cross_task_isolation_double_decide_and_optimistic_patch(tmp_path, monkeypatch):
    monkeypatch.delenv("MENDICANT_PUBLIC_ORIGIN", raising=False)
    async with running_l3_server(tmp_path, monkeypatch) as (base_url, _url, sf, db_dir):
        async with httpx.AsyncClient(base_url=base_url, timeout=15.0, trust_env=False) as client:
            await _setup_admin(client, db_dir)
            task_a = await _create_task_http(client, "Engagement A", "a.example.com")
            task_b = await _create_task_http(client, "Engagement B", "b.example.com")

            now = datetime.now(timezone.utc)

            async def _seed_isolation(session):
                # Assets: asset_only_a anchored exclusively to A; asset_b to B.
                from mendicant.db.models import AssetNode, Evidence

                asset_a = AssetNode(node_type="domain", value="a-only.example.com", in_scope=True, metadata_json={})
                asset_b = AssetNode(node_type="domain", value="b-only.example.com", in_scope=True, metadata_json={})
                session.add_all([asset_a, asset_b])
                await session.flush()
                session.add_all([
                    EngagementAsset(engagement_id=task_a, asset_node_id=asset_a.id, source="agent", in_scope=True, first_seen_at=now),
                    EngagementAsset(engagement_id=task_b, asset_node_id=asset_b.id, source="agent", in_scope=True, first_seen_at=now),
                ])
                goal_a = Goal(engagement_id=task_a, title="Goal A exclusive", status="active", completion_criteria={})
                goal_b = Goal(engagement_id=task_b, title="Goal B own", status="active", completion_criteria={})
                session.add_all([goal_a, goal_b])
                await session.flush()
                intent_a = Intent(engagement_id=task_a, goal_id=goal_a.id, instruction="Intent A exclusive", status="queued")
                intent_b = Intent(engagement_id=task_b, goal_id=goal_b.id, instruction="Intent B own", status="queued")
                session.add_all([intent_a, intent_b])
                await session.flush()
                fact_a = Fact(engagement_id=task_a, statement="Fact A exclusive marker", metadata_json={}, source_intent_id=intent_a.id)
                fact_b = Fact(engagement_id=task_b, statement="Fact B own", metadata_json={}, source_intent_id=intent_b.id)
                session.add_all([fact_a, fact_b])
                await session.flush()
                session.add_all([
                    FactAsset(fact_id=fact_a.id, asset_node_id=asset_a.id),
                    FactAsset(fact_id=fact_b.id, asset_node_id=asset_b.id),
                ])
                finding_a = Finding(engagement_id=task_a, title="Finding A", severity="high", status="candidate")
                session.add(finding_a)
                await session.flush()
                ev_a = Evidence(engagement_id=task_a, tool_name="curl", sha256="a" * 64, source="seed-a", acquired_at=now, finding_id=finding_a.id)
                ev_b = Evidence(engagement_id=task_b, tool_name="curl", sha256="b" * 64, source="seed-b", acquired_at=now)
                session.add_all([ev_a, ev_b])
                await session.flush()
                await link_evidence_to_finding(session, finding_a.id, ev_a.id)
                ap_a = ToolApproval(
                    engagement_id=task_a,
                    intent_id=intent_a.id,
                    tool_name="nmap",
                    args={"target": "a-only.example.com"},
                    args_sha256="c" * 64,
                    policy_revision=1,
                    status="pending",
                    safety_class="low_impact",
                    expires_at=now + timedelta(minutes=15),
                )
                session.add(ap_a)
                await session.flush()
                return {
                    "asset_a": asset_a.id,
                    "asset_b": asset_b.id,
                    "goal_a": goal_a.id,
                    "goal_b": goal_b.id,
                    "intent_a": intent_a.id,
                    "intent_b": intent_b.id,
                    "fact_a": fact_a.id,
                    "fact_b": fact_b.id,
                    "finding_a": finding_a.id,
                    "ev_a": ev_a.id,
                    "ev_b": ev_b.id,
                    "ap_a": ap_a.id,
                }

            ids = await run_write_tx(sf, _seed_isolation)
            csrf = csrf_header(client)

            # GET lists scoped to B never include A's exclusive nodes.
            g_b = await client.get(f"/api/tasks/{task_b}/goals")
            assert g_b.status_code == 200
            g_b_ids = {i["id"] for i in g_b.json()["items"]}
            assert ids["goal_b"] in g_b_ids and ids["goal_a"] not in g_b_ids

            i_b = await client.get(f"/api/tasks/{task_b}/intents")
            i_b_ids = {i["id"] for i in i_b.json()["items"]}
            assert ids["intent_a"] not in i_b_ids

            ag_b = await client.get(f"/api/tasks/{task_b}/graph/assets")
            assert ag_b.status_code == 200
            ag_b_ids = {n["id"] for n in ag_b.json()["nodes"]}
            assert ids["asset_a"] not in ag_b_ids and ids["asset_b"] in ag_b_ids

            eg_b = await client.get(f"/api/tasks/{task_b}/graph/exploration")
            assert eg_b.status_code == 200 and "nodes" in eg_b.json()
            eg_b_ids = {n["id"] for n in eg_b.json()["nodes"]}
            assert ids["goal_a"] not in eg_b_ids and ids["intent_a"] not in eg_b_ids and ids["fact_a"] not in eg_b_ids

            # Positive control: A's own exploration graph contains A's goal, intent, fact.
            eg_a = await client.get(f"/api/tasks/{task_a}/graph/exploration")
            eg_a_ids = {n["id"] for n in eg_a.json()["nodes"]}
            assert {ids["goal_a"], ids["intent_a"], ids["fact_a"]}.issubset(eg_a_ids)
            assert (await client.get(f"/api/intents/{ids['intent_a']}")).status_code == 200
            assert (await client.get(f"/api/findings/{ids['finding_a']}")).status_code == 200

            # Cross-engagement goal_id on intent creation rejected and never persisted.
            cross_goal = await client.post(
                f"/api/tasks/{task_b}/intents",
                json={"instruction": "Cross goal injection", "goal_id": ids["goal_a"]},
                headers=csrf,
            )
            assert cross_goal.status_code in (400, 404, 409, 422), cross_goal.text

            async def _cross_intent_count(session):
                return int(
                    (
                        await session.execute(
                            select(func.count())
                            .select_from(Intent)
                            .where(Intent.engagement_id == task_b, Intent.goal_id == ids["goal_a"])
                        )
                    ).scalar_one()
                )

            assert await run_read_tx(sf, _cross_intent_count) == 0

            # Cross-engagement evidence on verify rejected and finding stays candidate.
            verify_cross = await client.post(
                f"/api/findings/{ids['finding_a']}/verify",
                json={"evidence_ids": [ids["ev_b"]], "method": "human", "reviewer_note": "isolation"},
                headers=csrf,
            )
            assert verify_cross.status_code in (400, 404, 409), verify_cross.text
            assert "error" in verify_cross.json() and "code" in verify_cross.json()["error"]

            async def _finding_status(session):
                f = await session.get(Finding, ids["finding_a"])
                return f.status if f else None

            assert await run_read_tx(sf, _finding_status) == "candidate"

            # Cross-engagement evidence-links rejected and finding_evidence count unchanged.
            async def _fe_count(session):
                return int(
                    (
                        await session.execute(
                            select(func.count()).select_from(FindingEvidence).where(FindingEvidence.finding_id == ids["finding_a"])
                        )
                    ).scalar_one()
                )

            fe_before = await run_read_tx(sf, _fe_count)
            link_cross = await client.post(
                f"/api/findings/{ids['finding_a']}/evidence-links",
                json={"evidence_id": ids["ev_b"]},
                headers=csrf,
            )
            assert link_cross.status_code in (400, 404, 409, 422), link_cross.text
            assert "error" in link_cross.json()
            assert await run_read_tx(sf, _fe_count) == fe_before

            # Approvals task_id filter isolation.
            ap_for_b = await client.get("/api/approvals", params={"task_id": task_b})
            ap_for_a = await client.get("/api/approvals", params={"task_id": task_a})
            assert ids["ap_a"] not in {i["id"] for i in ap_for_b.json()["items"]}
            assert ids["ap_a"] in {i["id"] for i in ap_for_a.json()["items"]}

            # Concurrent double-decide via real HTTP from two separate clients -> one 200, one 409.
            cookies_snapshot = httpx.Cookies(client.cookies)
            async with _client_with_cookies(base_url, cookies_snapshot) as c1, _client_with_cookies(base_url, cookies_snapshot) as c2:
                d1, d2 = await asyncio.gather(
                    c1.post(f"/api/approvals/{ids['ap_a']}/approve", json={}, headers=csrf),
                    c2.post(f"/api/approvals/{ids['ap_a']}/approve", json={}, headers=csrf),
                )
            assert sorted([d1.status_code, d2.status_code]) == [200, 409], [(d1.status_code, d1.text), (d2.status_code, d2.text)]
            lose_body = (d1 if d1.status_code == 409 else d2).json()
            assert lose_body["error"]["code"]

            # Optimistic PATCH over real HTTP sockets: two concurrent same expected_state_version.
            det_a = (await client.get(f"/api/tasks/{task_a}")).json()
            sv = det_a["state_version"]
            p1, p2 = await asyncio.gather(
                client.patch(f"/api/tasks/{task_a}", json={"name": "Patch A1", "expected_state_version": sv}, headers=csrf),
                client.patch(f"/api/tasks/{task_a}", json={"name": "Patch A2", "expected_state_version": sv}, headers=csrf),
            )
            assert sorted([p1.status_code, p2.status_code]) == [200, 409], (p1.text, p2.text)
            p_err = (p1 if p1.status_code == 409 else p2).json()["error"]
            assert p_err["code"] == "state_version_conflict"
            assert p_err["details"].get("current_state_version") == sv + 1 or p_err["details"].get("state_version") == sv + 1


@pytest.mark.asyncio
async def test_l3_sse_real_socket_filter_reconnect_and_logout_revocation(tmp_path, monkeypatch):
    monkeypatch.delenv("MENDICANT_PUBLIC_ORIGIN", raising=False)
    async with running_l3_server(tmp_path, monkeypatch) as (base_url, _url, sf, db_dir):
        async with httpx.AsyncClient(base_url=base_url, timeout=15.0, trust_env=False) as api:
            await _setup_admin(api, db_dir)
            task_a = await _create_task_http(api, "SSE Task A", "sa.example.com")
            task_b = await _create_task_http(api, "SSE Task B", "sb.example.com")
            csrf = csrf_header(api)

            async def _fire_intent(tid: str, instruction: str) -> None:
                r = await api.post(
                    f"/api/tasks/{tid}/intents",
                    json={"instruction": instruction},
                    headers=csrf,
                )
                assert r.status_code == 200, r.text

            sse_cookies = httpx.Cookies(api.cookies)
            async with httpx.AsyncClient(
                base_url=base_url,
                cookies=sse_cookies,
                timeout=httpx.Timeout(15.0, read=None),
                trust_env=False,
            ) as sse_client:
                async with sse_client.stream("GET", f"/api/events?engagement_id={task_b}") as resp:
                    assert resp.status_code == 200
                    assert resp.headers["content-type"].startswith("text/event-stream")
                    assert "no-cache" in resp.headers.get("cache-control", "").lower()
                    reader = SSEBlockReader(resp)

                    # Emit A-only event first then B events via real HTTP API calls in server process.
                    await _fire_intent(task_a, "A exclusive SSE event never for B stream")
                    for i in range(3):
                        await _fire_intent(task_b, f"B SSE marker event {i}")

                    seen_b_frames: list[dict[str, Any]] = []
                    seen_ids: list[int] = []
                    saw_b_markers = 0
                    deadline = asyncio.get_running_loop().time() + 12.0
                    while asyncio.get_running_loop().time() < deadline and saw_b_markers < 3:
                        timeout_left = max(0.2, deadline - asyncio.get_running_loop().time())
                        ev_name, ev_id, _raw, data = await asyncio.wait_for(
                            reader.next_event_block(timeout=timeout_left), timeout=timeout_left + 1.0
                        )
                        if ev_name == "resync":
                            continue
                        seen_ids.append(ev_id)
                        assert data.get("engagement_id") != task_a, f"Leaked A event into B SSE stream: {data}"
                        assert data.get("engagement_id") == task_b
                        seen_b_frames.append(data)
                        if data.get("kind") == "intent.enqueued":
                            saw_b_markers += 1

                    assert saw_b_markers == 3, f"Expected 3 B intent events over real SSE socket, got {saw_b_markers}: {seen_b_frames}"
                    last_seen_id = max(x for x in seen_ids if x is not None)
                    assert last_seen_id > 0

                # Reconnect with Last-Event-ID header -> only strictly newer B events, no duplicate of last_seen_id.
                async with sse_client.stream(
                    "GET",
                    f"/api/events?engagement_id={task_b}",
                    headers={"Last-Event-ID": str(last_seen_id)},
                ) as resp2:
                    assert resp2.status_code == 200
                    reader2 = SSEBlockReader(resp2)
                    # Trigger B and A events after explicit cursor established.
                    await _fire_intent(task_b, "B reconnect post-cursor marker")
                    await _fire_intent(task_a, "A post-cursor marker")

                    reconnect_ids: list[int] = []
                    found_post = False
                    deadline2 = asyncio.get_running_loop().time() + 10.0
                    while asyncio.get_running_loop().time() < deadline2 and not found_post:
                        timeout_left = max(0.2, deadline2 - asyncio.get_running_loop().time())
                        ev_name, ev_id, _raw, data = await asyncio.wait_for(
                            reader2.next_event_block(timeout=timeout_left), timeout=timeout_left + 1.0
                        )
                        if ev_name == "resync":
                            continue
                        reconnect_ids.append(ev_id)
                        assert ev_id > last_seen_id
                        assert data.get("engagement_id") == task_b
                        if data.get("kind") == "intent.enqueued":
                            found_post = True
                    assert found_post, "Did not receive B post-reconnect event"
                    assert last_seen_id not in reconnect_ids
                    assert reconnect_ids == sorted(set(reconnect_ids))

            # Logout revokes session server-side: pre-logout cookie copy no longer works.
            old_cookies = httpx.Cookies(api.cookies)
            r_logout = await api.post("/api/auth/logout", headers=csrf)
            assert r_logout.status_code in (200, 204), r_logout.text

        async with _client_with_cookies(base_url, old_cookies) as stale_client:
            r_stale = await stale_client.get("/api/tasks")
            assert r_stale.status_code == 401 and r_stale.json()["error"]["code"] == "unauthenticated"
            # Even with CSRF header from old cookie, revoked session returns 401 (not 403).
            old_csrf = next((c.value for c in old_cookies.jar if c.name == "mendicant_csrf"), "")
            r_stale_post = await stale_client.post("/api/tasks", json={"name": "Revoked"}, headers={"X-CSRF-Token": old_csrf})
            assert r_stale_post.status_code == 401
