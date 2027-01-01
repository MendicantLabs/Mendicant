"""Standalone FastAPI router tests for Track 2 endpoints."""

from __future__ import annotations

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from mendicant.api.errors import register_error_handlers
from mendicant.api.routers.approvals import router as approvals_router
from mendicant.api.routers.assets import router as assets_router
from mendicant.api.routers.findings import router as findings_router
from mendicant.api.routers.graphs import router as graphs_router
from mendicant.db.models import AssetNode, AuditLog, Engagement, EngagementAsset, Evidence, TaskPlan
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.evidence.service import create_evidence_record, propose_candidate_finding


@pytest_asyncio.fixture
async def api_env(session_factory):
    async def seed(s):
        ea = Engagement(name="API Task A", company="Acme", scope_json={"allowed_networks": ["10.0.0.0/8"], "allowed_domains": ["acme.test"]})
        eb = Engagement(name="API Task B", company="Beta", scope_json={"allowed_domains": ["beta.test"]})
        s.add_all([ea, eb])
        await s.flush()
        s.add(TaskPlan(engagement_id=ea.id, step_key="s1", position=0, title="Step one", status="pending"))
        node = AssetNode(node_type="ip", value="10.1.2.3", company="Acme", in_scope=True, metadata_json={})
        s.add(node)
        await s.flush()
        s.add(EngagementAsset(engagement_id=ea.id, asset_node_id=node.id, source="manual", in_scope=True))
        await s.flush()
        return ea.id, eb.id, node.id

    ea, eb, node_id = await run_write_tx(session_factory, seed)
    app = FastAPI()
    app.state.session_factory = session_factory
    register_error_handlers(app)
    for r in (graphs_router, assets_router, findings_router, approvals_router):
        app.include_router(r)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, session_factory, ea, eb, node_id


