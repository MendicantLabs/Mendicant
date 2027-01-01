"""Single-active admission, worker concurrency 4/1..16, and assessment data scoping tests."""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from sqlalchemy import func, select

from mendicant.db.models import (
    Engagement,
    EngagementAsset,
    Finding,
    Goal,
    Intent,
    LLMProfile,
    LLMUsageEvent,
    ToolExecution,
    TrafficInteraction,
    WorkerRuntime,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.security.redaction import clear_registered_secrets
from tests.m1_auth_helpers import authed_asgi_context, csrf_header
from tests.support.mock_openai_server import MockLLMServer

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _clean_secrets():
    clear_registered_secrets()
    yield
    clear_registered_secrets()


def _empty_planner_payload() -> str:
    return json.dumps({"think_summary": "idle", "plan_updates": [], "emit_intents": [], "prove_goals": []})


def _enable_test_local_executor(app) -> None:
    """Explicitly opt these lifecycle fixtures into the development executor."""
    app.state.allow_local_executor = True
    app.state.tool_runtime.allow_local_executor = True
    app.state.tool_runtime.executor.allow_local = True
    app.state.task_manager.dev_local_executor = True


async def _seed_mock_profile(sf, base_url: str) -> None:
    async def _w(s):
        s.add(
            LLMProfile(
                id="prof-m6-default",
                name="Mock default profile",
                provider="custom",
                provider_type="openai_compatible",
                protocol="openai_chat",
                model="mock-model",
                base_url=base_url,
                is_default=True,
                enabled=True,
                max_concurrent=0,
                context_window_k=32,
                max_tokens=1024,
                timeout_s=10.0,
            )
        )

    await run_write_tx(sf, _w)


async def _seed_goal(sf, eid: str) -> None:
    async def _w(s):
        s.add(
            Goal(
                id=str(uuid.uuid4()),
                engagement_id=eid,
                title="Perimeter assessment goal",
                description="Perimeter assessment goal",
                status="active",
                completion_criteria=["Record facts"],
                priority=5,
                position=0,
            )
        )

    await run_write_tx(sf, _w)


async def _make_draft(client, name: str, *, concurrency: int | None = None, objective: str | None = None) -> dict:
    body = {
        "name": name,
        "objective": objective or f"Authorized objective for {name}",
        "scope": {"allowed_networks": ["127.0.0.1/32"]},
        "mode": "guided",
        "config": {"planner_fallback_tick_s": 300},
    }
    if concurrency is not None:
        body["concurrency"] = concurrency
    r = await client.post("/api/tasks", json=body, headers=csrf_header(client))
    assert r.status_code in (200, 201), r.text
    return r.json()


@pytest.mark.asyncio
async def test_concurrency_defaults_range_and_description_mapping(tmp_path):
    async with authed_asgi_context(tmp_path) as (app, client, url, _):
        d1 = await _make_draft(client, "Saved assessment one")
        assert d1["status"] == "draft"
        assert d1["concurrency"] == 4
        assert d1["objective"] == "Authorized objective for Saved assessment one"
        assert d1["description"] == d1["objective"]

        d2 = await _make_draft(client, "Saved assessment two", concurrency=11)
        assert d2["concurrency"] == 11

        # Explicit stored concurrency survives PATCH on other fields and DB reads.
        r = await client.patch(f"/api/tasks/{d2['id']}", json={"objective": "Updated objective text"}, headers=csrf_header(client))
        assert r.status_code == 200 and r.json()["concurrency"] == 11

        for bad in (0, 17, -1, True):
            br = await client.post(
                "/api/tasks",
                json={"name": f"Bad conc {bad}", "scope": {"allowed_networks": ["127.0.0.1"]}, "concurrency": bad},
                headers=csrf_header(client),
            )
            assert br.status_code in (400, 422), f"{bad} -> {br.status_code}"

        # Draft overview never computes elapsed time from creation timestamp.
        ov = await client.get(f"/api/tasks/{d1['id']}/overview")
        assert ov.status_code == 200 and ov.json()["budget"]["elapsed_s"] == 0.0

        # Simulate a pre-existing R4 row stored with concurrency 3.
        async def _set_old(s):
            row = await s.get(Engagement, d2["id"])
            row.concurrency = 3

        await run_write_tx(app.state.session_factory, _set_old)
        again = (await client.get(f"/api/tasks/{d2['id']}")).json()
        assert again["concurrency"] == 3


@pytest.mark.asyncio
async def test_single_active_admission_via_api_start_pause_resume_and_concurrent_race(tmp_path):
    srv = MockLLMServer()
    srv.responder = lambda protocol, body: {"content": _empty_planner_payload()} if not body.get("tools") else {"content": "ok"}
    try:
        async with authed_asgi_context(tmp_path) as (app, client, url, _):
            _enable_test_local_executor(app)
            sf = app.state.session_factory
            await _seed_mock_profile(sf, srv.base_url)
            a = await _make_draft(client, "Assessment Alpha", concurrency=2)
            b = await _make_draft(client, "Assessment Beta", concurrency=2)
            c = await _make_draft(client, "Assessment Gamma", concurrency=2)
            for tid in (a["id"], b["id"], c["id"]):
                await _seed_goal(sf, tid)

            ra = await client.post(f"/api/tasks/{a['id']}/start", json={}, headers=csrf_header(client))
            assert ra.status_code == 200 and ra.json()["status"] == "running", ra.text

            # Starting another assessment is rejected with clear feedback and active assessment info.
            rb = await client.post(f"/api/tasks/{b['id']}/start", json={}, headers=csrf_header(client))
            assert rb.status_code == 409, rb.text
            eb = rb.json()["error"]
            assert eb["code"] == "max_running_tasks_reached"
            assert eb["details"]["max_running_tasks"] == 1
            assert eb["details"]["active_task_id"] == a["id"]
            assert "assessment" in eb["message"].lower()

            # Idempotent start on the already-running assessment succeeds.
            ra2 = await client.post(f"/api/tasks/{a['id']}/start", json={}, headers=csrf_header(client))
            assert ra2.status_code == 200 and ra2.json()["status"] == "running"

            # Resume is also gated while another assessment is running.
            await client.patch(f"/api/tasks/{b['id']}", json={"objective": "B ready"}, headers=csrf_header(client))
            # Simulate a paused saved assessment for resume check.
            async def _pause_b_row(s):
                row = await s.get(Engagement, b["id"])
                row.status = "paused"

            await run_write_tx(sf, _pause_b_row)
            rb_res = await client.post(f"/api/tasks/{b['id']}/resume", json={}, headers=csrf_header(client))
            assert rb_res.status_code == 409 and rb_res.json()["error"]["code"] == "max_running_tasks_reached"

            # Draining pausing/stopping statuses block new starts.
            for st in ("pausing", "stopping"):
                async def _set_st(s, st=st):
                    row = await s.get(Engagement, b["id"])
                    row.status = st

                await run_write_tx(sf, _set_st)
                rc = await client.post(f"/api/tasks/{c['id']}/start", json={}, headers=csrf_header(client))
                assert rc.status_code == 409, f"status {st} did not block"

            async def _restore_b(s):
                row = await s.get(Engagement, b["id"])
                row.status = "paused"

            await run_write_tx(sf, _restore_b)

            # Pause A safely -> another saved assessment can resume. Start remains draft-only.
            pa = await client.post(f"/api/tasks/{a['id']}/pause", json={}, headers=csrf_header(client))
            assert pa.status_code == 200 and pa.json()["status"] == "paused", pa.text
            rb_invalid_start = await client.post(f"/api/tasks/{b['id']}/start", json={}, headers=csrf_header(client))
            assert rb_invalid_start.status_code == 409
            assert rb_invalid_start.json()["error"]["code"] == "invalid_transition"
            rb_start = await client.post(f"/api/tasks/{b['id']}/resume", json={}, headers=csrf_header(client))
            assert rb_start.status_code == 200 and rb_start.json()["status"] == "running", rb_start.text

            # While B running, resuming paused A is rejected.
            rres_a = await client.post(f"/api/tasks/{a['id']}/resume", json={}, headers=csrf_header(client))
            assert rres_a.status_code == 409

            # Complete B -> permits resuming A.
            cb = await client.post(f"/api/tasks/{b['id']}/complete", json={}, headers=csrf_header(client))
            assert cb.status_code == 200 and cb.json()["status"] == "completed", cb.text
            rres_a2 = await client.post(f"/api/tasks/{a['id']}/resume", json={}, headers=csrf_header(client))
            assert rres_a2.status_code == 200 and rres_a2.json()["status"] == "running", rres_a2.text

            # Concurrent admission race for two different saved assessments while none running.
            st_a = await client.post(f"/api/tasks/{a['id']}/stop", json={}, headers=csrf_header(client))
            assert st_a.status_code == 200
            # B is completed; reopen to paused or use fresh saved assessments for clean race.
            d = await _make_draft(client, "Race candidate D")
            e = await _make_draft(client, "Race candidate E")
            await _seed_goal(sf, d["id"])
            await _seed_goal(sf, e["id"])
            results = await asyncio.gather(
                client.post(f"/api/tasks/{d['id']}/start", json={}, headers=csrf_header(client)),
                client.post(f"/api/tasks/{e['id']}/start", json={}, headers=csrf_header(client)),
            )
            codes = sorted(r.status_code for r in results)
            assert codes == [200, 409], [(r.status_code, r.text[:200]) for r in results]

            async def _count_active(s):
                return int(
                    await s.scalar(
                        select(func.count()).select_from(Engagement).where(Engagement.status.in_(("running", "starting")))
                    )
                    or 0
                )

            assert await run_read_tx(sf, _count_active) == 1

            mgr = getattr(app.state, "task_manager", None)
            if mgr is not None:
                await mgr.aclose()
    finally:
        srv.stop()


@pytest.mark.asyncio
async def test_live_worker_scaling_and_allocation_counts(tmp_path):
    srv = MockLLMServer()
    srv.responder = lambda protocol, body: {"content": _empty_planner_payload()} if not body.get("tools") else {"content": "ok"}
    try:
        async with authed_asgi_context(tmp_path) as (app, client, url, _):
            _enable_test_local_executor(app)
            sf = app.state.session_factory
            await _seed_mock_profile(sf, srv.base_url)
            a = await _make_draft(client, "Scale target")
            assert a["concurrency"] == 4
            await _seed_goal(sf, a["id"])

            r = await client.post(f"/api/tasks/{a['id']}/start", json={}, headers=csrf_header(client))
            assert r.status_code == 200, r.text

            ov0 = (await client.get(f"/api/tasks/{a['id']}/overview")).json()
            wa0 = ov0["worker_allocation"]
            assert wa0["configured"] == 4 and wa0["allocated"] == 4 and wa0["executing"] == 0

            pr = await client.patch(f"/api/tasks/{a['id']}", json={"concurrency": 6}, headers=csrf_header(client))
            assert pr.status_code == 200 and pr.json()["concurrency"] == 6
            ov1 = (await client.get(f"/api/tasks/{a['id']}/overview")).json()
            wa1 = ov1["worker_allocation"]
            assert wa1["configured"] == 6 and wa1["allocated"] == 6 and wa1["available_slots"] == 0
            assert wa1["executing"] == 0 and wa1["source"] == "live_engine"

            pr2 = await client.patch(f"/api/tasks/{a['id']}", json={"concurrency": 2}, headers=csrf_header(client))
            assert pr2.status_code == 200
            ov2 = (await client.get(f"/api/tasks/{a['id']}/overview")).json()
            assert ov2["worker_allocation"]["allocated"] == 2
            assert ov2["worker_allocation"]["available_slots"] == 0

            mgr = getattr(app.state, "task_manager", None)
            if mgr is not None:
                await mgr.aclose()
    finally:
        srv.stop()


@pytest.mark.asyncio
async def test_scoped_filters_shared_assets_and_dashboard_stats_and_max_setting(tmp_path):
    async with authed_asgi_context(tmp_path) as (app, client, url, _):
        sf = app.state.session_factory
        a = await _make_draft(client, "Scope A", concurrency=6)
        b = await _make_draft(client, "Scope B", concurrency=2)
        aid, bid = a["id"], b["id"]

        # max_running_tasks deprecation: API returns effective 1 and rejects >1.
        sys_get = (await client.get("/api/settings/system")).json()
        assert sys_get["max_running_tasks"] == 1
        bad_put = await client.put("/api/settings/system", json={"max_running_tasks": 3}, headers=csrf_header(client))
        assert bad_put.status_code == 400
        assert "deprecated" in bad_put.json()["error"]["message"].lower()
        ok_put = await client.put("/api/settings/system", json={"max_running_tasks": 1}, headers=csrf_header(client))
        assert ok_put.status_code == 200 and ok_put.json()["max_running_tasks"] == 1

        fa, fb, fs = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        ax, ay = str(uuid.uuid4()), str(uuid.uuid4())

        async def _seed_rows(s):
            s.add_all([
                Finding(id=fa, title="Alpha verified finding", severity="high", status="verified", engagement_id=aid),
                Finding(id=fb, title="Beta verified finding", severity="critical", status="verified", engagement_id=bid),
                Finding(id=fs, title="Standalone verified finding", severity="low", status="verified", engagement_id=None),
            ])
            s.add_all([
                LLMUsageEvent(profile_id="prof-m6-default", engagement_id=aid, input_tokens=100, output_tokens=20, cost_usd=0.05),
                LLMUsageEvent(profile_id="prof-m6-default", engagement_id=bid, input_tokens=500, output_tokens=90, cost_usd=0.25),
            ])
            s.add_all([
                TrafficInteraction(engagement_id=aid, method="GET", scheme="http", host="a.example.test", port=80, path="/a"),
                TrafficInteraction(engagement_id=bid, method="GET", scheme="http", host="b.example.test", port=80, path="/b"),
            ])
            from mendicant.db.models import AssetNode
            s.add_all([
                AssetNode(id=ax, node_type="domain", value="shared.example.test", company="Co", in_scope=True, metadata_json={}),
                AssetNode(id=ay, node_type="domain", value="unanchored.example.test", company="Co", in_scope=True, metadata_json={}),
            ])
            await s.flush()
            s.add_all([
                EngagementAsset(engagement_id=aid, asset_node_id=ax, source="manual", in_scope=True),
                EngagementAsset(engagement_id=bid, asset_node_id=ax, source="manual", in_scope=False),
            ])

        await run_write_tx(sf, _seed_rows)

        # Unfiltered compatibility vs task_id filtering on findings.
        all_f = (await client.get("/api/findings?limit=100")).json()["items"]
        assert {fa, fb, fs}.issubset({f["id"] for f in all_f})
        fa_only = (await client.get(f"/api/findings?task_id={aid}&limit=100")).json()["items"]
        assert [f["id"] for f in fa_only] == [fa]
        fs_only = (await client.get("/api/findings?task_id=standalone&limit=100")).json()["items"]
        assert fs in [f["id"] for f in fs_only] and fa not in [f["id"] for f in fs_only]

        # Traffic scoped by task_id including standalone unassigned.
        ta = (await client.get(f"/api/traffic?task_id={aid}&limit=100")).json()
        assert all(item.get("task_id") == aid for item in ta["items"]) and ta["total"] >= 1
        assert (await client.get(f"/api/traffic?task_id={bid}&limit=100")).json()["total"] >= 1

        # Chat sessions scoped and viewing creates none.
        sc_a = await client.post("/api/chat/sessions", json={"engagement_id": aid, "title": "A chat"}, headers=csrf_header(client))
        sc_b = await client.post("/api/chat/sessions", json={"engagement_id": bid, "title": "B chat"}, headers=csrf_header(client))
        sc_s = await client.post("/api/chat/sessions", json={"title": "Standalone chat"}, headers=csrf_header(client))
        assert sc_a.status_code == 200 and sc_b.status_code == 200 and sc_s.status_code == 200
        all_chats = (await client.get("/api/chat/sessions?limit=200&archived=false")).json()["items"]
        assert {sc_a.json()["id"], sc_b.json()["id"], sc_s.json()["id"]}.issubset({x["id"] for x in all_chats})
        list_before = (await client.get(f"/api/chat/sessions?engagement_id={aid}")).json()["total"]
        await client.get(f"/api/chat/sessions?engagement_id={aid}")
        assert (await client.get(f"/api/chat/sessions?engagement_id={aid}")).json()["total"] == list_before
        assert all(x["engagement_id"] == aid for x in (await client.get(f"/api/chat/sessions?engagement_id={aid}")).json()["items"])
        stand_sessions = (await client.get("/api/chat/sessions?engagement_id=standalone&limit=200")).json()["items"]
        assert sc_s.json()["id"] in [x["id"] for x in stand_sessions]
        assert sc_a.json()["id"] not in [x["id"] for x in stand_sessions]

        # Shared assets scoped via EngagementAsset without duplication.
        all_assets = (await client.get("/api/assets?limit=200")).json()["items"]
        total_before = (await client.get("/api/assets?limit=1")).json()["total"]
        a_assets = (await client.get(f"/api/assets?task_id={aid}&limit=100")).json()["items"]
        b_assets = (await client.get(f"/api/assets?task_id={bid}&limit=100")).json()["items"]
        st_assets = (await client.get("/api/assets?task_id=standalone&limit=100")).json()["items"]
        assert [x["id"] for x in a_assets] == [ax] and a_assets[0]["in_scope"] is True
        assert [x["id"] for x in b_assets] == [ax] and b_assets[0]["in_scope"] is False
        assert ax not in [x["id"] for x in st_assets] and ay in [x["id"] for x in st_assets]
        assert (await client.get("/api/assets?limit=1")).json()["total"] == total_before and len(all_assets) >= 2

        # Membership-only scope PATCH never alters other assessment or global flag, and never creates memberships.
        pr = await client.patch(f"/api/tasks/{aid}/assets/{ax}", json={"in_scope": False}, headers=csrf_header(client))
        assert pr.status_code == 200 and pr.json()["in_scope"] is False
        assert (await client.get(f"/api/assets?task_id={bid}&limit=100")).json()["items"][0]["in_scope"] is False
        assert (await client.get(f"/api/assets?task_id={aid}&limit=100")).json()["items"][0]["asset_global_in_scope"] is True
        miss = await client.patch(f"/api/tasks/{aid}/assets/{ay}", json={"in_scope": True}, headers=csrf_header(client))
        assert miss.status_code == 404
        assert ay in [x["id"] for x in (await client.get("/api/assets?task_id=standalone&limit=100")).json()["items"]]

        # Dashboard unfiltered keeps legacy keys and totals; scoped returns only selected assessment's data.
        dash_all = (await client.get("/api/dashboard/summary")).json()
        for k in ("active_tasks", "confirmed_findings", "asset_nodes", "tool_executions", "token_usage", "token_series", "top_findings", "recent_activity"):
            assert k in dash_all
        assert dash_all["scope"]["mode"] == "all"
        assert dash_all["active_assessment"] is None  # none currently running

        dash_a = (await client.get(f"/api/dashboard/summary?task_id={aid}")).json()
        assert dash_a["scope"]["mode"] == "assessment" and dash_a["scope"]["task_id"] == aid
        assert dash_a["confirmed_findings"]["total"] == 1 and dash_a["confirmed_findings"]["high"] == 1
        assert dash_a["confirmed_findings"]["critical"] == 0
        assert dash_a["asset_nodes"]["total"] == 1  # only anchored membership asset, not global asset count
        assert dash_a["token_usage"]["input_tokens"] == 100
        assert dash_a["token_usage"]["cost_usd"] == pytest.approx(0.05)
        assert dash_a["tool_executions"]["total"] == 0  # A/B tool executions none; B's none here
        assert dash_a["selected_assessment"]["id"] == aid
        assert dash_a["selected_assessment"]["concurrency"] == 6
        assert dash_a["selected_assessment"]["elapsed_s"] == 0.0

        dash_b = (await client.get(f"/api/dashboard/summary?task_id={bid}")).json()
        assert dash_b["token_usage"]["input_tokens"] == 500
        dash_s = (await client.get("/api/dashboard/summary?task_id=standalone")).json()
        assert dash_s["token_usage"]["input_tokens"] == 0 and dash_s["confirmed_findings"]["low"] == 1

        bad_dash = await client.get(f"/api/dashboard/summary?task_id=nonexistent-{uuid.uuid4().hex[:8]}")
        assert bad_dash.status_code == 404


@pytest.mark.asyncio
async def test_create_every_mode_is_save_only_and_workspace_reads_never_execute(tmp_path, monkeypatch):
    async with authed_asgi_context(tmp_path) as (app, client, url, _):
        mgr = app.state.task_manager
        calls: list[str] = []

        async def _forbidden_start(*args, **kwargs):
            calls.append("start")
            raise AssertionError("draft creation or workspace reads must not start execution")

        async def _forbidden_resume(*args, **kwargs):
            calls.append("resume")
            raise AssertionError("draft creation or workspace reads must not resume execution")

        async def _forbidden_sandbox(*args, **kwargs):
            calls.append("sandbox")
            raise AssertionError("draft creation or workspace reads must not provision a sandbox")

        async def _forbidden_model(*args, **kwargs):
            calls.append("model")
            raise AssertionError("save-only workflow must not invoke an execution model")

        class _ForbiddenEngine:
            def __init__(self, *args, **kwargs):
                calls.append("engine")
                raise AssertionError("draft workflow must not construct a TaskEngine")

        monkeypatch.setattr(mgr, "start_task", _forbidden_start)
        monkeypatch.setattr(mgr, "resume_task", _forbidden_resume)
        monkeypatch.setattr(mgr, "_sandbox_provision_or_fail", _forbidden_sandbox)
        async def _finite_sse(*args, **kwargs):
            yield b": save-only fixture heartbeat\n\n"

        monkeypatch.setattr(app.state.llm_pool, "complete", _forbidden_model, raising=False)
        monkeypatch.setattr("mendicant.engine.manager.TaskEngine", _ForbiddenEngine)
        monkeypatch.setattr("mendicant.api.routers.events.sse_event_stream", _finite_sse)

        created_ids: list[str] = []
        for mode in ("recon", "guided", "auto"):
            response = await client.post(
                "/api/tasks",
                json={
                    "name": f"Save only {mode}",
                    "objective": f"Verify save-only creation for {mode}",
                    "mode": mode,
                    "autonomy_acknowledged": mode == "auto",
                    "scope": {"allowed_networks": ["127.0.0.1/32"]},
                    "config": {"always_ask_categories": ["exploit"] if mode == "auto" else []},
                },
                headers={**csrf_header(client), "Idempotency-Key": f"save-only-{mode}"},
            )
            assert response.status_code == 200, response.text
            task = response.json()
            assert task["status"] == "draft"
            assert task["started_at"] is None
            created_ids.append(task["id"])

            for path in (
                f"/api/tasks/{task['id']}",
                f"/api/tasks/{task['id']}/overview",
                f"/api/tasks/{task['id']}/oversight",
            ):
                read = await client.get(path)
                assert read.status_code == 200, f"{path}: {read.text}"

            sse = await client.get(f"/api/events?engagement_id={task['id']}")
            assert sse.status_code == 200
            assert sse.headers["content-type"].startswith("text/event-stream")
            assert b"save-only fixture heartbeat" in sse.content

            changed = await client.patch(
                f"/api/tasks/{task['id']}",
                json={"mode": "guided" if mode != "guided" else "recon"},
                headers=csrf_header(client),
            )
            assert changed.status_code == 200, changed.text
            assert changed.json()["status"] == "draft"

            auto_patch = await client.patch(
                f"/api/tasks/{task['id']}",
                json={"mode": "auto", "autonomy_acknowledged": True},
                headers=csrf_header(client),
            )
            assert auto_patch.status_code == 200, auto_patch.text
            assert auto_patch.json()["status"] == "draft"
            assert auto_patch.json()["started_at"] is None

            replay = await client.post(
                "/api/tasks",
                json={"name": "Retry must not duplicate or start", "mode": mode, "autonomy_acknowledged": mode == "auto"},
                headers={**csrf_header(client), "Idempotency-Key": f"save-only-{mode}"},
            )
            assert replay.status_code == 200
            assert replay.json()["id"] == task["id"]
            assert replay.json()["status"] == "draft"

        assert calls == []

        async def _execution_counts(s):
            counts = {}
            for model in (Goal, Intent, WorkerRuntime, ToolExecution, LLMUsageEvent):
                counts[model.__name__] = int(
                    await s.scalar(select(func.count()).select_from(model)) or 0
                )
            return counts

        counts = await run_read_tx(app.state.session_factory, _execution_counts)
        assert counts == {
            "Goal": 0,
            "Intent": 0,
            "WorkerRuntime": 0,
            "ToolExecution": 0,
            "LLMUsageEvent": 0,
        }

        for task_id in created_ids:
            current = (await client.get(f"/api/tasks/{task_id}")).json()
            assert current["status"] == "draft" and current["started_at"] is None
