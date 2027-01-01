"""Tests for lead wave-2 shared modules (scope_ops, graph_tools, policy_center)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import func, select, update

from mendicant.agents.evidence import verify_finding
from mendicant.agents.scope import EngagementScope
from mendicant.api.errors import APIError
from mendicant.db.models import (
    ActivityEvent,
    Engagement,
    EngagementAsset,
    FactAsset,
    Finding,
    Intent,
    ToolApproval,
    WorkerStep,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.graph_tools import execute_graph_tool
from mendicant.engine.policy_center import PolicyCenter
from mendicant.engine.scope_ops import apply_task_scope_change
from mendicant.evidence.artifacts import read_artifact_bytes, save_artifact
from mendicant.tools.approvals import get_approval_service
from tests.m1_auth_helpers import fresh_migrated_db


async def _make_task(sf, *, scope=None, rev: int = 1) -> Engagement:
    async def _tx(s):
        e = Engagement(
            name="Shared module task",
            objective="test",
            status="running",
            mode="auto",
            scope_json=(scope or EngagementScope(allowed_networks=["127.0.0.1/32"])).to_dict(),
            policy_revision=rev,
            state_version=3,
            concurrency=2,
        )
        s.add(e)
        await s.flush()
        return e

    return await run_write_tx(sf, _tx)


@pytest.mark.asyncio
async def test_apply_task_scope_change_bumps_revision_and_invalidates_approvals(tmp_path: Path) -> None:
    from mendicant.db.base import make_engine as me, session_factory as msf

    url = await fresh_migrated_db(tmp_path, "scope.db")
    engine = me(url)
    sf = msf(engine)
    try:
        task = await _make_task(sf)
        svc = get_approval_service(sf)
        ap = await svc.request_approval(
            engagement_id=task.id,
            intent_id=None,
            tool_name="nmap",
            args={"target": "127.0.0.1"},
            policy_revision=1,
        )
        pc = PolicyCenter(EngagementScope(allowed_networks=["127.0.0.1/32"]), revision=1)

        res = await apply_task_scope_change(
            sf,
            task.id,
            {"allowed_networks": ["10.20.0.0/16"]},
            policy_center=pc,
        )
        assert res == {"applied": True, "policy_revision": 2, "invalidated_approvals": 1, "state_version": 4}
        assert pc.revision == 2 and pc.scope.allows("10.20.0.5") and not pc.scope.allows("127.0.0.1")

        async def _q(s):
            row = await s.get(ToolApproval, ap.id)
            return row.status

        assert await run_read_tx(sf, _q) == "rejected"

        # Stale expected_state_version -> 409 conflict with current version payload, no scope change.
        with pytest.raises(APIError) as ei:
            await apply_task_scope_change(
                sf, task.id, {"allowed_networks": ["192.168.1.0/24"]}, expected_state_version=99
            )
        assert ei.value.status_code == 409 and ei.value.details["current_state_version"] == 4

        # Inverted window rejected with 400.
        with pytest.raises(APIError) as ew:
            apply_scope_check_only = apply_task_scope_change(
                sf,
                task.id,
                {
                    "allowed_networks": ["192.168.1.0/24"],
                    "starts_at": "2027-01-02T00:00:00+00:00",
                    "ends_at": "2027-01-01T00:00:00+00:00",
                },
            )
            await apply_scope_check_only
        assert ew.value.status_code == 400
        _ = update
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_graph_tools_build_anchor_evidence_chain_verifiable(tmp_path: Path) -> None:
    from mendicant.db.base import make_engine, session_factory as msf

    url = await fresh_migrated_db(tmp_path, "graph.db")
    engine = make_engine(url)
    sf = msf(engine)
    changes = []
    try:
        task = await _make_task(sf)
        scope = EngagementScope(allowed_networks=["127.0.0.1/32"])
        pc = PolicyCenter(scope)

        async def _tx_intent(s):
            it = Intent(engagement_id=task.id, instruction="probe", status="running", priority=5, attempts=1)
            s.add(it)
            await s.flush()
            return it

        intent = await run_write_tx(sf, _tx_intent)
        state: dict = {"asset_ids": []}

        r1 = await execute_graph_tool(
            "upsert_asset",
            {"type": "url", "value": "http://127.0.0.1:8080/"},
            session_factory=sf,
            engagement_id=task.id,
            intent_id=intent.id,
            worker_id="w1",
            scope=scope,
            context_state=state,
            on_domain_change=lambda: changes.append("domain"),
        )
        assert not r1.is_error and state["asset_ids"]

        r2 = await execute_graph_tool(
            "record_fact",
            {"statement": "Root endpoint returned HTTP 200", "summary": "HTTP 200"},
            session_factory=sf,
            engagement_id=task.id,
            intent_id=intent.id,
            worker_id="w1",
            scope=scope,
            context_state=state,
            on_domain_change=lambda: changes.append("domain"),
        )
        assert not r2.is_error
        assert len(changes) == 2  # post-commit callbacks fired once per graph write

        async def _check_fact_anchors(s):
            fa_count = int((await s.execute(select(func.count()).select_from(FactAsset))).scalar_one())
            ev_count = int(
                (
                    await s.execute(
                        select(func.count())
                        .select_from(ActivityEvent)
                        .where(ActivityEvent.kind == "fact.recorded")
                    )
                ).scalar_one()
            )
            return fa_count, ev_count

        fa_count, fact_events = await run_read_tx(sf, _check_fact_anchors)
        assert fa_count == 1 and fact_events == 1  # fact_assets anchored and fact.recorded emitted once

        # Create a real tool artifact and tool_result step row for this intent (as ToolGate does).
        async def _art_and_step(s):
            art = await save_artifact(
                s, b'{"item": 2, "proof": "POC_BYTES"}', engagement_id=task.id, kind="tool_output"
            )

            step = WorkerStep(
                engagement_id=task.id,
                intent_id=intent.id,
                step_index=10,
                kind="tool_result",
                tool_name="http_request",
                summary="HTTP 200",
                artifact_id=art.id,
                worker_id="w1",
                metadata_json={},
            )
            s.add(step)
            await s.flush()
            return art.id, art.sha256

        aid, sha = await run_write_tx(sf, _art_and_step)

        rf = await execute_graph_tool(
            "propose_finding",
            {
                "title": "IDOR exposes item 2",
                "severity": "high",
                "description": "Unauthenticated access returns item 2",
                "vuln_type": "IDOR",
            },
            session_factory=sf,
            engagement_id=task.id,
            intent_id=intent.id,
            worker_id="w1",
            scope=scope,
            context_state=state,
        )
        assert not rf.is_error, rf.content
        import json

        payload = json.loads(rf.content)
        assert payload["status"] == "candidate"
        assert payload["asset_ids"] == state["asset_ids"]
        assert len(payload["evidence_ids"]) == 1

        # Real verify_finding must pass on the generated Evidence provenance.
        async def _verify(s):
            rec = await verify_finding(
                s,
                finding_id=payload["finding_id"],
                reviewer="admin",
                method="human",
                evidence_ids=payload["evidence_ids"],
            )
            f = await s.get(Finding, payload["finding_id"])
            return rec.id, f.status

        rec_id, fstatus = await run_write_tx(sf, _verify)
        assert rec_id and fstatus == "verified"
        _ = (aid, sha, WorkerStep, read_artifact_bytes)

        # Cross-task trace read is refused cleanly.
        async def _other_task(s):
            e2 = Engagement(name="Other", status="draft", mode="guided")
            s.add(e2)
            await s.flush()
            i2 = Intent(engagement_id=e2.id, instruction="other secret trace", status="queued", priority=1)
            s.add(i2)
            await s.flush()
            return e2.id, i2.id

        other_eid, other_iid = await run_write_tx(sf, _other_task)
        trace_res = await execute_graph_tool(
            "get_worker_trace",
            {"intent_id": other_iid},
            session_factory=sf,
            engagement_id=task.id,
            intent_id=intent.id,
            scope=scope,
        )
        assert trace_res.is_error and "other secret trace" not in trace_res.content

        ctx = pc.context_for(task.id, intent.id)
        pc.set_emergency_stop("test")
        assert pc.emergency_stop and ctx.emergency_stop is False  # pre-built context snapshot vs new context
        ctx2 = pc.context_for(task.id, intent.id)
        assert ctx2.emergency_stop is True
        _ = pc, Engagement, EngagementAsset
    finally:
        await engine.dispose()