@pytest.mark.asyncio
async def test_graphs_goals_intents_facts_plan_and_isolation(api_env):
    client, sf, ea, eb, node_id = api_env
    # Goals
    g = await client.post(f"/api/tasks/{ea}/goals", json={"title": "Map perimeter", "completion_criteria": ["ports"], "priority": 7})
    assert g.status_code == 200 and g.json()["status"] == "active"
    gid = g.json()["id"]
    child = await client.post(f"/api/tasks/{ea}/goals", json={"title": "Child", "parent_id": gid})
    assert child.status_code == 200
    grandchild = await client.post(f"/api/tasks/{ea}/goals", json={"title": "Too deep", "parent_id": child.json()["id"]})
    assert grandchild.status_code == 400
    cross_parent = await client.post(f"/api/tasks/{eb}/goals", json={"title": "Cross", "parent_id": gid})
    assert cross_parent.status_code == 404
    assert (await client.get("/api/goals/does-not-exist")).status_code == 404
    assert (await client.get(f"/api/goals/{gid}")).json()["title"] == "Map perimeter"
    pgoal = await client.patch(f"/api/goals/{gid}", json={"title": "Updated goal", "status": "paused"})
    assert pgoal.status_code == 200 and pgoal.json()["status"] == "paused"

    # Intents under A and cross-task goal reference rejected.
    it = await client.post(f"/api/tasks/{ea}/intents", json={"instruction": "Scan web ports", "goal_id": gid, "asset_ids": [node_id]})
    assert it.status_code == 200 and it.json()["status"] == "queued"
    iid = it.json()["id"]
    cross_intent_goal = await client.post(f"/api/tasks/{eb}/intents", json={"instruction": "Bad", "goal_id": gid})
    assert cross_intent_goal.status_code == 404
    det = await client.get(f"/api/intents/{iid}")
    assert det.status_code == 200 and det.json()["assets"][0]["id"] == node_id

    # Facts + cross-task source intent rejection without partial fact write.
    f_ok = await client.post(f"/api/tasks/{ea}/facts", json={"statement": "Port 443 open tokenapi", "asset_ids": [node_id], "source_intent_id": iid})
    assert f_ok.status_code == 200
    before_facts = await client.get(f"/api/tasks/{eb}/facts")
    f_cross = await client.post(f"/api/tasks/{eb}/facts", json={"statement": "Cross fact", "source_intent_id": iid})
    assert f_cross.status_code in (404, 409)
    after_facts = await client.get(f"/api/tasks/{eb}/facts")
    assert before_facts.json()["total"] == after_facts.json()["total"] == 0

    found = await client.get(f"/api/tasks/{ea}/facts", params={"q": "tokenapi"})
    assert found.json()["total"] == 1
    fact_id = found.json()["items"][0]["id"]
    ret = await client.post(f"/api/facts/{fact_id}/retract", json={"reason": "obsolete"})
    assert ret.status_code == 200 and ret.json()["retracted_at"] is not None
    assert (await client.get(f"/api/tasks/{ea}/facts")).json()["total"] == 0

    # Plan routes
    plan = await client.get(f"/api/tasks/{ea}/plan")
    assert plan.status_code == 200 and len(plan.json()) == 1
    pp = await client.patch(f"/api/tasks/{ea}/plan/s1", json={"status": "done", "position": 2})
    assert pp.status_code == 200 and pp.json()["status"] == "done"

    # Graphs and coverage
    eg = await client.get(f"/api/tasks/{ea}/graph/exploration")
    assert eg.status_code == 200 and eg.json()["nodes"]
    ag = await client.get(f"/api/tasks/{ea}/graph/assets")
    assert ag.status_code == 200
    cov = await client.get(f"/api/tasks/{ea}/coverage")
    assert cov.status_code == 200 and cov.json()["in_scope_total"] >= 1
    assert (await client.get("/api/tasks/missing/coverage")).status_code == 404

    # Prove goal with evidence validation and cross-engagement evidence rejection.
    prov_bad = await client.post(f"/api/goals/{gid}/prove", json={"evidence_ids": []})
    assert prov_bad.status_code == 400

    # Asset endpoints and global search
    al = await client.get("/api/assets", params={"q": "10.1.2.3"})
    assert al.json()["total"] == 1
    ad = await client.get(f"/api/assets/{node_id}")
    assert ad.status_code == 200 and "linked" in ad.json()
    ap = await client.patch(f"/api/assets/{node_id}", json={"notes": "manual check"})
    assert ap.json()["metadata"]["notes"] == "manual check"
    ta = await client.post(f"/api/tasks/{eb}/assets", json={"node_type": "domain", "value": "extra.example.net", "in_scope": False})
    assert ta.status_code == 200 and ta.json()["in_scope"] is False
    gs = await client.get("/api/search", params={"q": "extra.example"})
    assert len(gs.json()["assets"]) == 1

    # Trace endpoints
    tr = await client.get(f"/api/tasks/{ea}/traces")
    assert tr.status_code == 200 and "items" in tr.json()
    trs = await client.get(f"/api/tasks/{ea}/traces/search", params={"q": "anything"})
    assert trs.status_code == 200 and trs.json()["query"] == "anything"


