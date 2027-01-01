"""Participant routing and incarnation-bound durable worker directive tests."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from mendicant.api.errors import register_error_handlers
from mendicant.api.routers.chat import router as chat_router
from mendicant.api.routers.oversight import router
from mendicant.db.models import (
    ChatSession,
    Engagement,
    Intent,
    OversightConversation,
    OversightMessage,
    WorkerDirective,
    WorkerRuntime,
)
from mendicant.db.seed import recover_platform_state
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.directives import (
    DIRECTIVE_QUEUE_LIMIT,
    claim_worker_directive,
    expire_incarnation_directives,
    finish_worker_directive,
)
from mendicant.engine.worker import Worker
from mendicant.tools.gate import ToolGate

pytestmark = pytest.mark.asyncio


def _app(session_factory) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    register_error_handlers(app)
    app.state.session_factory = session_factory
    app.state.llm_pool = SimpleNamespace(complete=AsyncMock())
    return app


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _task(session_factory, status: str = "draft", *, runtime: bool = False):
    incarnation = str(uuid.uuid4())

    async def _tx(session):
        task = Engagement(name="Directive test", objective="Fixture only", status=status, concurrency=2)
        session.add(task)
        await session.flush()
        if runtime:
            session.add(
                WorkerRuntime(
                    engagement_id=task.id,
                    worker_id="w-1",
                    incarnation_id=incarnation,
                    status="idle",
                )
            )
        return task.id

    task_id = await run_write_tx(session_factory, _tx)
    return task_id, incarnation


async def _open(client: AsyncClient, task_id: str) -> dict:
    response = await client.post(
        f"/api/tasks/{task_id}/oversight/conversations",
        json={"role": "worker", "subject_id": "w-1"},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _send(
    client: AsyncClient,
    task_id: str,
    conversation_id: str,
    content: str,
    expected_mode: str | None = None,
):
    body = {"content": content}
    if expected_mode is not None:
        body["expected_mode"] = expected_mode
    return await client.post(
        f"/api/tasks/{task_id}/oversight/conversations/{conversation_id}/messages",
        json=body,
    )


async def _status(session_factory, task_id: str, status: str):
    async def _tx(session):
        task = await session.get(Engagement, task_id)
        task.status = status

    await run_write_tx(session_factory, _tx)


async def test_draft_guidance_is_recorded_without_starting_engine(session_factory):
    task_id, _ = await _task(session_factory)
    app = _app(session_factory)
    async with _client(app) as client:
        snapshot = (await client.get(f"/api/tasks/{task_id}/oversight")).json()
        workers = [a for a in snapshot["agents"] if a["role"] == "worker"]
        assert [(w["subject_id"], w["runtime"]["source"]) for w in workers] == [
            ("w-1", "configuration"),
            ("w-2", "configuration"),
        ]
        assert all(w["incarnation_id"] is None for w in workers)
        conversation = await _open(client, task_id)
        response = await _send(client, task_id, conversation["id"], "Remember this draft guidance")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["delivery_status"] == "recorded"
        assert body["directive"]["target_incarnation_id"] is None
        assert body["assistant_message"] is None
        assert body["operator_message"]["delivery_status"] == "recorded"
    app.state.llm_pool.complete.assert_not_awaited()

    async def _check(session):
        task = await session.get(Engagement, task_id)
        directive = await session.scalar(select(WorkerDirective))
        return task.status, task.started_at, directive.state, directive.target_incarnation_id

    assert await run_read_tx(session_factory, _check) == ("draft", None, "recorded", None)


async def test_paused_claim_is_blocked_and_concurrent_claim_is_exactly_once(session_factory):
    task_id, incarnation = await _task(session_factory, "running", runtime=True)
    async with _client(_app(session_factory)) as client:
        conversation = await _open(client, task_id)
        queued = await _send(client, task_id, conversation["id"], "Queued for this incarnation")
        assert queued.json()["delivery_status"] == "queued"
        assert queued.json()["directive"]["target_incarnation_id"] == incarnation

    await _status(session_factory, task_id, "paused")
    assert await claim_worker_directive(session_factory, task_id, "w-1", incarnation) is None
    await _status(session_factory, task_id, "running")
    claims = await asyncio.gather(
        *[claim_worker_directive(session_factory, task_id, "w-1", incarnation) for _ in range(8)]
    )
    assert sum(claim is not None for claim in claims) == 1
    claimed = next(claim for claim in claims if claim is not None)
    assert claimed["content"] == "Queued for this incarnation"
    assert claimed["incarnation_id"] == incarnation
    assert await claim_worker_directive(session_factory, task_id, "w-1", incarnation) is None

    assert await finish_worker_directive(
        session_factory,
        task_id,
        "w-1",
        incarnation,
        claimed["id"],
        outcome="completed",
        final_text="Directive acknowledged by the worker",
    )
    async with _client(_app(session_factory)) as client:
        history = (
            await client.get(f"/api/tasks/{task_id}/oversight/conversations/{conversation['id']}")
        ).json()
    assert history["messages"][0]["delivery_status"] == "answered"
    assert history["messages"][1]["kind"] == "worker_directive_response"
    assert history["messages"][1]["delivery_status"] == "answered"
    assert history["messages"][1]["provenance"]["directive_id"] == claimed["id"]
    assert history["messages"][1]["provenance"]["incarnation_id"] == incarnation


async def test_send_rejects_a_stale_expected_participant_mode(session_factory):
    task_id, incarnation = await _task(session_factory, "running", runtime=True)
    app = _app(session_factory)
    async with _client(app) as client:
        conversation = await _open(client, task_id)
        stale = await _send(
            client, task_id, conversation["id"], "Do not misroute this", "read_only"
        )
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "participant_mode_changed"
        assert stale.json()["error"]["details"] == {
            "expected_mode": "read_only",
            "actual_mode": "directive",
        }
        queued = await _send(
            client, task_id, conversation["id"], "Current directive", "directive"
        )
        assert queued.status_code == 200
        assert queued.json()["directive"]["target_incarnation_id"] == incarnation

    await _status(session_factory, task_id, "stopped")
    async with _client(app) as client:
        stopped = await _send(
            client, task_id, conversation["id"], "Stale live directive", "directive"
        )
        assert stopped.status_code == 409
        assert stopped.json()["error"]["details"]["actual_mode"] == "read_only"
    app.state.llm_pool.complete.assert_not_awaited()


async def test_replacement_and_restart_expire_old_work_without_replay(session_factory):
    task_id, _ = await _task(session_factory)
    async with _client(_app(session_factory)) as client:
        conversation = await _open(client, task_id)
        recorded = await _send(client, task_id, conversation["id"], "Unbound draft guidance")
        directive_id = recorded.json()["directive_id"]

    old_incarnation = str(uuid.uuid4())

    async def _start_old(session):
        task = await session.get(Engagement, task_id)
        task.status = "running"
        session.add(
            WorkerRuntime(
                engagement_id=task_id,
                worker_id="w-1",
                incarnation_id=old_incarnation,
                status="idle",
            )
        )

    await run_write_tx(session_factory, _start_old)
    async with _client(_app(session_factory)) as client:
        queued = await _send(client, task_id, conversation["id"], "Old live guidance")
        old_directive_id = queued.json()["directive_id"]

    new_incarnation = str(uuid.uuid4())
    assert await expire_incarnation_directives(
        session_factory, task_id, "w-1", new_incarnation, previous=True
    ) == 1

    async def _activate_replacement(session):
        runtime = await session.get(WorkerRuntime, (task_id, "w-1"))
        runtime.incarnation_id = new_incarnation

    await run_write_tx(session_factory, _activate_replacement)
    assert await claim_worker_directive(session_factory, task_id, "w-1", old_incarnation) is None
    claimed = await claim_worker_directive(session_factory, task_id, "w-1", new_incarnation)
    assert claimed is not None and claimed["id"] == directive_id

    recovery = await recover_platform_state(session_factory)
    assert recovery["worker_directives"] == 1
    assert recovery["worker_runtimes"] == 1
    again = await recover_platform_state(session_factory)
    assert again["worker_directives"] == 0
    assert again["worker_runtimes"] == 0

    async def _states(session):
        rows = list((await session.execute(select(WorkerDirective))).scalars().all())
        runtime = await session.get(WorkerRuntime, (task_id, "w-1"))
        return {row.id: row.state for row in rows}, runtime.status

    states, runtime_status = await run_read_tx(session_factory, _states)
    assert states == {directive_id: "expired", old_directive_id: "expired"}
    assert runtime_status == "disconnected"
    assert await claim_worker_directive(session_factory, task_id, "w-1", new_incarnation) is None


async def test_concurrent_sends_cannot_strand_directives_across_runtime_transitions(session_factory):
    task_id, old_incarnation = await _task(session_factory, "running", runtime=True)
    app = _app(session_factory)
    engine = SimpleNamespace(
        session_factory=session_factory,
        engagement_id=task_id,
        worker_states={},
    )
    worker = Worker(engine, "w-1")
    assert worker.incarnation_id != old_incarnation

    async with _client(app) as client:
        conversation = await _open(client, task_id)
        before = await _send(client, task_id, conversation["id"], "Queued before replacement")
        before_id = before.json()["directive_id"]

        responses = await asyncio.gather(
            *[
                _send(client, task_id, conversation["id"], f"Concurrent directive {index}")
                for index in range(6)
            ],
            worker._upsert_runtime(
                "idle",
                replace_incarnation=True,
                expire_previous_directives=True,
            ),
        )
        for response in responses[:-1]:
            assert response.status_code in {200, 409}
            if response.status_code == 409:
                assert response.json()["error"]["code"] == "participant_routing_changed"

        async def _replacement_states(session):
            runtime = await session.get(WorkerRuntime, (task_id, "w-1"))
            directives = list((await session.execute(select(WorkerDirective))).scalars().all())
            return runtime, directives

        runtime, directives = await run_read_tx(session_factory, _replacement_states)
        assert runtime.incarnation_id == worker.incarnation_id
        assert next(row for row in directives if row.id == before_id).state == "expired"
        assert all(
            row.state != "queued" or row.target_incarnation_id == worker.incarnation_id
            for row in directives
        ), [(row.id, row.state, row.target_incarnation_id) for row in directives]

        after = await _send(client, task_id, conversation["id"], "Queued after replacement")
        assert after.json()["directive"]["target_incarnation_id"] == worker.incarnation_id
        await worker._upsert_runtime("stopped", expire_current_directives=True)

        stale = await _send(
            client, task_id, conversation["id"], "Rejected after stop", "directive"
        )
        assert stale.status_code == 409
        assert stale.json()["error"]["details"]["actual_mode"] == "read_only"

    async def _stopped_states(session):
        runtime = await session.get(WorkerRuntime, (task_id, "w-1"))
        states = list((await session.execute(select(WorkerDirective.state))).scalars().all())
        message_states = list((await session.execute(select(OversightMessage.delivery_status))).scalars().all())
        return runtime.status, states, message_states

    runtime_status, states, message_states = await run_read_tx(session_factory, _stopped_states)
    assert runtime_status == "stopped"
    assert states and set(states) == {"expired"}
    assert set(message_states) == {"expired"}


async def test_tool_gate_runtime_write_cannot_overwrite_replacement_incarnation(session_factory):
    task_id, old_incarnation = await _task(session_factory, "running", runtime=True)
    new_incarnation = str(uuid.uuid4())

    async def _replace(session):
        runtime = await session.get(WorkerRuntime, (task_id, "w-1"))
        runtime.incarnation_id = new_incarnation
        runtime.status = "executing"

    await run_write_tx(session_factory, _replace)
    gate = ToolGate(session_factory, runtime=SimpleNamespace())
    await gate._upsert_worker_runtime(
        task_id, "w-1", "awaiting_approval", incarnation_id=old_incarnation
    )
    runtime = await run_read_tx(
        session_factory, lambda session: session.get(WorkerRuntime, (task_id, "w-1"))
    )
    assert runtime.incarnation_id == new_incarnation
    assert runtime.status == "executing"

    await gate._upsert_worker_runtime(
        task_id, "w-1", "idle", incarnation_id=new_incarnation
    )
    runtime = await run_read_tx(
        session_factory, lambda session: session.get(WorkerRuntime, (task_id, "w-1"))
    )
    assert runtime.incarnation_id == new_incarnation
    assert runtime.status == "idle"


async def test_worker_turn_injects_committed_directive_and_records_answer(session_factory):
    task_id, _ = await _task(session_factory, "running")

    async def _intent(session):
        intent = Intent(
            engagement_id=task_id,
            instruction="Complete the deterministic fixture intent",
            status="running",
            worker_id="w-1",
        )
        session.add(intent)
        await session.flush()
        return intent.id

    intent_id = await run_write_tx(session_factory, _intent)
    scope = SimpleNamespace(allowed_networks=[], allowed_domains=[], allowed_ports=None)
    engine = SimpleNamespace(
        session_factory=session_factory,
        engagement_id=task_id,
        worker_states={},
        stop_event=asyncio.Event(),
        run_cancel_event=asyncio.Event(),
        policy_center=SimpleNamespace(scope=scope),
        tool_runtime=SimpleNamespace(list_tool_defs=AsyncMock(return_value=[])),
        pool=object(),
        mode="guided",
        config={},
        notify_graph_change=lambda: None,
    )
    worker = Worker(engine, "w-1")
    await worker._upsert_runtime("idle", replace_incarnation=True)
    async with _client(_app(session_factory)) as client:
        conversation = await _open(client, task_id)
        queued = await _send(client, task_id, conversation["id"], "Prioritize the fixture evidence")
        assert queued.json()["delivery_status"] == "queued"

    class CapturingRunner:
        def __init__(self):
            self.kwargs = None

        async def run(self, **kwargs):
            self.kwargs = kwargs
            yield {"type": "turn_completed", "content": "Worker acknowledged the guidance"}

    runner = CapturingRunner()
    engine.turn_runner_factory = lambda *_args, **_kwargs: runner
    intent = await run_read_tx(session_factory, lambda session: session.get(Intent, intent_id))
    await worker._run_claimed_intent(intent)
    prompt = runner.kwargs["messages"][0]["content"]
    assert "Prioritize the fixture evidence" in prompt
    assert worker.incarnation_id in prompt
    assert queued.json()["directive_id"] in prompt
    engine.tool_runtime.list_tool_defs.assert_awaited_once()

    async def _completed(session):
        stored_intent = await session.get(Intent, intent_id)
        directive = await session.scalar(select(WorkerDirective))
        messages = list(
            (await session.execute(select(OversightMessage).order_by(OversightMessage.id))).scalars().all()
        )
        return stored_intent.status, directive.state, [(m.delivery_status, m.kind) for m in messages]

    assert await run_read_tx(session_factory, _completed) == (
        "completed",
        "answered",
        [("answered", "operator_message"), ("answered", "worker_directive_response")],
    )


async def test_runner_factory_failure_marks_claimed_directive_failed(session_factory):
    task_id, _ = await _task(session_factory, "running")

    async def _intent(session):
        session.add(
            Intent(
                id="intent-factory-failure",
                engagement_id=task_id,
                instruction="Complete the deterministic fixture intent",
                status="running",
                worker_id="w-1",
            )
        )

    await run_write_tx(session_factory, _intent)
    scope = SimpleNamespace(allowed_networks=[], allowed_domains=[], allowed_ports=None)
    engine = SimpleNamespace(
        session_factory=session_factory,
        engagement_id=task_id,
        worker_states={},
        stop_event=asyncio.Event(),
        run_cancel_event=asyncio.Event(),
        policy_center=SimpleNamespace(scope=scope),
        tool_runtime=SimpleNamespace(list_tool_defs=AsyncMock(return_value=[])),
        pool=object(),
        mode="guided",
        config={},
        notify_graph_change=lambda: None,
    )
    worker = Worker(engine, "w-1")
    await worker._upsert_runtime("idle", replace_incarnation=True)
    async with _client(_app(session_factory)) as client:
        conversation = await _open(client, task_id)
        queued = await _send(client, task_id, conversation["id"], "Guidance before factory failure")
        directive_id = queued.json()["directive_id"]

    def _broken_factory(*_args, **_kwargs):
        raise RuntimeError("factory failed")

    engine.turn_runner_factory = _broken_factory
    intent = await run_read_tx(
        session_factory, lambda session: session.get(Intent, "intent-factory-failure")
    )
    with pytest.raises(RuntimeError, match="factory failed"):
        await worker._run_claimed_intent(intent)

    async def _failed(session):
        directive = await session.get(WorkerDirective, directive_id)
        messages = list(
            (await session.execute(select(OversightMessage).order_by(OversightMessage.id)))
            .scalars()
            .all()
        )
        return directive.state, [(message.kind, message.delivery_status) for message in messages]

    assert await run_read_tx(session_factory, _failed) == (
        "failed",
        [("operator_message", "failed"), ("worker_directive_response", "failed")],
    )


async def test_directive_queue_is_bounded(session_factory):
    task_id, _ = await _task(session_factory, "running", runtime=True)
    async with _client(_app(session_factory)) as client:
        conversation = await _open(client, task_id)
        for index in range(DIRECTIVE_QUEUE_LIMIT):
            response = await _send(client, task_id, conversation["id"], f"Directive {index}")
            assert response.status_code == 200
        full = await _send(client, task_id, conversation["id"], "One directive too many")
        assert full.status_code == 409
        assert full.json()["error"]["code"] == "directive_queue_full"
    count = await run_read_tx(
        session_factory,
        lambda session: session.scalar(select(func.count()).select_from(WorkerDirective)),
    )
    assert count == DIRECTIVE_QUEUE_LIMIT


async def test_concurrent_sends_preserve_the_directive_queue_bound(session_factory):
    task_id, _ = await _task(session_factory, "running", runtime=True)
    async with _client(_app(session_factory)) as client:
        conversation = await _open(client, task_id)
        responses = await asyncio.gather(
            *[
                _send(client, task_id, conversation["id"], f"Concurrent bounded directive {index}")
                for index in range(DIRECTIVE_QUEUE_LIMIT + 5)
            ]
        )
    assert sum(response.status_code == 200 for response in responses) == DIRECTIVE_QUEUE_LIMIT
    assert all(
        response.status_code == 200
        or (
            response.status_code == 409
            and response.json()["error"]["code"] == "directive_queue_full"
        )
        for response in responses
    )
    count = await run_read_tx(
        session_factory,
        lambda session: session.scalar(select(func.count()).select_from(WorkerDirective)),
    )
    assert count == DIRECTIVE_QUEUE_LIMIT


async def test_conversation_history_pages_backwards_without_unbounded_response(session_factory):
    task_id, _ = await _task(session_factory)

    async def _seed_messages(session):
        conversation = await _open_conversation(session, task_id)
        for _ in range(55):
            session.add(
                OversightMessage(
                    conversation_id=conversation.id,
                    role="user",
                    kind="operator_message",
                    content="bounded history",
                    delivery_status="delivered",
                    provenance={},
                )
            )

    await run_write_tx(session_factory, _seed_messages)
    conversation_id = await run_read_tx(
        session_factory,
        lambda session: session.scalar(select(OversightConversation.id)), 
    )
    async with _client(_app(session_factory)) as client:
        latest = (
            await client.get(
                f"/api/tasks/{task_id}/oversight/conversations/{conversation_id}",
                params={"limit": 20},
            )
        ).json()
        assert len(latest["messages"]) == 20
        assert latest["has_more"] is True
        oldest_latest = latest["messages"][0]["id"]
        assert latest["next_before_id"] == oldest_latest
        older = (
            await client.get(
                f"/api/tasks/{task_id}/oversight/conversations/{conversation_id}",
                params={"limit": 20, "before_id": oldest_latest},
            )
        ).json()
        assert len(older["messages"]) == 20
        assert older["messages"][-1]["id"] < oldest_latest
        assert set(m["id"] for m in older["messages"]).isdisjoint(m["id"] for m in latest["messages"])


async def _open_conversation(session, task_id: str):
    conversation = OversightConversation(
        engagement_id=task_id, role="reporter", subject_id=task_id
    )
    session.add(conversation)
    await session.flush()
    return conversation


async def test_legacy_retest_chat_transcript_is_read_only_at_api_boundary(session_factory):
    task_id, _ = await _task(session_factory)
    session_id = str(uuid.uuid4())

    async def _seed_chat(session):
        session.add(
            ChatSession(
                id=session_id,
                engagement_id=task_id,
                kind="retest",
                participant_role="retester",
                participant_subject_id=str(uuid.uuid4()),
                participant_incarnation_id=str(uuid.uuid4()),
                title="Historical retest",
                mode="guided",
            )
        )

    await run_write_tx(session_factory, _seed_chat)
    app = FastAPI()
    app.include_router(chat_router)
    register_error_handlers(app)
    app.state.session_factory = session_factory
    async with _client(app) as client:
        response = await client.post(
            f"/api/chat/sessions/{session_id}/messages", json={"content": "must not route to main agent"}
        )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "participant_route_required"
