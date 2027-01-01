"""Approval CAS, edited arg binding, trust persistence, TTL, and waiter tests."""

from __future__ import annotations

import asyncio
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from mendicant.agents.hitl import ToolRejected
from mendicant.agents.policy import StaleApproval, canonical_digest
from mendicant.api.errors import register_error_handlers
from mendicant.api.routers.approvals import router as approvals_router
from mendicant.db.models import Engagement, ToolApproval, TrustedRule
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.tools.approvals import (
    AlreadyDecidedError,
    ApprovalService,
    get_approval_service,
)


@pytest_asyncio.fixture
async def eng_id(session_factory):
    async def _tx(s):
        e = Engagement(name="approval-test", policy_revision=1)
        s.add(e)
        await s.flush()
        return e.id
    return await run_write_tx(session_factory, _tx)


@pytest.mark.asyncio
async def test_approve_edit_digest_and_trust_persistence(session_factory, eng_id):
    svc = ApprovalService(session_factory)
    req = await svc.request_approval(
        engagement_id=eng_id, intent_id=None, tool_name="bash",
        args={"command": "nmap 10.0.0.5"}, summary_of_risk="scan host",
    )
    assert req.status == "pending" and req.expires_at is not None
    edited = {"command": "nmap -sV 10.0.0.5"}
    row = await svc.approve(req.id, edited_args=edited, trust_scope="session_command_prefix")
    assert row.status == "approved" and row.args == edited
    assert row.args_sha256 == canonical_digest(edited)
    assert row.metadata_json["edit_trail"]
    assert row.metadata_json["decided_args_sha256"] == canonical_digest(edited)

    async def _q(s):
        return list((await s.execute(select(TrustedRule).where(TrustedRule.engagement_id == eng_id))).scalars().all())
    rules = await run_read_tx(session_factory, _q)
    assert len(rules) == 1 and rules[0].rule_type == "command_prefix" and rules[0].rule_value == "nmap"

    with pytest.raises(AlreadyDecidedError) as ei:
        await svc.reject(req.id)
    assert ei.value.current_status == "approved"
    with pytest.raises(AlreadyDecidedError) as ei2:
        await svc.approve("missing-id")
    assert ei2.value.current_status == "missing"


@pytest.mark.asyncio
async def test_session_tool_trust_rule_dedup_on_ten_concurrent_approves(session_factory, eng_id):
    svc = ApprovalService(session_factory)
    req = await svc.request_approval(engagement_id=eng_id, intent_id=None, tool_name="sqlmap", args={"target": "http://127.0.0.1/a"})

    results = await asyncio.gather(
        *(svc.approve(req.id, trust_scope="session_tool") for _ in range(10)),
        return_exceptions=True,
    )
    successes = [r for r in results if isinstance(r, ToolApproval)]
    errors = [r for r in results if isinstance(r, AlreadyDecidedError)]
    assert len(successes) == 1 and len(errors) == 9
    assert all(e.current_status == "approved" for e in errors)

    async def _q(s):
        return (await s.execute(select(func.count()).select_from(TrustedRule).where(TrustedRule.engagement_id == eng_id))).scalar_one()
    assert await run_read_tx(session_factory, _q) == 1


@pytest.mark.asyncio
async def test_wait_for_decision_cross_instance_stale_and_expiry(session_factory, eng_id):
    svc1 = ApprovalService(session_factory)
    svc2 = ApprovalService(session_factory)
    req = await svc1.request_approval(engagement_id=eng_id, intent_id=None, tool_name="nmap", args={"target": "127.0.0.1"})

    async def approve_later():
        await asyncio.sleep(0.15)
        await svc2.approve(req.id, decided_by="other-process")

    task = asyncio.create_task(approve_later())
    got = await svc1.wait_for_decision(req.id, timeout_s=2.0, poll_interval_s=0.05)
    await task
    assert got.status == "approved"

    # Stale policy revision after approval -> wait rejects row and raises StaleApproval.
    req2 = await svc1.request_approval(engagement_id=eng_id, intent_id=None, tool_name="nmap", args={"target": "127.0.0.1"}, policy_revision=1)
    await svc1.approve(req2.id)

    async def bump_rev(s):
        e = await s.get(Engagement, eng_id)
        e.policy_revision = 5
    await run_write_tx(session_factory, bump_rev)

    with pytest.raises(StaleApproval):
        await svc2.wait_for_decision(req2.id, timeout_s=2.0, poll_interval_s=0.05)
    async def _status(aid):
        async def _q(s):
            row = await s.get(ToolApproval, aid)
            return row.status, (row.metadata_json or {}).get("invalidation_reason")
        return await run_read_tx(session_factory, _q)
    st, inv = await _status(req2.id)
    assert st == "rejected" and inv == "policy_revision_changed"

    # Expired TTL auto-expires and never auto-approves.
    req3 = await svc1.request_approval(engagement_id=eng_id, intent_id=None, tool_name="nmap", args={}, timeout_s=0.05)
    with pytest.raises(ToolRejected):
        await svc1.wait_for_decision(req3.id, timeout_s=2.0, poll_interval_s=0.02)
    st, _ = await _status(req3.id)
    assert st == "expired"

    # Cancel event rejects pending row and raises ToolRejected.
    req4 = await svc1.request_approval(engagement_id=eng_id, intent_id=None, tool_name="nmap", args={}, timeout_s=10)
    cancel = asyncio.Event()
    cancel.set()
    with pytest.raises(ToolRejected) as ce:
        await svc1.wait_for_decision(req4.id, cancel_event=cancel, poll_interval_s=0.05)
    assert "task_stopped" in str(ce.value)
    st, _ = await _status(req4.id)
    assert st == "rejected"