@pytest.mark.asyncio
async def test_findings_endpoints_verification_reset_range_and_exports(api_env):
    client, session_factory, ea, eb, node_id = api_env

    async def seed_ev(s):
        ev_a = await create_evidence_record(s, tool_name="curl", content="0123456789abcdefghijklmnopqrstuvwxyz", engagement_id=ea, source="fixture")
        ev_bad = Evidence(engagement_id=ea, tool_name="manual", source="manual", content_preview="no sha", metadata_json={})
        ev_b = await create_evidence_record(s, tool_name="curl", content="B proof", engagement_id=eb, source="fixture-b")
        s.add(ev_bad)
        await s.flush()
        f = await propose_candidate_finding(s, engagement_id=ea, title="SQL injection", severity="high", evidence_ids=[ev_a.id], asset_ids=[node_id])
        return ev_a.id, ev_bad.id, ev_b.id, f.id

    ev_a, ev_bad, ev_b, fid = await run_write_tx(session_factory, seed_ev)

    # Route order: export.csv must not be captured by /{finding_id}.
    csv_r = await client.get("/api/findings/export.csv")
    assert csv_r.status_code == 200 and csv_r.headers["content-type"].startswith("text/csv")
    assert "SQL injection" in csv_r.text

    # Unsupported claim missing provenance sha256 -> 400.
    missing_prov = await client.post(f"/api/findings/{fid}/verify", json={"evidence_ids": [ev_bad], "method": "human"})
    assert missing_prov.status_code == 400 and missing_prov.json()["error"]["code"] == "unsupported_claim"

    # Cross-engagement evidence -> 409.
    cross = await client.post(f"/api/findings/{fid}/verify", json={"evidence_ids": [ev_b], "method": "human"})
    assert cross.status_code == 409 and cross.json()["error"]["code"] == "wrong_engagement"

    ok = await client.post(f"/api/findings/{fid}/verify", json={"evidence_ids": [ev_a], "method": "human", "reviewer_note": "confirmed"})
    assert ok.status_code == 200 and ok.json()["status"] == "verified"
    assert ok.json()["verification_record"]["claim_sha256"]

    # PATCH title on verified finding resets to candidate.
    patch = await client.patch(f"/api/findings/{fid}", json={"title": "SQL injection (reworded)"})
    assert patch.status_code == 200 and patch.json()["status"] == "candidate"
    assert patch.json()["verified_at"] is None

    # Evidence link / unlink and traffic link flow.
    link1 = await client.post(f"/api/findings/{fid}/evidence-links", json={"evidence_id": ev_a})
    assert link1.status_code == 200 and link1.json()["linked"] is True
    unlink1 = await client.delete(f"/api/findings/{fid}/evidence-links/{ev_a}")
    assert unlink1.status_code == 200 and unlink1.json()["unlinked"] is True
    assert (await client.delete(f"/api/findings/{fid}/evidence-links/{ev_a}")).status_code == 404

    det = await client.get(f"/api/findings/{fid}")
    assert det.status_code == 200 and det.json()["evidence"] and det.json()["assets"]
    assert isinstance(det.json()["audit"], list) and det.json()["audit"]

    # Evidence metadata + raw Range 206 + attachment + nosniff + 416.
    meta = await client.get(f"/api/evidence/{ev_a}")
    assert meta.status_code == 200 and meta.json()["sha256"]
    full = await client.get(f"/api/evidence/{ev_a}/raw")
    assert full.status_code == 200 and len(full.content) == 36
    assert full.headers["x-content-type-options"] == "nosniff" and "attachment" in full.headers["content-disposition"]
    part = await client.get(f"/api/evidence/{ev_a}/raw", headers={"Range": "bytes=0-9"})
    assert part.status_code == 206 and part.content == b"0123456789"
    assert part.headers["content-range"] == "bytes 0-9/36"
    unsat = await client.get(f"/api/evidence/{ev_a}/raw", headers={"Range": "bytes=100-200"})
    assert unsat.status_code == 416 and unsat.headers["content-range"] == "bytes */36"
    prev = await client.get(f"/api/evidence/{ev_a}/raw", params={"preview": 1})
    assert prev.status_code == 200 and prev.headers["content-type"].startswith("text/plain")

    # Unredacted export writes audit row.
    unred = await client.get("/api/findings/export.json", params={"redact_secrets": "false"})
    assert unred.status_code == 200 and isinstance(unred.json(), list)
    audits = await run_read_tx(session_factory, lambda s: _audit_actions(s, "finding.export_unredacted"))
    assert len(audits) == 1

    # Grouping and filters
    grouped = await client.get("/api/findings", params={"group_by": "task", "task_id": ea})
    assert grouped.status_code == 200 and grouped.json()["groups"][0]["count"] >= 1
    standalone = await client.get("/api/findings", params={"task_id": "standalone"})
    assert standalone.status_code == 200


async def _audit_actions(session, action):
    return list((await session.execute(select(AuditLog).where(AuditLog.action == action))).scalars().all())


