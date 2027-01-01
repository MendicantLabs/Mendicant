"""Integration coverage for durable, tool-free oversight conversations."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from alembic import command
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from mendicant.api.errors import register_error_handlers
from mendicant.api.routers.oversight import router
from mendicant.db.migrate import alembic_config
from mendicant.db.models import (
    ActivityEvent,
    AgentRecord,
    AuditLog,
    Engagement,
    Finding,
    FindingRetest,
    Intent,
    LLMProfile,
    OversightConversation,
    OversightMessage,
    RoleConfig,
    ToolApproval,
    WorkerDirective,
    WorkerRuntime,
    WorkerStep,
)
from mendicant.db.seed import recover_platform_state
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.security.redaction import register_secret_value, unregister_secret_value


def _app(session_factory, complete) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    register_error_handlers(app)
    app.state.session_factory = session_factory
    app.state.llm_pool = SimpleNamespace(complete=complete)
    return app


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _seed(session_factory):
    async def _tx(session):
        a = Engagement(
            name="Assessment A",
            objective="Assess the authorized objective",
            status="running",
        )
        b = Engagement(
            name="Assessment B", objective="Other assessment", status="draft"
        )
        session.add_all([a, b])
        await session.flush()
        default = LLMProfile(
            id="p-default",
            name="Default",
            provider="test",
            model="model-default",
            base_url="https://provider.invalid/?credential=do-not-expose",
            is_default=True,
        )
        worker_profile = LLMProfile(
            id="p-worker",
            name="Worker",
            provider="test",
            model="model-worker",
            is_worker_default=True,
        )
        reporter_profile = LLMProfile(
            id="p-reporter", name="Reporter", provider="test", model="model-reporter"
        )
        session.add_all([default, worker_profile, reporter_profile])
        intent_a = Intent(
            engagement_id=a.id,
            instruction="Review the recorded assignment",
            status="running",
            worker_id="worker-a",
        )
        intent_b = Intent(
            engagement_id=b.id, instruction="Other task assignment", status="queued"
        )
        session.add_all([intent_a, intent_b])
        await session.flush()
        session.add_all(
            [
                WorkerRuntime(
                    engagement_id=a.id,
                    worker_id="worker-a",
                    status="running",
                    current_intent_id=intent_a.id,
                    completed_count=3,
                    error="Recorded failure with api_key=abcd1234",
                ),
                WorkerRuntime(
                    engagement_id=a.id, worker_id="worker-a-2", status="idle"
                ),
                WorkerRuntime(engagement_id=b.id, worker_id="worker-b", status="idle"),
                AgentRecord(
                    name="worker-a",
                    role="worker",
                    llm_profile_id="p-worker",
                    system_prompt="DO NOT EXPOSE PROMPT",
                ),
                RoleConfig(
                    role="reporter",
                    system_prompt="DO NOT EXPOSE PROMPT",
                    llm_profile_id="p-reporter",
                ),
            ]
        )
        finding_a = Finding(
            engagement_id=a.id, title="Finding A", status="verified", severity="high"
        )
        finding_b = Finding(engagement_id=b.id, title="Finding B")
        session.add_all([finding_a, finding_b])
        await session.flush()
        retest_a = FindingRetest(
            finding_id=finding_a.id,
            status="completed",
            conclusion="confirmed",
            llm_profile_id="p-worker",
            notes="DO NOT EXPOSE RETEST NOTES",
        )
        retest_b = FindingRetest(finding_id=finding_b.id, status="completed")
        session.add_all([retest_a, retest_b])
        session.add_all(
            [
                WorkerStep(
                    engagement_id=a.id,
                    worker_id="worker-a",
                    step_index=1,
                    kind="observation",
                    summary="Checkpoint alpha",
                    duration_ms=12.5,
                ),
                WorkerStep(
                    engagement_id=a.id,
                    worker_id="worker-a-2",
                    step_index=2,
                    kind="scope_denied",
                    summary="Scope denied this request",
                ),
                ActivityEvent(
                    engagement_id=a.id,
                    kind="worker_checkpoint",
                    actor="worker:worker-a",
                    payload={
                        "worker_id": "worker-a",
                        "summary": "Activity checkpoint beta",
                        "args": {"password": "do-not-expose-args"},
                    },
                ),
                ToolApproval(
                    engagement_id=a.id,
                    intent_id=intent_a.id,
                    tool_name="safe_tool_name",
                    status="pending",
                    args={"password": "do-not-expose-approval"},
                ),
            ]
        )
        await session.flush()
        return {
            "a": a.id,
            "b": b.id,
            "intent_a": intent_a.id,
            "retest_a": retest_a.id,
            "retest_b": retest_b.id,
        }

    return await run_write_tx(session_factory, _tx)


async def _create(client: AsyncClient, task_id: str, role: str, subject_id: str):
    response = await client.post(
        f"/api/tasks/{task_id}/oversight/conversations",
        json={"role": role, "subject_id": subject_id},
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_snapshot_has_safe_complete_participant_cards(session_factory):
    ids = await _seed(session_factory)
    complete = AsyncMock(return_value=SimpleNamespace(content="ok"))
    async with _client(_app(session_factory, complete)) as client:
        response = await client.get(f"/api/tasks/{ids['a']}/oversight")
        assert response.status_code == 200, response.text
        body = response.json()

    assert body["assessment"] == {
        "id": ids["a"],
        "task_id": ids["a"],
        "name": "Assessment A",
        "status": "running",
        "objective": "Assess the authorized objective",
        "state_version": 0,
        "archived_at": None,
    }
    cards = {(c["role"], c["subject_id"]): c for c in body["agents"]}
    assert set(cards) == {
        ("worker", "worker-a"),
        ("worker", "worker-a-2"),
        ("retester", ids["retest_a"]),
        ("reporter", ids["a"]),
        ("coordinator", ids["a"]),
    }
    worker = cards[("worker", "worker-a")]
    assert (
        worker["assigned_objective"] == f"Recorded worker assignment {ids['intent_a']}"
    )
    assert worker["resolved_model_name"] == "model-worker"
    assert worker["runtime"] == {
        "present": True,
        "state": "running",
        "source": "persisted",
    }
    assert worker["conversation_mode"] == "directive"
    assert worker["incarnation_id"] and len(worker["incarnation_id"]) == 36
    assert worker["identity"]["incarnation_id"] == worker["incarnation_id"]
    assert {b["kind"] for b in worker["blockers"]} == {"approval", "error"}
    assert worker["recent_activity"][0]["record_type"] == "historical_record"
    assert (
        cards[("worker", "worker-a-2")]["blockers"] == []
    )  # scope denial is not an inferred blocker
    assert (
        cards[("worker", "worker-a-2")]["assigned_objective"]
        == "No current assignment recorded"
    )
    retest = cards[("retester", ids["retest_a"])]
    assert retest["assigned_objective"] == "Retest finding: Finding A"
    assert retest["current_state"]["evidence_count"] == 0
    assert cards[("reporter", ids["a"])]["resolved_model_name"] == "model-reporter"
    assert cards[("reporter", ids["a"])]["conversation_mode"] == "direct"
    assert cards[("coordinator", ids["a"])]["conversation_mode"] == "direct"
    assert all(card["snapshot_at"] == body["snapshot_at"] for card in body["agents"])
    approval = body["pending_approvals"][0]
    assert approval["tool_name"] == "safe_tool_name"
    assert approval["args"] == {}
    assert approval["engagement_id"] == ids["a"] and approval["task_id"] == ids["a"]
    assert "policy_revision" in approval and "summary_of_risk" in approval
    assert "category" in approval and approval["created_at"]
    serialized = json.dumps(body)
    for forbidden in (
        "do-not-expose",
        "DO NOT EXPOSE",
        "abcd1234",
        "do-not-expose-approval",
        "do-not-expose-args",
        "provider.invalid",
    ):
        assert forbidden not in serialized
    complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_sensitive_execution_text_and_unrelated_grounding_never_cross_boundaries(
    session_factory,
):
    ids = await _seed(session_factory)
    forbidden = (
        "RAW_PROMPT_7f3a",
        "RAW_ARGS_91b2",
        "RAW_OUTPUT_42ac",
        "RAW_EVENT_58bd",
        "RAW_RISK_63ef",
        "RAW_ERROR_84gh",
    )

    async def _sensitive_records(session):
        intent = await session.get(Intent, ids["intent_a"])
        intent.instruction = (
            "Full worker prompt: curl https://target.invalid --token RAW_PROMPT_7f3a"
        )
        worker = await session.get(WorkerRuntime, (ids["a"], "worker-a"))
        worker.status = "stopped"
        worker.error = "Provider failed after RAW_ERROR_84gh"
        approval = await session.scalar(
            select(ToolApproval).where(ToolApproval.engagement_id == ids["a"])
        )
        approval.metadata_json = {
            "category": "exploit",
            "summary_of_risk": "Runs shell command: curl --data RAW_RISK_63ef",
        }
        session.add_all(
            [
                WorkerStep(
                    engagement_id=ids["a"],
                    worker_id="worker-a",
                    intent_id=ids["intent_a"],
                    step_index=10,
                    kind="tool_call",
                    tool_name="bash",
                    summary='{"command":"curl --data RAW_ARGS_91b2"}',
                ),
                WorkerStep(
                    engagement_id=ids["a"],
                    worker_id="worker-a",
                    intent_id=ids["intent_a"],
                    step_index=11,
                    kind="tool_result",
                    tool_name="bash",
                    summary="Raw command output RAW_OUTPUT_42ac",
                ),
                ActivityEvent(
                    engagement_id=ids["a"],
                    kind="tool_event",
                    actor="worker:worker-a",
                    payload={
                        "worker_id": "worker-a",
                        "summary": "Raw event command RAW_EVENT_58bd",
                    },
                ),
            ]
        )

    await run_write_tx(session_factory, _sensitive_records)
    complete = AsyncMock(return_value=SimpleNamespace(content="Safe oversight answer"))
    async with _client(_app(session_factory, complete)) as client:
        snapshot_response = await client.get(f"/api/tasks/{ids['a']}/oversight")
        activity_response = await client.get(
            f"/api/tasks/{ids['a']}/oversight/activity"
        )
        assert snapshot_response.status_code == 200
        assert activity_response.status_code == 200
        public_text = snapshot_response.text + activity_response.text
        for value in forbidden:
            assert value not in public_text

        snapshot = snapshot_response.json()
        worker_card = next(
            card
            for card in snapshot["agents"]
            if card["role"] == "worker" and card["subject_id"] == "worker-a"
        )
        assert (
            worker_card["assigned_objective"]
            == f"Recorded worker assignment {ids['intent_a']}"
        )
        assert all(
            "RAW_" not in json.dumps(activity)
            for activity in worker_card["recent_activity"]
        )
        assert snapshot["pending_approvals"][0]["summary_of_risk"] == (
            "Approval required for safe_tool_name. Review exact arguments in Approval records before deciding."
        )

        worker_conversation = await _create(client, ids["a"], "worker", "worker-a")
        worker_response = await client.post(
            f"/api/tasks/{ids['a']}/oversight/conversations/{worker_conversation['id']}/messages",
            json={"content": "Explain the recorded worker state"},
        )
        assert worker_response.status_code == 200
        worker_call = complete.await_args_list[-1].kwargs
        for value in forbidden:
            assert value not in worker_call["system_prompt"]
        assert "worker-a-2" not in worker_call["system_prompt"]
        worker_sources = worker_response.json()["assistant_message"]["provenance"][
            "sources"
        ]
        assert worker_sources
        assert all("worker-a-2" not in json.dumps(source) for source in worker_sources)
        assert all(
            ids["retest_a"] not in json.dumps(source) for source in worker_sources
        )

        retest_conversation = await _create(
            client, ids["a"], "retester", ids["retest_a"]
        )
        retest_response = await client.post(
            f"/api/tasks/{ids['a']}/oversight/conversations/{retest_conversation['id']}/messages",
            json={"content": "Explain this retest only"},
        )
        assert retest_response.status_code == 200
        retest_call = complete.await_args_list[-1].kwargs
        assert '"pending_approvals": []' in retest_call["system_prompt"]
        assert "safe_tool_name" not in retest_call["system_prompt"]
        assert "worker-a" not in retest_call["system_prompt"]
        retest_sources = retest_response.json()["assistant_message"]["provenance"][
            "sources"
        ]
        assert retest_sources
        assert {source["record_type"] for source in retest_sources} <= {
            "engagement",
            "finding_retest",
            "finding",
        }
        assert all(
            source["record_type"] != "tool_approval" for source in retest_sources
        )
        for value in forbidden:
            assert value not in retest_call["system_prompt"]


@pytest.mark.asyncio
async def test_unique_get_or_create_participant_validation_and_ownership(
    session_factory,
):
    ids = await _seed(session_factory)
    app = _app(session_factory, AsyncMock())
    async with _client(app) as client:
        first = await _create(client, ids["a"], "worker", "worker-a")
        second = await _create(client, ids["a"], "worker", "worker-a")
        assert first["created"] is True and second["created"] is False
        assert first["id"] == second["id"]

        concurrent = await asyncio.gather(
            *[
                client.post(
                    f"/api/tasks/{ids['a']}/oversight/conversations",
                    json={"role": "coordinator", "subject_id": ids["a"]},
                )
                for _ in range(6)
            ]
        )
        assert all(r.status_code == 200 for r in concurrent)
        assert len({r.json()["id"] for r in concurrent}) == 1

        for role, subject in (("worker", "worker-b"), ("retester", ids["retest_b"])):
            wrong = await client.post(
                f"/api/tasks/{ids['a']}/oversight/conversations",
                json={"role": role, "subject_id": subject},
            )
            assert wrong.status_code == 404
        wrong_virtual = await client.post(
            f"/api/tasks/{ids['a']}/oversight/conversations",
            json={"role": "reporter", "subject_id": ids["b"]},
        )
        assert wrong_virtual.status_code == 400
        invalid = await client.post(
            f"/api/tasks/{ids['a']}/oversight/conversations",
            json={"role": "root", "subject_id": ids["a"]},
        )
        assert invalid.status_code == 400
        wrong_owner = await client.get(
            f"/api/tasks/{ids['b']}/oversight/conversations/{first['id']}"
        )
        assert wrong_owner.status_code == 404
        arbitrary_model = await client.post(
            f"/api/tasks/{ids['a']}/oversight/conversations/{first['id']}/messages",
            json={"content": "hello", "profile_id": "attacker-choice"},
        )
        assert arbitrary_model.status_code == 422

    count = await run_read_tx(
        session_factory,
        lambda s: s.scalar(select(func.count()).select_from(OversightConversation)),
    )
    assert count == 2


@pytest.mark.asyncio
async def test_historical_conversation_lookup_and_writes_are_read_only(session_factory):
    ids = await _seed(session_factory)
    complete = AsyncMock(return_value=SimpleNamespace(content="should not be called"))
    async with _client(_app(session_factory, complete)) as client:
        missing = await client.get(
            f"/api/tasks/{ids['a']}/oversight/conversations",
            params={"role": "worker", "subject_id": "worker-a"},
        )
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "conversation_not_found"

        worker = await _create(client, ids["a"], "worker", "worker-a")
        reporter = await _create(client, ids["a"], "reporter", ids["a"])
        found = await client.get(
            f"/api/tasks/{ids['a']}/oversight/conversations",
            params={"role": "worker", "subject_id": "worker-a"},
        )
        assert found.status_code == 200, found.text
        assert found.json()["id"] == worker["id"]
        assert found.json()["conversation_mode"] == "directive"
        assert "created" not in found.json()

        async def _write_counts(session):
            return {
                "conversations": await session.scalar(select(func.count()).select_from(OversightConversation)),
                "messages": await session.scalar(select(func.count()).select_from(OversightMessage)),
                "directives": await session.scalar(select(func.count()).select_from(WorkerDirective)),
                "events": await session.scalar(select(func.count()).select_from(ActivityEvent)),
                "audits": await session.scalar(select(func.count()).select_from(AuditLog)),
            }

        before = await run_read_tx(session_factory, _write_counts)
        for status, archived_at in (
            ("completed", None),
            ("stopped", None),
            ("failed", None),
            ("archived", None),
            ("stopping", None),
            ("pausing", None),
            ("running", datetime.now(timezone.utc)),
        ):
            async def _make_historical(session):
                task = await session.get(Engagement, ids["a"])
                task.status = status
                task.archived_at = archived_at

            await run_write_tx(session_factory, _make_historical)
            still_readable = await client.get(
                f"/api/tasks/{ids['a']}/oversight/conversations",
                params={"role": "worker", "subject_id": "worker-a"},
            )
            assert still_readable.status_code == 200
            assert still_readable.json()["id"] == worker["id"]

            create = await client.post(
                f"/api/tasks/{ids['a']}/oversight/conversations",
                json={"role": "worker", "subject_id": "worker-a-2"},
            )
            assert create.status_code == 409
            assert create.json()["error"]["code"] == "task_read_only"

            worker_mode = "directive" if status in {"draft", "starting", "running", "paused"} else "read_only"
            for conversation, expected_mode in ((worker, worker_mode), (reporter, "direct")):
                send = await client.post(
                    f"/api/tasks/{ids['a']}/oversight/conversations/{conversation['id']}/messages",
                    json={"content": "must not be stored", "expected_mode": expected_mode},
                )
                assert send.status_code == 409
                assert send.json()["error"]["code"] == "task_read_only"

            after = await run_read_tx(session_factory, _write_counts)
            assert after == before

    assert complete.await_count == 0


@pytest.mark.asyncio
async def test_inflight_response_closes_operator_without_historical_assistant_writes(session_factory):
    ids = await _seed(session_factory)
    started = asyncio.Event()
    release = asyncio.Event()

    async def _complete(**_kwargs):
        started.set()
        await release.wait()
        return SimpleNamespace(content="must not be persisted after completion")

    async with _client(_app(session_factory, _complete)) as client:
        conversation = await _create(client, ids["a"], "reporter", ids["a"])
        pending = asyncio.create_task(
            client.post(
                f"/api/tasks/{ids['a']}/oversight/conversations/{conversation['id']}/messages",
                json={"content": "Accepted before the lifecycle changed", "expected_mode": "direct"},
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2)

        async def _accepted_counts(session):
            return {
                "messages": await session.scalar(select(func.count()).select_from(OversightMessage)),
                "events": await session.scalar(select(func.count()).select_from(ActivityEvent)),
                "audits": await session.scalar(select(func.count()).select_from(AuditLog)),
                "conversation_updated_at": await session.scalar(
                    select(OversightConversation.updated_at).where(OversightConversation.id == conversation["id"])
                ),
            }

        before = await run_read_tx(session_factory, _accepted_counts)

        async def _complete_task(session):
            task = await session.get(Engagement, ids["a"])
            task.status = "completed"

        await run_write_tx(session_factory, _complete_task)
        release.set()
        response = await asyncio.wait_for(pending, timeout=2)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["assistant_message"] is None
        assert body["delivery_status"] == "failed"
        assert body["delivery_state"]["status_detail"] == "task_became_read_only"
        assert body["error"]["code"] == "task_read_only"
        assert body["operator_message"]["delivery_status"] == "failed"
        assert body["operator_message"]["status_detail"] == "task_became_read_only"
        assert len(body["messages"]) == 1
        assert "must not be persisted after completion" not in response.text
        assert await run_read_tx(session_factory, _accepted_counts) == before

        history = await client.get(
            f"/api/tasks/{ids['a']}/oversight/conversations/{conversation['id']}"
        )
        assert history.status_code == 200
        assert history.json()["delivery_status"] == "failed"
        assert len(history.json()["messages"]) == 1


@pytest.mark.asyncio
async def test_persistent_tool_free_history_last_four_context_provenance_and_audits(
    session_factory,
):
    ids = await _seed(session_factory)
    complete = AsyncMock(
        side_effect=[SimpleNamespace(content=f"answer-{i}") for i in range(6)]
    )
    secret = "oversight-test-secret-value"
    register_secret_value(secret)
    try:
        async with _client(_app(session_factory, complete)) as client:
            conversation = await _create(client, ids["a"], "retester", ids["retest_a"])
            for i in range(6):
                text = f"question-{i}" + (f" {secret}" if i == 0 else "")
                response = await client.post(
                    f"/api/tasks/{ids['a']}/oversight/conversations/{conversation['id']}/messages",
                    json={"content": text},
                )
                assert response.status_code == 200, response.text
                body = response.json()
                assert body["delivery_status"] == "delivered"
                assert len(body["messages"]) == 2 * (i + 1)
                assert body["messages"][-1]["id"] == body["assistant_message"]["id"]
                assert body["assistant_message"]["kind"] == "generated_status"
                assert body["assistant_message"]["delivery_status"] == "delivered"
                provenance = body["assistant_message"]["provenance"]
                assert provenance["snapshot_at"] and provenance["sources"]
                assert all(
                    set(s) == {"record_type", "record_id", "fields"}
                    for s in provenance["sources"]
                )
                assert secret not in json.dumps(body)

        # A newly constructed app sees the same durable history (no in-memory thread state).
        async with _client(_app(session_factory, complete)) as client:
            history = await client.get(
                f"/api/tasks/{ids['a']}/oversight/conversations/{conversation['id']}"
            )
            assert history.status_code == 200
            messages = history.json()["messages"]
            assert len(messages) == 12
            assert [m["role"] for m in messages] == ["user", "assistant"] * 6
            assert all(m["record_type"] == "historical_record" for m in messages)
    finally:
        unregister_secret_value(secret)

    assert complete.await_count == 6
    last = complete.await_args_list[-1].kwargs
    assert last["tools"] == []
    assert last["role"] == "retester" and last["engagement_id"] == ids["a"]
    assert (
        "session_id" not in last
        and "intent_id" not in last
        and "profile_id" not in last
    )
    assert len(last["messages"]) == 9  # four previous exchanges + the new question
    assert [m["content"] for m in last["messages"]] == [
        "question-1",
        "answer-1",
        "question-2",
        "answer-2",
        "question-3",
        "answer-3",
        "question-4",
        "answer-4",
        "question-5",
    ]
    assert secret not in str(complete.await_args_list)

    async def _audits(session):
        return list(
            (
                await session.execute(
                    select(AuditLog).where(AuditLog.action.like("oversight.%"))
                )
            )
            .scalars()
            .all()
        )

    rows = await run_read_tx(session_factory, _audits)
    assert sum(a.action == "oversight.message_sent" for a in rows) == 6
    assert sum(a.action == "oversight.response_generated" for a in rows) == 6
    assert all("content" not in a.diff_json for a in rows)
    assert secret not in json.dumps([a.diff_json for a in rows])

    async def _events(session):
        return list(
            (
                await session.execute(
                    select(ActivityEvent).where(ActivityEvent.kind.like("oversight.%"))
                )
            )
            .scalars()
            .all()
        )

    events = await run_read_tx(session_factory, _events)
    assert sum(e.kind == "oversight.message_sent" for e in events) == 6
    assert sum(e.kind == "oversight.response_generated" for e in events) == 6
    for event in events:
        assert event.engagement_id == ids["a"]
        assert event.payload["conversation_id"] == conversation["id"]
        assert "content" not in event.payload and "args" not in event.payload
        assert "operator_message_id" in event.payload
    assert secret not in json.dumps([e.payload for e in events])


@pytest.mark.asyncio
async def test_llm_failure_is_durable_generic_and_audited(session_factory):
    ids = await _seed(session_factory)
    complete = AsyncMock(
        side_effect=RuntimeError("provider password=do-not-expose-failure")
    )
    async with _client(_app(session_factory, complete)) as client:
        conversation = await _create(client, ids["a"], "retester", ids["retest_a"])
        response = await client.post(
            f"/api/tasks/{ids['a']}/oversight/conversations/{conversation['id']}/messages",
            json={"content": "Please summarize status"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["delivery_status"] == "failed"
        assert body["delivery_state"]["status_detail"] == "model_unavailable"
        assert body["operator_message"]["delivery_status"] == "failed"
        assert body["assistant_message"]["delivery_status"] == "failed"
        assert body["assistant_message"]["kind"] == "generated_status"
        assert body["assistant_message"]["provenance"]["snapshot_at"]
        assert "do-not-expose-failure" not in json.dumps(body)
        history = await client.get(
            f"/api/tasks/{ids['a']}/oversight/conversations/{conversation['id']}"
        )
        assert len(history.json()["messages"]) == 2
        assert history.json()["delivery_status"] == "failed"

    async def _audit(session):
        return list(
            (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.action == "oversight.response_failed"
                    )
                )
            )
            .scalars()
            .all()
        )

    audits = await run_read_tx(session_factory, _audit)
    assert len(audits) == 1
    assert audits[0].diff_json["status_detail"] == "model_unavailable"
    assert "do-not-expose-failure" not in json.dumps(audits[0].diff_json)

    async def _failure_event(session):
        event = await session.scalar(
            select(ActivityEvent).where(
                ActivityEvent.kind == "oversight.response_failed"
            )
        )
        return dict(event.payload) if event else None

    failure_payload = await run_read_tx(session_factory, _failure_event)
    assert failure_payload is not None
    assert failure_payload["delivery_status"] == "failed"
    assert "content" not in failure_payload


@pytest.mark.asyncio
async def test_reporter_coordinator_direct_and_retester_read_only(session_factory):
    ids = await _seed(session_factory)
    complete = AsyncMock(return_value=SimpleNamespace(content="Direct safe answer"))
    async with _client(_app(session_factory, complete)) as client:
        for role, subject, kind, mode in (
            ("reporter", ids["a"], "direct_response", "direct"),
            ("coordinator", ids["a"], "direct_response", "direct"),
            ("retester", ids["retest_a"], "generated_status", "read_only"),
        ):
            conversation = await _create(client, ids["a"], role, subject)
            assert conversation["conversation_mode"] == mode
            response = await client.post(
                f"/api/tasks/{ids['a']}/oversight/conversations/{conversation['id']}/messages",
                json={"content": "What is recorded?"},
            )
            assert response.status_code == 200
            assert response.json()["assistant_message"]["kind"] == kind
            call = complete.await_args_list[-1].kwargs
            assert call["role"] == role and call["tools"] == []
            assert "session_id" not in call and "intent_id" not in call
            if role in {"reporter", "coordinator"}:
                assert "directly" in call["system_prompt"]
            else:
                assert "cannot accept instructions" in call["system_prompt"]


@pytest.mark.asyncio
async def test_two_assessments_and_agents_have_isolated_history_and_activity(
    session_factory,
):
    ids = await _seed(session_factory)
    complete = AsyncMock(
        side_effect=lambda **kwargs: SimpleNamespace(content=f"answer-{kwargs['role']}")
    )
    async with _client(_app(session_factory, complete)) as client:
        a_conversation = await _create(client, ids["a"], "worker", "worker-a")
        b_conversation = await _create(client, ids["b"], "worker", "worker-b")
        await client.post(
            f"/api/tasks/{ids['a']}/oversight/conversations/{a_conversation['id']}/messages",
            json={"content": "question only for A"},
        )
        await client.post(
            f"/api/tasks/{ids['b']}/oversight/conversations/{b_conversation['id']}/messages",
            json={"content": "question only for B"},
        )
        history_a = await client.get(
            f"/api/tasks/{ids['a']}/oversight/conversations/{a_conversation['id']}"
        )
        history_b = await client.get(
            f"/api/tasks/{ids['b']}/oversight/conversations/{b_conversation['id']}"
        )
        assert (
            "question only for A" in history_a.text
            and "question only for B" not in history_a.text
        )
        assert (
            "question only for B" in history_b.text
            and "question only for A" not in history_b.text
        )
        cross_send = await client.post(
            f"/api/tasks/{ids['b']}/oversight/conversations/{a_conversation['id']}/messages",
            json={"content": "must not cross"},
        )
        assert cross_send.status_code == 404
        snapshot_b = await client.get(f"/api/tasks/{ids['b']}/oversight")
        subjects = {(c["role"], c["subject_id"]) for c in snapshot_b.json()["agents"]}
        assert ("worker", "worker-a") not in subjects
        assert ("worker", "worker-b") in subjects
        activity_a = await client.get(f"/api/tasks/{ids['a']}/oversight/activity")
        activity_b = await client.get(f"/api/tasks/{ids['b']}/oversight/activity")
        assert "worker-a" in activity_a.text and "worker-b" not in activity_a.text
        assert "worker-b" in activity_b.text and "worker-a" not in activity_b.text
    assert complete.await_count == 0


@pytest.mark.asyncio
async def test_timeline_search_safe_details_and_bounds(session_factory):
    ids = await _seed(session_factory)
    async with _client(_app(session_factory, AsyncMock())) as client:
        response = await client.get(
            f"/api/tasks/{ids['a']}/oversight/activity",
            params={"search": "worker_checkpoint", "limit": 10},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 1
        item = body["items"][0]
        assert item["id"].startswith("activity_event:")
        assert item["kind"] == "worker_checkpoint"
        assert item["agent"] == {"role": "worker", "subject_id": "worker-a"}
        assert item["record_type"] == "historical_record"
        assert "args" not in item["details"]
        assert "do-not-expose-args" not in json.dumps(item)

        by_worker = await client.get(
            f"/api/tasks/{ids['a']}/oversight/activity",
            params={"search": "worker-a", "limit": 1},
        )
        assert by_worker.status_code == 200 and len(by_worker.json()["items"]) == 1
        assert by_worker.json()["total"] >= 2
        by_kind = await client.get(
            f"/api/tasks/{ids['a']}/oversight/activity",
            params={"search": "scope_denied"},
        )
        assert by_kind.status_code == 200
        assert any(i["kind"] == "scope_denied" for i in by_kind.json()["items"])
        too_large = await client.get(
            f"/api/tasks/{ids['a']}/oversight/activity", params={"limit": 201}
        )
        assert too_large.status_code == 422


@pytest.mark.asyncio
async def test_timeline_exposes_safe_execution_evidence_without_raw_text(session_factory):
    ids = await _seed(session_factory)
    raw_values = (
        "RAW_STEP_SUMMARY_EXECUTION",
        "RAW_STEP_ARGS_EXECUTION",
        "RAW_STEP_OUTPUT_EXECUTION",
        "RAW_EVENT_SUMMARY_EXECUTION",
        "RAW_EVENT_ARGS_EXECUTION",
        "RAW_EVENT_OUTPUT_EXECUTION",
    )

    async def _execution_records(session):
        session.add_all(
            [
                WorkerStep(
                    engagement_id=ids["a"],
                    worker_id="worker-a",
                    intent_id=ids["intent_a"],
                    step_index=40,
                    kind="safe_execution_step",
                    tool_name="scanner",
                    summary="RAW_STEP_SUMMARY_EXECUTION",
                    metadata_json={
                        "evidence_id": "evidence-step-1",
                        "tool_execution_id": "execution-step-1",
                        "exit_status": "success",
                        "exit_code": 0,
                        "timed_out": False,
                        "blocked_by_scope": False,
                        "retrieval_status": "success",
                        "source_tool_execution_id": "source-step-1",
                        "source_exit_status": "timeout",
                        "source_exit_code": 124,
                        "source_timed_out": True,
                        "source_blocked_by_scope": False,
                        "args": {"command": "RAW_STEP_ARGS_EXECUTION"},
                        "output": "RAW_STEP_OUTPUT_EXECUTION",
                    },
                ),
                ActivityEvent(
                    engagement_id=ids["a"],
                    kind="safe_execution_event",
                    actor="worker:worker-a",
                    payload={
                        "worker_id": "worker-a",
                        "evidence_id": "evidence-event-1",
                        "tool_execution_id": "execution-event-1",
                        "exit_status": "blocked",
                        "exit_code": 2,
                        "timed_out": False,
                        "blocked_by_scope": True,
                        "retrieval_status": "success",
                        "source_tool_execution_id": "source-event-1",
                        "source_exit_status": "timeout",
                        "source_exit_code": 124,
                        "source_timed_out": True,
                        "source_blocked_by_scope": False,
                        "summary": "RAW_EVENT_SUMMARY_EXECUTION",
                        "args": {"command": "RAW_EVENT_ARGS_EXECUTION"},
                        "output": "RAW_EVENT_OUTPUT_EXECUTION",
                    },
                ),
            ]
        )

    await run_write_tx(session_factory, _execution_records)
    async with _client(_app(session_factory, AsyncMock())) as client:
        response = await client.get(f"/api/tasks/{ids['a']}/oversight/activity")
        assert response.status_code == 200, response.text

    items = {item["kind"]: item for item in response.json()["items"]}
    step = items["safe_execution_step"]
    event = items["safe_execution_event"]
    for item, prefix in ((step, "step"), (event, "event")):
        details = item["details"]
        assert details["evidence_id"] == f"evidence-{prefix}-1"
        assert details["tool_execution_id"] == f"execution-{prefix}-1"
        assert details["exit_code"] == (0 if prefix == "step" else 2)
        assert details["timed_out"] is False
        assert details["retrieval_status"] == "success"
        assert details["source_tool_execution_id"] == f"source-{prefix}-1"
        assert details["source_exit_status"] == "timeout"
        assert details["source_exit_code"] == 124
        assert details["source_timed_out"] is True
        assert details["source_blocked_by_scope"] is False
        assert "summary" not in details
        assert "args" not in details
        assert "output" not in details

    assert step["details"]["exit_status"] == "success"
    assert step["details"]["blocked_by_scope"] is False
    assert event["details"]["exit_status"] == "blocked"
    assert event["details"]["blocked_by_scope"] is True
    for raw_value in raw_values:
        assert raw_value not in response.text


@pytest.mark.asyncio
async def test_restart_recovery_fails_only_processing_operator_messages(
    session_factory,
):
    ids = await _seed(session_factory)
    complete = AsyncMock(return_value=SimpleNamespace(content="saved answer"))

    async with _client(_app(session_factory, complete)) as client:
        conversation = await _create(client, ids["a"], "retester", ids["retest_a"])
        delivered = await client.post(
            f"/api/tasks/{ids['a']}/oversight/conversations/{conversation['id']}/messages",
            json={"content": "delivered question"},
        )
        delivered_operator_id = delivered.json()["operator_message"]["id"]

    async def _add_interrupted(session):
        row = OversightMessage(
            conversation_id=conversation["id"],
            role="user",
            kind="operator_message",
            content="question interrupted by process loss",
            delivery_status="processing",
            provenance={},
        )
        session.add(row)
        await session.flush()
        return row.id

    interrupted_id = await run_write_tx(session_factory, _add_interrupted)
    recovery = await recover_platform_state(session_factory)
    assert recovery["oversight_messages"] == 1
    assert recovery["oversight_messages_failed"] == 1

    async def _states(session):
        rows = list((await session.execute(select(OversightMessage))).scalars().all())
        return {
            row.id: (row.delivery_status, row.status_detail, row.content)
            for row in rows
        }

    states = await run_read_tx(session_factory, _states)
    assert states[interrupted_id] == (
        "failed",
        "interrupted_by_restart",
        "question interrupted by process loss",
    )
    assert states[delivered_operator_id][0] == "delivered"
    assert len(states) == 3
    again = await recover_platform_state(session_factory)
    assert again["oversight_messages"] == 0
    assert (await run_read_tx(session_factory, _states)) == states


def test_0007_upgrade_downgrade_existing_and_fresh_database(tmp_path: Path):
    db_file = tmp_path / "oversight-migration.db"
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    cfg = alembic_config(url)
    command.upgrade(cfg, "0006_assessment_skills")
    with sqlite3.connect(db_file) as conn:
        names = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "oversight_conversations" not in names
        conn.execute(
            "INSERT INTO engagements (id, name, status, retention_policy) "
            "VALUES ('existing-task', 'Existing task', 'draft', '{}')"
        )
        conn.commit()

    command.upgrade(cfg, "head")
    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0010_execution_readiness",
        )
        conn.execute(
            "INSERT INTO oversight_conversations (id, engagement_id, role, subject_id) "
            "VALUES ('conversation-1', 'existing-task', 'reporter', 'existing-task')"
        )
        conn.execute(
            "INSERT INTO oversight_messages "
            "(conversation_id, role, kind, content, delivery_status) "
            "VALUES ('conversation-1', 'user', 'operator_message', 'history survives', 'processing')"
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO oversight_conversations (id, engagement_id, role, subject_id) "
                "VALUES ('conversation-2', 'existing-task', 'reporter', 'existing-task')"
            )
        conn.rollback()
        assert conn.execute("SELECT count(*) FROM oversight_messages").fetchone() == (
            1,
        )
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    command.downgrade(cfg, "0006_assessment_skills")
    with sqlite3.connect(db_file) as conn:
        names = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert (
            "oversight_conversations" not in names and "oversight_messages" not in names
        )
        assert conn.execute(
            "SELECT name FROM engagements WHERE id='existing-task'"
        ).fetchone() == ("Existing task",)

    # Re-upgrade also covers a fresh 0007 schema after downgrade.
    command.upgrade(cfg, "head")
    with sqlite3.connect(db_file) as conn:
        indexes = {
            row[1]
            for row in conn.execute("PRAGMA index_list('oversight_conversations')")
        }
        assert "ix_oversight_conversations_engagement_updated" in indexes
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