@pytest.mark.asyncio
async def test_waiter_rejection_and_expire_stale_and_bulk_reject(session_factory, eng_id):
    svc = ApprovalService(session_factory)
    r1 = await svc.request_approval(engagement_id=eng_id, intent_id=None, tool_name="exploit", args={})
    waiter1 = asyncio.create_task(svc.wait_for_decision(r1.id, timeout_s=3, poll_interval_s=0.05))
    await asyncio.sleep(0.05)
    await svc.reject(r1.id, reason="not allowed here")
    with pytest.raises(ToolRejected):
        await waiter1

    r2 = await svc.request_approval(engagement_id=eng_id, intent_id=None, tool_name="exploit", args={}, timeout_s=-10)
    assert await svc.expire_stale() >= 1
    with pytest.raises(ToolRejected):
        await svc.wait_for_decision(r2.id, timeout_s=0.5)

    r3 = await svc.request_approval(engagement_id=eng_id, intent_id=None, tool_name="exploit", args={})
    r4 = await svc.request_approval(engagement_id=eng_id, intent_id=None, tool_name="exploit", args={})
    w3 = asyncio.create_task(svc.wait_for_decision(r3.id, timeout_s=3, poll_interval_s=0.05))
    n = await svc.reject_pending_for_engagement(eng_id, reason="task_stopped")
    assert n >= 2
    with pytest.raises(ToolRejected):
        await w3
    assert (await svc.approve.__self__._read_with_revision(r4.id))[0].status == "rejected"


@pytest.mark.asyncio
async def test_approvals_router_double_decide_and_trusted_rules(session_factory, eng_id):
    app = FastAPI()
    app.state.session_factory = session_factory
    register_error_handlers(app)
    app.include_router(approvals_router)

    assert get_approval_service(session_factory) is get_approval_service(session_factory)
    svc = get_approval_service(session_factory)
    row = await svc.request_approval(engagement_id=eng_id, intent_id=None, tool_name="nmap", args={"target": "127.0.0.1"})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r1, r2 = await asyncio.gather(
            client.post(f"/api/approvals/{row.id}/approve", json={"trust_scope": "session_tool"}),
            client.post(f"/api/approvals/{row.id}/approve", json={"trust_scope": "session_tool"}),
        )
        codes = sorted([r1.status_code, r2.status_code])
        assert codes == [200, 409]
        conflict = r1 if r1.status_code == 409 else r2
        assert conflict.json()["error"]["details"]["already_decided"] is True
        assert conflict.json()["error"]["details"]["current_status"] == "approved"

        lst = await client.get("/api/approvals", params={"status": "pending", "task_id": eng_id})
        assert lst.status_code == 200 and lst.json()["pending_count"] == 0
        det = await client.get(f"/api/approvals/{row.id}")
        assert det.status_code == 200 and det.json()["status"] == "approved"

        tr = await client.get("/api/approvals/trusted-rules", params={"task_id": eng_id})
        assert tr.status_code == 200 and tr.json()["total"] == 1
        rid = tr.json()["items"][0]["id"]
        dele = await client.delete(f"/api/approvals/trusted-rules/{rid}")
        assert dele.status_code == 200 and dele.json() == {"deleted": True}
        r_missing = await client.post("/api/approvals/missing/approve", json={})
        assert r_missing.status_code == 404