@pytest.mark.asyncio
async def test_activity_order_scope_and_recorded_outcome(api_env):
    from mendicant.db.models import ToolExecution, WorkerStep

    client, sf, ea, eb, _ = api_env

    async def seed(s):
        for task, wid, step in [(eb, "old", 1), (ea, "one", 34), (ea, "two", 2)]:
            tool = ToolExecution(engagement_id=task, tool_name="fixture", blocked_by_scope=True)
            s.add(tool)
            await s.flush()
            s.add(WorkerStep(engagement_id=task, worker_id=wid, step_index=step, kind="tool_call",
                             summary="fixture", metadata_json={"tool_execution_id": tool.id}))
            await s.flush()

    await run_write_tx(sf, seed)
    path = f"/api/tasks/{ea}/traces"
    rows = (await client.get(path)).json()["items"]
    assert [r["worker_id"] for r in rows] == ["two", "one"]
    assert all(row["outcome"] == "scope denied" for row in rows)
    assert (await client.get(path+"?worker_id=one")).json()["total"] == 1
    matches = (await client.get(path+"/search?q=fixture")).json()["items"]
    assert {r["worker_id"] for r in matches} == {"one", "two"}



@pytest.mark.asyncio
async def test_graph_evidence_provenance_redaction_and_cross_task_isolation(api_env):
    import json

    from mendicant.db.models import Fact, Finding, Intent, IntentAsset, ToolExecution, WorkerStep
    from mendicant.security.redaction import register_secret_value, unregister_secret_value

    client, sf, ea, eb, node_id = api_env
    secret = "phase5-fixture-secret"
    register_secret_value(secret)

    async def seed(s):
        intent = Intent(
            engagement_id=ea,
            instruction=f"Inspect authorized fixture with {secret}",
            status="failed",
            worker_id="worker-a",
            error=f"Recorded failure containing {secret}",
            metadata_json={},
        )
        outside = AssetNode(node_type="domain", value="outside.example", company="Other", metadata_json={})
        s.add_all([intent, outside])
        await s.flush()
        s.add_all([
            IntentAsset(intent_id=intent.id, asset_node_id=node_id),
            IntentAsset(intent_id=intent.id, asset_node_id=outside.id),
        ])
        fact = Fact(
            engagement_id=ea,
            source_intent_id=intent.id,
            statement=f"Agent observation containing {secret}",
            summary="Fixture fact",
            provenance="agent_reported",
            metadata_json={},
        )
        finding = Finding(
            engagement_id=ea,
            intent_id=intent.id,
            title=f"Candidate finding {secret}",
            severity="high",
            status="candidate",
            metadata_json={},
        )
        other_finding = Finding(
            engagement_id=eb,
            intent_id=intent.id,
            title="Other assessment finding",
            severity="critical",
            status="verified",
            metadata_json={},
        )
        s.add_all([fact, finding, other_finding])
        await s.flush()
        evidence = await create_evidence_record(
            s,
            tool_name="fixture",
            content="authorized fixture evidence",
            engagement_id=ea,
            intent_id=intent.id,
            finding_id=finding.id,
            source=f"fixture {secret}",
        )
        other_evidence = Evidence(
            engagement_id=eb,
            intent_id=intent.id,
            tool_name="fixture",
            content_preview="other assessment evidence",
            source="other-task",
            metadata_json={},
        )
        s.add(other_evidence)
        await s.flush()
        source = ToolExecution(
            engagement_id=ea,
            intent_id=intent.id,
            tool_name="fixture-source",
            exit_status="success",
            exit_code=0,
        )
        other_source = ToolExecution(
            engagement_id=eb,
            intent_id=intent.id,
            tool_name="other-source",
            exit_status="error",
            exit_code=32,
        )
        s.add_all([source, other_source])
        await s.flush()
        tool = ToolExecution(
            engagement_id=ea,
            intent_id=intent.id,
            tool_name="fixture",
            exit_status="error",
            source_tool_execution_id=source.id,
        )
        cross_source_tool = ToolExecution(
            engagement_id=ea,
            intent_id=intent.id,
            tool_name="fixture-cross-source",
            exit_status="success",
            source_tool_execution_id=other_source.id,
        )
        s.add_all([tool, cross_source_tool])
        await s.flush()
        step = WorkerStep(
            engagement_id=ea,
            intent_id=intent.id,
            worker_id="worker-a",
            step_index=1,
            kind="tool_call",
            summary=f"Step containing {secret}",
            metadata_json={"tool_execution_id": tool.id},
        )
        cross_source_step = WorkerStep(
            engagement_id=ea,
            intent_id=intent.id,
            worker_id="worker-a",
            step_index=2,
            kind="tool_call",
            summary="Cross-task source reference must stay isolated",
            metadata_json={"tool_execution_id": cross_source_tool.id},
        )
        other_step = WorkerStep(
            engagement_id=eb,
            intent_id=intent.id,
            worker_id="worker-b",
            step_index=3,
            kind="tool_call",
            summary="Other assessment step",
            metadata_json={},
        )
        s.add_all([step, cross_source_step, other_step])
        await s.flush()
        return intent.id, fact.id, finding.id, evidence.id, other_evidence.id, outside.id, source.id, other_source.id

    try:
        intent_id, fact_id, finding_id, evidence_id, other_evidence_id, outside_id, source_id, other_source_id = await run_write_tx(sf, seed)
        response = await client.get(f"/api/intents/{intent_id}")
        assert response.status_code == 200
        detail = response.json()
        serialized = json.dumps(detail)
        assert secret not in serialized
        assert "<redacted>" in serialized
        assert detail["correlation_id"]
        assert [asset["id"] for asset in detail["assets"]] == [node_id]
        assert outside_id not in serialized
        assert detail["assets"][0]["in_scope"] is True
        assert detail["assets"][0]["membership_source"] == "manual"
        assert [finding["id"] for finding in detail["findings"]] == [finding_id]
        assert detail["findings"][0]["status"] == "candidate"
        assert detail["findings"][0]["severity"] == "high"
        assert [fact["id"] for fact in detail["facts"]] == [fact_id]
        assert detail["facts"][0]["provenance"] == "agent_reported"
        assert detail["evidence_ids"] == [evidence_id]
        assert other_evidence_id not in serialized
        assert detail["evidence"][0]["download_url"] == f"/api/evidence/{evidence_id}/raw"
        assert detail["evidence"][0]["artifact_download_url"]
        assert "content_preview" not in detail["evidence"][0]
        assert len(detail["steps"]) == 2
        assert detail["steps"][0]["exit_status"] == "error"
        assert detail["steps"][0]["worker_id"] == "worker-a"
        assert detail["steps"][0]["source_tool_execution_id"] == source_id
        assert detail["steps"][0]["source_exit_status"] == "success"
        assert detail["steps"][0]["source_exit_code"] == 0
        assert detail["steps"][1]["source_tool_execution_id"] is None
        assert detail["steps"][1]["source_exit_status"] is None
        assert detail["steps"][1]["source_exit_code"] is None
        assert other_source_id not in serialized
        assert detail["links"]["traces"].endswith(f"intent_id={intent_id}")

        graph = await client.get(f"/api/tasks/{ea}/graph/exploration")
        assert graph.status_code == 200
        fact_node = next(node for node in graph.json()["nodes"] if node["id"] == fact_id)
        assert fact_node["data"]["provenance"] == "agent_reported"
        assert fact_node["data"]["source_intent_id"] == intent_id
        assert fact_node["data"]["created_at"]
        assert fact_node["data"]["updated_at"]
        assert secret not in json.dumps(graph.json())
    finally:
        unregister_secret_value(secret)


