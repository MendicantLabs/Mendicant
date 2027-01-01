"""Phase 7.3 lifecycle-integrity acceptance tests (FR-7.22, FR-9.06)."""

from __future__ import annotations

import asyncio

import pytest

from mendicant.agents.hitl import ApprovalGate, ApprovalQueue, ToolRejected
from mendicant.agents.policy import canonical_digest
from mendicant.db.models import Intent
from mendicant.db.recovery import RECOVERY_NOTE, recover_interrupted


@pytest.mark.asyncio
async def test_recover_interrupted_marks_running_only_and_is_idempotent(session_factory):
    async with session_factory() as session:
        running = Intent(instruction="stale scan", status="running")
        queued = Intent(instruction="queued scan", status="queued")
        completed = Intent(instruction="done scan", status="completed")
        session.add_all([running, queued, completed])
        await session.commit()

        recovered = await recover_interrupted(session)
        assert [r.id for r in recovered] == [running.id]
        assert running.status == "interrupted"
        assert running.error == RECOVERY_NOTE
        assert running.finished_at is not None
        assert queued.status == "queued"
        assert completed.status == "completed"

        # Never replayed or re-flagged on a subsequent boot.
        assert await recover_interrupted(session) == []
        assert queued.status == "queued"


@pytest.mark.asyncio
async def test_approval_queue_double_decide_race_first_decision_wins(session_factory):
    queue = ApprovalQueue()
    gate = ApprovalGate(queue.decider)

    async def worker_call():
        async with session_factory() as session:
            return await gate.check(
                session,
                tool_name="ffuf",
                category="exploit",
                args={"target": "127.0.0.1", "rate": 50},
                intent_id=None,
            )

    task = asyncio.create_task(worker_call())
    for _ in range(200):
        if queue.pending_count() == 1:
            break
        await asyncio.sleep(0.01)
    pending = queue.pending()
    assert len(pending) == 1
    approval_id = pending[0].id

    edited = {"target": "127.0.0.2", "rate": 100}
    assert await queue.approve(approval_id, edited_args=edited) is True
    # Immediate racing decisions before waiter cleanup must not raise.
    assert await queue.approve(approval_id) is False
    assert await queue.reject(approval_id) is False

    record = await task
    assert record.status == "approved"
    assert record.args == edited
    assert record.args_sha256 == canonical_digest(edited)
    assert record.metadata_json["edit_trail"]["changed"]["target"] == {
        "from": "127.0.0.1",
        "to": "127.0.0.2",
    }
    assert queue.pending_count() == 0


@pytest.mark.asyncio
async def test_approval_queue_reject_resolves_worker_once(session_factory):
    queue = ApprovalQueue()
    gate = ApprovalGate(queue.decider)

    async def worker_call():
        async with session_factory() as session:
            await gate.check(
                session,
                tool_name="brute",
                category="bruteforce",
                args={"target": "127.0.0.1"},
                intent_id=None,
            )

    task = asyncio.create_task(worker_call())
    for _ in range(200):
        if queue.pending_count() == 1:
            break
        await asyncio.sleep(0.01)
    approval_id = queue.pending()[0].id
    assert await queue.reject(approval_id) is True
    assert await queue.reject(approval_id) is False
    assert await queue.approve(approval_id) is False
    with pytest.raises(ToolRejected):
        await task