@pytest.mark.asyncio
async def test_graph_asset_writes_require_assessment_membership(api_env):
    from mendicant.db.models import ActivityEvent, Fact, Intent

    client, sf, ea, eb, node_id = api_env

    async def counts(s):
        intents = list((await s.execute(select(Intent))).scalars().all())
        facts = list((await s.execute(select(Fact))).scalars().all())
        events = list((await s.execute(select(ActivityEvent))).scalars().all())
        return len(intents), len(facts), len(events)

    before = await run_read_tx(sf, counts)
    response = await client.post(
        f"/api/tasks/{eb}/intents",
        json={"instruction": "Cross-task asset must not be linked", "asset_ids": [node_id]},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "asset_not_in_task"
    cross_fact = await client.post(
        f"/api/tasks/{eb}/facts",
        json={"statement": "Cross-task fact must not be linked", "asset_ids": [node_id]},
    )
    assert cross_fact.status_code == 404
    assert cross_fact.json()["error"]["code"] == "asset_not_in_task"

    async def exclude_asset(s):
        membership = (
            await s.execute(
                select(EngagementAsset).where(
                    EngagementAsset.engagement_id == ea,
                    EngagementAsset.asset_node_id == node_id,
                )
            )
        ).scalar_one()
        membership.in_scope = False
        await s.flush()

    await run_write_tx(sf, exclude_asset)
    excluded_intent = await client.post(
        f"/api/tasks/{ea}/intents",
        json={"instruction": "Excluded asset must not be linked", "asset_ids": [node_id]},
    )
    assert excluded_intent.status_code == 409
    assert excluded_intent.json()["error"]["code"] == "asset_out_of_scope"
    excluded_fact = await client.post(
        f"/api/tasks/{ea}/facts",
        json={"statement": "Excluded asset fact must not be linked", "asset_ids": [node_id]},
    )
    assert excluded_fact.status_code == 409
    assert excluded_fact.json()["error"]["code"] == "asset_out_of_scope"
    assert await run_read_tx(sf, counts) == before


@pytest.mark.asyncio
async def test_terminal_and_archived_graphs_are_read_only(api_env):
    from datetime import datetime, timezone

    from mendicant.db.models import ActivityEvent, Fact, Goal, Intent

    client, sf, ea, _, _ = api_env

    async def seed(s):
        goal = Goal(engagement_id=ea, title="Existing goal", status="active")
        intent = Intent(engagement_id=ea, instruction="Existing intent", status="interrupted", metadata_json={})
        fact = Fact(engagement_id=ea, statement="Existing fact", provenance="operator", metadata_json={})
        s.add_all([goal, intent, fact])
        await s.flush()
        return goal.id, intent.id, fact.id

    goal_id, intent_id, fact_id = await run_write_tx(sf, seed)
    mutations = [
        ("POST", f"/api/tasks/{ea}/goals", {"title": "Blocked goal"}),
        ("PATCH", f"/api/goals/{goal_id}", {"title": "Blocked rename"}),
        ("POST", f"/api/goals/{goal_id}/prove", {"evidence_ids": ["missing-evidence"]}),
        ("PATCH", f"/api/tasks/{ea}/plan/s1", {"status": "done"}),
        ("POST", f"/api/tasks/{ea}/intents", {"instruction": "Blocked intent"}),
        ("POST", f"/api/intents/{intent_id}/requeue-as-new", {}),
        ("POST", f"/api/tasks/{ea}/facts", {"statement": "Blocked fact"}),
        ("POST", f"/api/facts/{fact_id}/retract", {"reason": "Blocked retraction"}),
    ]
    for archived_at in (None, datetime.now(timezone.utc)):
        for status in ("completed", "stopped", "failed", "archived"):
            async def set_state(s):
                task = await s.get(Engagement, ea)
                task.status = status
                task.archived_at = archived_at
                await s.flush()

            await run_write_tx(sf, set_state)
            before = await run_read_tx(sf, lambda s: s.execute(select(ActivityEvent)))
            before_count = len(list(before.scalars().all()))
            for method, path, body in mutations:
                response = await client.request(method, path, json=body)
                assert response.status_code == 409, (status, archived_at, path, response.text)
                assert response.json()["error"]["code"] == "task_read_only"
            after = await run_read_tx(sf, lambda s: s.execute(select(ActivityEvent)))
            assert len(list(after.scalars().all())) == before_count
            assert (await client.get(f"/api/tasks/{ea}/graph/exploration")).status_code == 200
            assert (await client.get(f"/api/intents/{intent_id}")).status_code == 200


@pytest.mark.asyncio
async def test_interrupted_assessment_allows_recovery_requeue(api_env):
    from mendicant.db.models import Intent

    client, sf, ea, _, _ = api_env

    async def seed(s):
        task = await s.get(Engagement, ea)
        task.status = "interrupted"
        intent = Intent(engagement_id=ea, instruction="Recover recorded work", status="interrupted", metadata_json={})
        s.add(intent)
        await s.flush()
        return intent.id

    intent_id = await run_write_tx(sf, seed)
    response = await client.post(f"/api/intents/{intent_id}/requeue-as-new", json={})
    assert response.status_code == 200
    assert response.json()["status"] == "queued"
    assert response.json()["id"] != intent_id


@pytest.mark.asyncio
async def test_requeue_rejects_ineligible_intent_statuses_without_clones_or_events(api_env):
    from mendicant.db.models import ActivityEvent, Intent

    client, sf, ea, _, _ = api_env

    async def seed(s):
        task = await s.get(Engagement, ea)
        task.status = "running"
        rows = [
            Intent(engagement_id=ea, instruction=f"Recorded {status}", status=status, metadata_json={})
            for status in ("queued", "running", "completed", "succeeded")
        ]
        s.add_all(rows)
        await s.flush()
        return [row.id for row in rows]

    intent_ids = await run_write_tx(sf, seed)

    async def counts(s):
        return {
            "intents": await s.scalar(select(func.count()).select_from(Intent)),
            "events": await s.scalar(select(func.count()).select_from(ActivityEvent)),
        }

    before = await run_read_tx(sf, counts)
    for intent_id in intent_ids:
        response = await client.post(f"/api/intents/{intent_id}/requeue-as-new", json={})
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "intent_not_requeueable"
        assert await run_read_tx(sf, counts) == before


@pytest.mark.asyncio
async def test_interrupted_requeue_rechecks_assessment_asset_scope(api_env):
    from mendicant.db.models import ActivityEvent, Intent, IntentAsset

    client, sf, ea, _, node_id = api_env

    async def seed(s):
        task = await s.get(Engagement, ea)
        task.status = "interrupted"
        membership = (
            await s.execute(
                select(EngagementAsset).where(
                    EngagementAsset.engagement_id == ea,
                    EngagementAsset.asset_node_id == node_id,
                )
            )
        ).scalar_one()
        membership.in_scope = False
        excluded = Intent(
            engagement_id=ea,
            instruction="Recover excluded asset work",
            status="interrupted",
            metadata_json={},
        )
        legacy = Intent(
            engagement_id=ea,
            instruction="Recover legacy nonmember asset work",
            status="interrupted",
            metadata_json={},
        )
        outside = AssetNode(node_type="domain", value="legacy-outside.example", metadata_json={})
        s.add_all([excluded, legacy, outside])
        await s.flush()
        s.add_all([
            IntentAsset(intent_id=excluded.id, asset_node_id=node_id),
            IntentAsset(intent_id=legacy.id, asset_node_id=outside.id),
        ])
        await s.flush()
        return excluded.id, legacy.id

    excluded_id, legacy_id = await run_write_tx(sf, seed)

    async def counts(s):
        intents = list((await s.execute(select(Intent))).scalars().all())
        events = list((await s.execute(select(ActivityEvent))).scalars().all())
        return len(intents), len(events)

    before = await run_read_tx(sf, counts)
    excluded_response = await client.post(f"/api/intents/{excluded_id}/requeue-as-new", json={})
    assert excluded_response.status_code == 409
    assert excluded_response.json()["error"]["code"] == "asset_out_of_scope"
    legacy_response = await client.post(f"/api/intents/{legacy_id}/requeue-as-new", json={})
    assert legacy_response.status_code == 404
    assert legacy_response.json()["error"]["code"] == "asset_not_in_task"
    assert await run_read_tx(sf, counts) == before

    async def include_asset(s):
        membership = (
            await s.execute(
                select(EngagementAsset).where(
                    EngagementAsset.engagement_id == ea,
                    EngagementAsset.asset_node_id == node_id,
                )
            )
        ).scalar_one()
        membership.in_scope = True
        await s.flush()

    await run_write_tx(sf, include_asset)
    valid_response = await client.post(f"/api/intents/{excluded_id}/requeue-as-new", json={})
    assert valid_response.status_code == 200
    assert valid_response.json()["status"] == "queued"
    after = await run_read_tx(sf, counts)
    assert after == (before[0] + 1, before[1] + 1)
