"""M1 chat manager non-blocking runs, SSE resume, cancel, tools, and crash recovery tests."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx
import pytest
import uvicorn
from sqlalchemy import func, select

from mendicant.api.app import create_app
from mendicant.api.routers import chat as chat_router
from mendicant.db.base import make_engine, session_factory as make_session_factory
from mendicant.db.models import (
    ActivityEvent,
    ChatMessage,
    ChatRun,
    Engagement,
    SteeringAction,
    ToolApproval,
    WorkerStep,
)
from mendicant.db.seed import ensure_setup_token, recover_platform_state
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.chat import ChatManager
from mendicant.engine.steering import SteeringEngine
from mendicant.tools.runtime import RealToolRuntime
from tests.m1_auth_helpers import (
    SSEBlockReader,
    STRONG_PASSWORD,
    TEST_SECRET_KEY,
    csrf_header,
    free_port,
    fresh_migrated_db,
)
from tests.support.mock_openai_server import MockLLMServer

REPO_ROOT = Path(__file__).resolve().parents[1]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def install_piece_stream(mock: MockLLMServer, pieces: int = 25) -> int:
    """Make MockLLMServer emit exactly ``pieces`` content SSE frames with NUL pacing.

    Base MockLLMServer packs raw ``__stream`` lists into one buffer (no NUL markers),
    so its per-part sleep does not apply to raw lists. Splitting content frames here
    preserves its real threaded HTTP server, responder, and per-part socket pacing.
    """
    count = pieces

    def custom_sse(data: dict, include_usage: bool, delay: float) -> bytes:
        model = data.get("model") or "mock-model"
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        content = msg.get("content") or ""
        lines: list[str] = []

        def emit(obj: dict) -> None:
            lines.append("data: " + json.dumps(obj) + "\n\n")

        base = {
            "id": data.get("id") or "chatcmpl-mock",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
        }
        if content:
            step = max(1, (len(content) + count - 1) // count)
            for start in range(0, len(content), step):
                emit(
                    {
                        **base,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": content[start : start + step]},
                                "finish_reason": None,
                            }
                        ],
                    }
                )
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            args_s = str(fn.get("arguments") or "{}")
            emit(
                {
                    **base,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": tc.get("id") or "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": fn.get("name") or "",
                                            "arguments": args_s,
                                        },
                                    }
                                ],
                            },
                            "finish_reason": None,
                        }
                    ],
                }
            )
        emit(
            {
                **base,
                "choices": [
                    {
                        "index": 0,
                        "delta": {},
                        "finish_reason": choice.get("finish_reason") or "stop",
                    }
                ],
            }
        )
        lines.append("data: [DONE]\n\n")
        return "\x00".join(lines).encode("utf-8")

    mock._openai_sse_bytes = custom_sse  # type: ignore[method-assign]
    return count


def slow_spec(text: str, delay_s: float = 0.1) -> dict[str, Any]:
    return {"content": text, "__delay_s": delay_s, "finish_reason": "stop"}


async def wait_until(
    predicate: Callable[[], Awaitable[Any] | Any],
    *,
    timeout: float = 10.0,
    interval: float = 0.05,
) -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        res = predicate()
        last = await res if inspect.isawaitable(res) else res
        if last:
            return last
        await asyncio.sleep(interval)
    return last


@dataclass
class ChatEnv:
    url: str
    sf: Any
    engine: Any
    mock: MockLLMServer
    app: Any
    client: httpx.AsyncClient
    profile_id: str
    base_url: str
    server: uvicorn.Server
    server_task: asyncio.Task

    async def post(self, path: str, **kwargs) -> httpx.Response:
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.update(csrf_header(self.client))
        return await self.client.post(path, headers=headers, **kwargs)

    async def patch(self, path: str, **kwargs) -> httpx.Response:
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.update(csrf_header(self.client))
        return await self.client.patch(path, headers=headers, **kwargs)

    async def delete(self, path: str, **kwargs) -> httpx.Response:
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.update(csrf_header(self.client))
        return await self.client.delete(path, headers=headers, **kwargs)

    async def new_session(self, **body: Any) -> dict[str, Any]:
        r = await self.post("/api/chat/sessions", json=body)
        assert r.status_code == 200, r.text
        return r.json()

    async def send_msg(self, sid: str, content: str, **extra: Any) -> httpx.Response:
        payload = {"content": content, **extra}
        return await self.post(f"/api/chat/sessions/{sid}/messages", json=payload)

    async def seed_task(
        self,
        *,
        scope: dict | None = None,
        config: dict | None = None,
        mode: str = "guided",
    ) -> str:
        eid = str(uuid.uuid4())

        async def _tx(session):
            eng = Engagement(
                id=eid,
                name=f"task-{eid[:8]}",
                status="draft",
                mode=mode,
                scope_json=scope or {"allowed_networks": ["127.0.0.1/32"]},
                config_json=config or {},
                policy_revision=1,
                state_version=1,
            )
            session.add(eng)
            await session.flush()

        await run_write_tx(self.sf, _tx)
        return eid

    async def run_rows(self, sid: str) -> list[dict[str, Any]]:
        async def _q(session):
            rows = list(
                (
                    await session.execute(
                        select(ChatRun)
                        .where(ChatRun.session_id == sid)
                        .order_by(ChatRun.created_at.asc())
                    )
                )
                .scalars()
                .all()
            )
            return [
                {
                    "id": r.id,
                    "status": r.status,
                    "error": r.error,
                    "started_at": r.started_at,
                    "finished_at": r.finished_at,
                }
                for r in rows
            ]

        return await run_read_tx(self.sf, _q)

    async def messages(self, sid: str) -> list[dict[str, Any]]:
        async def _q(session):
            rows = list(
                (
                    await session.execute(
                        select(ChatMessage)
                        .where(ChatMessage.session_id == sid)
                        .order_by(ChatMessage.id.asc())
                    )
                )
                .scalars()
                .all()
            )
            return [
                {
                    "id": r.id,
                    "role": r.role,
                    "content": r.content,
                    "run_id": r.run_id,
                    "payload": r.payload or {},
                }
                for r in rows
            ]

        return await run_read_tx(self.sf, _q)

    async def events(self, sid: str, kind: str | None = None) -> list[ActivityEvent]:
        async def _q(session):
            stmt = select(ActivityEvent).where(ActivityEvent.session_id == sid)
            if kind is not None:
                stmt = stmt.where(ActivityEvent.kind == kind)
            return list((await session.execute(stmt.order_by(ActivityEvent.id.asc()))).scalars().all())

        return await run_read_tx(self.sf, _q)

    async def close(self) -> None:
        await self.client.aclose()
        self.server.should_exit = True
        try:
            await asyncio.wait_for(self.server_task, timeout=8.0)
        except (TimeoutError, asyncio.CancelledError):
            self.server_task.cancel()
            await asyncio.gather(self.server_task, return_exceptions=True)
        if self.app.state and getattr(self.app.state, "chat_manager", None) is not None:
            await self.app.state.chat_manager.aclose()
        await self.engine.dispose()
        self.mock.stop()


async def make_chat_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    name: str,
    responder: Callable[[str, dict], dict | None] | None = None,
) -> ChatEnv:
    monkeypatch.setenv("MENDICANT_SECRET_KEY", TEST_SECRET_KEY)
    url = await fresh_migrated_db(tmp_path, f"{name}.db")
    engine = make_engine(url)
    sf = make_session_factory(engine)
    token_path = await ensure_setup_token(sf)
    token = token_path.read_text(encoding="utf-8").strip()

    mock = MockLLMServer()
    install_piece_stream(mock, pieces=25)
    if responder is not None:
        mock.responder = responder
    else:
        mock.responder = lambda proto, body: {
            "content": "MOCK_DEFAULT_REPLY",
            "finish_reason": "stop",
        }

    app = create_app(url, allow_local_executor=False)
    app.include_router(chat_router.router)
    port = free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    task = asyncio.create_task(server.serve(), name=f"test-uvicorn-{name}")
    base_url = f"http://127.0.0.1:{port}"
    for _ in range(200):
        if server.started:
            try:
                async with httpx.AsyncClient(timeout=1.0, trust_env=False) as probe:
                    r = await probe.get(f"{base_url}/api/health")
                    if r.status_code == 200:
                        break
            except Exception:
                pass
        await asyncio.sleep(0.05)
    else:
        server.should_exit = True
        await task
        raise AssertionError("uvicorn chat test server failed to start")

    client = httpx.AsyncClient(base_url=base_url, trust_env=False, timeout=20.0)
    setup = await client.post(
        "/api/setup", json={"token": token, "password": STRONG_PASSWORD}
    )
    assert setup.status_code == 200, setup.text
    prof = await client.post(
        "/api/llm-profiles",
        json={
            "name": f"prof-{name}",
            "model": "mock-model",
            "base_url": mock.base_url,
            "is_default": True,
            "max_concurrent": 16,
            "timeout_s": 30.0,
        },
        headers=csrf_header(client),
    )
    assert prof.status_code == 201, prof.text
    profile_id = prof.json()["id"]

    return ChatEnv(
        url=url,
        sf=sf,
        engine=engine,
        mock=mock,
        app=app,
        client=client,
        profile_id=profile_id,
        base_url=base_url,
        server=server,
        server_task=task,
    )


def test_public_interface_signatures_match_contract() -> None:
    cm_sig = inspect.signature(ChatManager.__init__)
    assert list(cm_sig.parameters) == [
        "self",
        "session_factory",
        "pool",
        "tool_runtime",
        "tool_gate",
        "mcp_manager",
        "task_waker",
        "data_dir",
    ]
    for name, params in (
        (
            "enqueue_message",
            [
                "self",
                "session_id",
                "content",
                "steer_mode",
                "steer_active_run",
                "image_artifact_ids",
            ],
        ),
        ("active_run_info", ["self", "session_id"]),
        ("cancel_run", ["self", "run_id"]),
        ("wake_session", ["self", "session_id"]),
        ("get_scope_dict", ["self", "session_id"]),
        ("set_cached_scope", ["self", "session_id", "scope_dict"]),
        ("forget_session", ["self", "session_id"]),
        ("aclose", ["self"]),
    ):
        method = getattr(ChatManager, name)
        assert inspect.iscoroutinefunction(method) or name == "set_cached_scope"
        assert list(inspect.signature(method).parameters) == params
    assert list(inspect.signature(SteeringEngine.__init__).parameters) == [
        "self",
        "session_factory",
        "chat_manager",
    ]
    assert list(inspect.signature(SteeringEngine.confirm).parameters) == [
        "self",
        "session_id",
        "action_id",
        "approve",
        "decided_by",
    ]
    assert SteeringEngine.classify("allow 10.1.2.0/24 in scope")["kind"] == "scope_change"


@pytest.mark.asyncio
async def test_session_crud_modes_validation_and_cursor_pagination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = await make_chat_env(tmp_path, monkeypatch, name="crud")
    try:
        tid = await env.seed_task()
        s_std = await env.new_session()
        assert s_std["kind"] == "standalone" and s_std["mode"] == "recon"
        assert s_std["archived"] is False and s_std["title"] == "New chat"

        s_task = await env.new_session(engagement_id=tid, title="Task chat")
        assert s_task["kind"] == "task" and s_task["mode"] == "guided"

        bad_auto = await env.post("/api/chat/sessions", json={"mode": "auto"})
        assert bad_auto.status_code == 400
        assert bad_auto.json()["error"]["code"] == "autonomy_ack_required"
        ok_auto = await env.post(
            "/api/chat/sessions",
            json={"mode": "auto", "autonomy_acknowledged": True},
        )
        assert ok_auto.status_code == 200 and ok_auto.json()["mode"] == "auto"

        p_no = await env.patch(
            f"/api/chat/sessions/{s_std['id']}", json={"mode": "auto"}
        )
        assert p_no.status_code == 400
        assert p_no.json()["error"]["code"] == "autonomy_ack_required"
        assert (await env.client.get(f"/api/chat/sessions/{s_std['id']}")).json()[
            "mode"
        ] == "recon"
        p_yes = await env.patch(
            f"/api/chat/sessions/{s_std['id']}",
            json={"mode": "auto", "autonomy_acknowledged": True},
        )
        assert p_yes.status_code == 200 and p_yes.json()["mode"] == "auto"

        for bad_body in ({"mode": "nope"}, {"title": ""}, {"title": "x" * 300}):
            r = await env.post("/api/chat/sessions", json=bad_body)
            assert r.status_code == 400, r.text
        assert (await env.post("/api/chat/sessions", json={"engagement_id": "missing-eid"})).status_code == 404
        for prof in ("does-not-exist",):
            r1 = await env.post("/api/chat/sessions", json={"llm_profile_id": prof})
            assert 400 <= r1.status_code < 500
            r2 = await env.patch(
                f"/api/chat/sessions/{s_task['id']}", json={"llm_profile_id": prof}
            )
            assert 400 <= r2.status_code < 500

        # Valid explicit profile binding accepted and clearable.
        r_bind = await env.patch(
            f"/api/chat/sessions/{s_task['id']}",
            json={"llm_profile_id": env.profile_id, "title": "Renamed"},
        )
        assert r_bind.status_code == 200 and r_bind.json()["llm_profile_id"] == env.profile_id

        # Cursor pagination over 7 messages newest first.
        sid = s_task["id"]

        async def _seed_msgs(session):
            for i in range(7):
                session.add(
                    ChatMessage(
                        session_id=sid,
                        role="user" if i % 2 == 0 else "assistant",
                        content=f"msg-{i}",
                        payload={},
                    )
                )
            await session.flush()

        await run_write_tx(env.sf, _seed_msgs)
        r_page1 = await env.client.get(f"/api/chat/sessions/{sid}/messages?limit=3")
        assert r_page1.status_code == 200
        b1 = r_page1.json()
        assert len(b1["items"]) == 3 and b1["items"] == b1["messages"]
        assert b1["has_more"] is True and b1["active_run"] is None
        contents1 = [m["content"] for m in b1["items"]]
        assert contents1 == ["msg-6", "msg-5", "msg-4"]
        before = b1["items"][-1]["id"]
        b2 = (
            await env.client.get(
                f"/api/chat/sessions/{sid}/messages?limit=3&before_id={before}"
            )
        ).json()
        assert [m["content"] for m in b2["items"]] == ["msg-3", "msg-2", "msg-1"]
        assert b2["has_more"] is True
        b3 = (
            await env.client.get(
                f"/api/chat/sessions/{sid}/messages?limit=3&before_id={b2['items'][-1]['id']}"
            )
        ).json()
        assert [m["content"] for m in b3["items"]] == ["msg-0"]
        assert b3["has_more"] is False

        # Archive filtering and engagement filter.
        assert (
            await env.patch(f"/api/chat/sessions/{s_std['id']}", json={"archived": True})
        ).status_code == 200
        listed = (await env.client.get("/api/chat/sessions?archived=false&limit=200")).json()
        listed_ids = [i["id"] for i in listed["items"]]
        assert s_std["id"] not in listed_ids and s_task["id"] in listed_ids
        arch = (await env.client.get("/api/chat/sessions?archived=true&limit=200")).json()
        assert any(i["id"] == s_std["id"] for i in arch["items"])
        std_only = (
            await env.client.get("/api/chat/sessions?engagement_id=standalone&limit=200")
        ).json()
        assert all(i["engagement_id"] is None for i in std_only["items"])
        assert all("active_run_id" in i for i in listed["items"])

        # Hard delete cleans child rows and app setting without FK errors.
        del_s = await env.new_session(title="Delete me")
        dsid = del_s["id"]

        async def _seed_del(session):
            session.add(ChatRun(id="r-del", session_id=dsid, status="completed"))
            session.add(WorkerStep(session_id=dsid, step_index=1, kind="assistant_note", metadata_json={}))
            session.add(SteeringAction(id="sa-del", session_id=dsid, status="cancelled", action_json={"kind": "hint", "text": "x"}))
            from mendicant.db.models import AppSetting
            session.add(AppSetting(key=f"chat_scope:{dsid}", value_json={"v": {"allowed_networks": ["10.0.0.0/24"]}}, is_secret=False))

        await run_write_tx(env.sf, _seed_del)
        dresp = await env.delete(f"/api/chat/sessions/{dsid}")
        assert dresp.status_code == 200 and dresp.json() == {"deleted": True, "id": dsid}
        assert (await env.client.get(f"/api/chat/sessions/{dsid}")).status_code == 404

        async def _check_gone(session):
            cm = await session.scalar(select(func.count(ChatMessage.id)).where(ChatMessage.session_id == dsid))
            cr = await session.scalar(select(func.count(ChatRun.id)).where(ChatRun.session_id == dsid))
            ws = await session.scalar(select(func.count(WorkerStep.id)).where(WorkerStep.session_id == dsid))
            assert (cm, cr, ws) == (0, 0, 0)

        await run_read_tx(env.sf, _check_gone)
        assert (await env.client.get("/api/chat/sessions/missing/active-run")).status_code == 404
    finally:
        await env.close()


@pytest.mark.asyncio
async def test_scenario_c_slow_stream_nonblocking_sse_resume_and_coalescing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_text = "".join(f"tok{i:02d} " for i in range(25))
    marker = "SCENARIO_C_SLOW_MARKER"

    def responder(protocol: str, body: dict) -> dict[str, Any]:
        joined = json.dumps(body.get("messages") or [])
        if marker in joined:
            return slow_spec(expected_text, delay_s=0.1)
        return {"content": "FAST_REPLY", "finish_reason": "stop"}

    env = await make_chat_env(tmp_path, monkeypatch, name="scen_c", responder=responder)
    sse1 = None
    sse2 = None
    try:
        sid = (await env.new_session())["id"]
        r_sse1 = await env.client.send(
            env.client.build_request("GET", f"/api/events?session_id={sid}"),
            stream=True,
        )
        sse1 = r_sse1
        assert r_sse1.status_code == 200
        assert "text/event-stream" in r_sse1.headers.get("content-type", "")
        reader1 = SSEBlockReader(r_sse1)
        events_seen: list[tuple[str, int | None, dict]] = []

        async def collect(reader: SSEBlockReader, sink: list, stop_after: int = 0):
            try:
                while True:
                    ev, eid, _, data = await reader.next_event_block(timeout=15.0)
                    sink.append((ev, eid, data))
                    if stop_after and len(sink) >= stop_after:
                        break
            except (asyncio.CancelledError, Exception):
                pass

        task1 = asyncio.create_task(collect(reader1, events_seen))

        t0 = time.monotonic()
        r_send = await env.send_msg(sid, f"{marker} begin analysis")
        wall = time.monotonic() - t0
        assert r_send.status_code == 202, r_send.text
        body = r_send.json()
        run_id = body["run_id"]
        msg_id = body["message_id"]
        assert isinstance(run_id, str) and run_id and isinstance(msg_id, int)
        assert wall < 0.6, f"POST /messages blocked for {wall:.3f}s"

        # Wait until deltas arrive in active-run partial text while still streaming.
        async def _has_partial():
            ar = await env.client.get(f"/api/chat/sessions/{sid}/active-run")
            j = ar.json()
            if j["active_run"] and j["partial_text"]:
                return j
            return None

        info_mid = await wait_until(_has_partial, timeout=6.0, interval=0.05)
        assert info_mid is not None, "partial_text never appeared during slow stream"
        assert info_mid["active_run"]["id"] == run_id
        assert info_mid["active_run"]["run_id"] == run_id
        assert info_mid["active_run"]["status"] in ("queued", "running")
        assert info_mid["run"] == info_mid["active_run"]
        assert len(info_mid["partial_text"]) < len(expected_text)

        await asyncio.sleep(0.25)
        info_mid2 = (await env.client.get(f"/api/chat/sessions/{sid}/active-run")).json()
        assert len(info_mid2["partial_text"]) >= len(info_mid["partial_text"])

        # Default second send -> 409 with zero new user message rows.
        msgs_before = await env.messages(sid)
        user_before = sum(1 for m in msgs_before if m["role"] == "user")
        r_conflict = await env.send_msg(sid, "should be rejected while active")
        assert r_conflict.status_code == 409
        err = r_conflict.json()["error"]
        assert err["code"] == "chat_run_active"
        assert err["details"]["active_run_id"] == run_id
        msgs_after = await env.messages(sid)
        assert sum(1 for m in msgs_after if m["role"] == "user") == user_before
        assert len(await env.run_rows(sid)) == 1

        # steer_active_run=True injects into active run queue without a second run.
        r_steer_act = await env.send_msg(
            sid, "extra operator note for current run", steer_active_run=True
        )
        assert r_steer_act.status_code == 202
        sb = r_steer_act.json()
        assert sb["run_id"] == run_id and sb["steered"] is True and sb["message_id"] != msg_id
        assert len(await env.run_rows(sid)) == 1

        # Close first SSE stream mid-run; page refresh / disconnect must not kill run.
        task1.cancel()
        await asyncio.gather(task1, return_exceptions=True)
        await sse1.aclose()
        sse1 = None
        assert (await env.client.get(f"/api/chat/sessions/{sid}/active-run")).json()[
            "active_run"
        ] is not None

        # Reconnect SSE with Last-Event-ID of run_started (or 1) and verify replay + live tail.
        run_started_evs = [e for e in events_seen if e[0] == "chat.run_started"]
        last_seen_id = run_started_evs[0][1] if run_started_evs and run_started_evs[0][1] else 1
        req2 = env.client.build_request(
            "GET",
            f"/api/events?session_id={sid}",
            headers={"Last-Event-ID": str(last_seen_id)},
        )
        r_sse2 = await env.client.send(req2, stream=True)
        sse2 = r_sse2
        assert r_sse2.status_code == 200
        reader2 = SSEBlockReader(r_sse2)
        events2: list[tuple[str, int | None, dict]] = []
        last_ev_id: list[int] = []

        async def collect2():
            try:
                while True:
                    ev, eid, _, data = await reader2.next_event_block(timeout=10.0)
                    if eid is not None:
                        last_ev_id.append(eid)
                    if data.get("kind") == ev or "payload" in data:
                        events2.append((data.get("kind") or ev, eid, data))
                    if any(
                        (d.get("kind") == "chat.run_completed")
                        for _, _, d in events2
                    ):
                        return
            except Exception:
                pass

        t2 = asyncio.create_task(collect2())
        await asyncio.wait_for(t2, timeout=10.0)
        await sse2.aclose()
        sse2 = None

        kinds2 = [k for k, _, _ in events2]
        assert "chat.delta_batch" in kinds2
        assert "chat.run_completed" in kinds2
        assert "chat.message_created" in kinds2
        # Monotonic SSE ids with no duplicates after Last-Event-ID cursor.
        sse_ids = [eid for _, eid, _ in events2 if eid is not None]
        assert sse_ids == sorted(set(sse_ids))
        assert min(sse_ids) > last_seen_id

        # Run completed cleanly and persisted exact full content.
        async def _completed():
            rows = await env.run_rows(sid)
            return rows[0]["status"] == "completed"

        assert await wait_until(_completed, timeout=5.0, interval=0.05)
        run_rows = await env.run_rows(sid)
        assert len(run_rows) == 1 and run_rows[0]["status"] == "completed"
        assert run_rows[0]["started_at"] is not None and run_rows[0]["finished_at"] is not None

        msgs_final = await env.messages(sid)
        assistants = [m for m in msgs_final if m["role"] == "assistant"]
        assert len(assistants) == 1
        final_content = assistants[0]["content"]
        # F7 honored steering continuation: model is called again for the drained steer,
        # so the canonical single assistant message spans both streamed turns.
        assert final_content == expected_text * 2

        deltas = await env.events(sid, "chat.delta_batch")
        deltas_for_run = [
            d for d in deltas if (d.payload or {}).get("run_id") == run_id
        ]
        deltas_for_run.sort(key=lambda d: d.id)
        assert len(deltas_for_run) >= 1
        joined = "".join((d.payload or {}).get("text_delta", "") for d in deltas_for_run)
        assert joined == final_content
        # 50 raw chunks total after F7 honored steering (2 turns x 25 chunks, 0.1s apart):
        # coalescing must still keep rows strictly below the raw chunk count.
        num_mock_chunks = 25
        assert len(deltas_for_run) < num_mock_chunks * 2

        run_ev_rows = await env.events(sid)
        msg_created_assistant = [
            e
            for e in run_ev_rows
            if e.kind == "chat.message_created"
            and (e.payload or {}).get("message_id") == assistants[0]["id"]
        ]
        completed_ev = [e for e in run_ev_rows if e.kind == "chat.run_completed"]
        assert len(msg_created_assistant) == 1 and len(completed_ev) == 1
        assert deltas_for_run[-1].id < msg_created_assistant[0].id < completed_ev[0].id

        # active-run returns None and empty buffers once finished.
        ar_end = (await env.client.get(f"/api/chat/sessions/{sid}/active-run")).json()
        assert ar_end["active_run"] is None and ar_end["run"] is None
        assert ar_end["partial_text"] == "" and ar_end["pending_approval_ids"] == []
        m_end = (await env.client.get(f"/api/chat/sessions/{sid}/messages")).json()
        assert m_end["active_run"] is None
    finally:
        for r in (sse1, sse2):
            if r is not None:
                await r.aclose()
        await env.close()


@pytest.mark.asyncio
async def test_parallel_8_sends_one_202_seven_409_and_index_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = "PARALLEL_SLOW"
    state = {"slow": True}

    def responder(protocol: str, body: dict) -> dict[str, Any]:
        if state["slow"]:
            return slow_spec("alpha beta gamma delta " * 6, delay_s=0.08)
        return {"content": "POST_CANCEL_REPLY", "finish_reason": "stop"}

    env = await make_chat_env(tmp_path, monkeypatch, name="par8", responder=responder)
    try:
        sid = (await env.new_session())["id"]

        async def one(i: int):
            h = csrf_header(env.client)
            return await env.client.post(
                f"/api/chat/sessions/{sid}/messages",
                json={"content": f"{marker} parallel {i}"},
                headers=h,
            )

        responses = await asyncio.gather(*(one(i) for i in range(8)))
        codes = [r.status_code for r in responses]
        assert codes.count(202) == 1, codes
        assert codes.count(409) == 7, codes
        win = next(r for r in responses if r.status_code == 202).json()
        rid = win["run_id"]
        for r in responses:
            if r.status_code == 409:
                body = r.json()
                assert body["error"]["code"] == "chat_run_active"
                assert body["error"]["details"]["active_run_id"] == rid

        runs = await env.run_rows(sid)
        assert len(runs) == 1
        msgs = await env.messages(sid)
        assert sum(1 for m in msgs if m["role"] == "user") == 1

        # Deleting an active session is refused with 409 chat_run_active.
        del_r = await env.delete(f"/api/chat/sessions/{sid}")
        assert del_r.status_code == 409 and del_r.json()["error"]["code"] == "chat_run_active"

        state["slow"] = False
        c1 = await env.post(f"/api/chat/runs/{rid}/cancel")
        assert c1.status_code == 200 and c1.json()["status"] == "cancelled"

        r_next = await env.send_msg(sid, "accepted after cancel")
        assert r_next.status_code == 202

        async def _done():
            rows = await env.run_rows(sid)
            return len(rows) == 2 and rows[-1]["status"] == "completed"

        assert await wait_until(_done, timeout=8.0, interval=0.05)
    finally:
        await env.close()


@pytest.mark.asyncio
async def test_cancel_running_partial_queued_idempotent_and_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow_text = " ".join(f"segment{i}" for i in range(40))
    env = await make_chat_env(
        tmp_path,
        monkeypatch,
        name="cancel",
        responder=lambda p, b: slow_spec(slow_text, delay_s=0.1),
    )
    try:
        sid = (await env.new_session())["id"]
        r = await env.send_msg(sid, "start slow turn to cancel")
        assert r.status_code == 202
        rid = r.json()["run_id"]

        async def _streaming():
            info = (await env.client.get(f"/api/chat/sessions/{sid}/active-run")).json()
            return info if info["active_run"] and info["partial_text"] else None

        mid = await wait_until(_streaming, timeout=6.0, interval=0.05)
        assert mid is not None

        # Empty POST body (no JSON) must work with HTTP 200, not 422.
        t0 = time.monotonic()
        rc = await env.client.post(
            f"/api/chat/runs/{rid}/cancel", headers=csrf_header(env.client)
        )
        cancel_dt = time.monotonic() - t0
        assert rc.status_code == 200, rc.text
        assert rc.json() == {"run_id": rid, "status": "cancelled"}
        assert cancel_dt < 3.0

        rows = await env.run_rows(sid)
        assert rows[0]["status"] == "cancelled" and rows[0]["finished_at"] is not None
        cancel_evs = await env.events(sid, "chat.run_cancelled")
        assert len(cancel_evs) == 1
        assert cancel_evs[0].payload["run_id"] == rid

        # Partial assistant text persisted and matches all flushed deltas.
        msgs = await env.messages(sid)
        parts = [m for m in msgs if m["role"] == "assistant"]
        assert len(parts) == 1 and parts[0]["payload"].get("partial") is True
        deltas = await env.events(sid, "chat.delta_batch")
        joined = "".join(d.payload["text_delta"] for d in deltas)
        assert joined == parts[0]["content"] and len(joined) > 0

        # Second cancel idempotent 200; unknown run 404.
        rc2 = await env.post(f"/api/chat/runs/{rid}/cancel", json={})
        assert rc2.status_code == 200 and rc2.json()["status"] == "cancelled"
        rc404 = await env.post("/api/chat/runs/nonexistent-run/cancel")
        assert rc404.status_code == 404
        assert rc404.json()["error"]["code"] == "chat_run_not_found"

        # Cancel a queued row directly without loop pickup.
        sid2 = (await env.new_session())["id"]

        async def _seed_q(session):
            session.add(
                ChatRun(
                    id="queued-cancel-run",
                    session_id=sid2,
                    status="queued",
                    created_at=utcnow(),
                )
            )

        await run_write_tx(env.sf, _seed_q)
        rq = await env.post("/api/chat/runs/queued-cancel-run/cancel")
        assert rq.status_code == 200 and rq.json()["status"] == "cancelled"
        assert (await env.run_rows(sid2))[0]["status"] == "cancelled"
        assert (await env.send_msg(sid2, "after queued cancel")).status_code == 202
    finally:
        await env.close()


SUBPROCESS_FACTORY = r"""
import asyncio, sys, uvicorn
from mendicant.api.app import create_app
from mendicant.api.routers import chat as chat_router
from mendicant.db.base import make_engine, session_factory
from mendicant.db.seed import recover_platform_state

url, port = sys.argv[1], int(sys.argv[2])

async def main():
    eng = make_engine(url)
    try:
        await recover_platform_state(session_factory(eng))
    finally:
        await eng.dispose()
    app = create_app(url, allow_local_executor=False)
    app.include_router(chat_router.router)
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(cfg)
    await server.serve()

asyncio.run(main())
"""


async def _wait_subprocess_ready(proc: asyncio.subprocess.Process, port: int) -> str:
    base = f"http://127.0.0.1:{port}"
    async with httpx.AsyncClient(base_url=base, timeout=2.0, trust_env=False) as probe:
        for _ in range(200):
            if proc.returncode is not None:
                raise AssertionError(f"subprocess exited early rc={proc.returncode}")
            try:
                r = await probe.get("/api/ready")
                if r.status_code == 200 and r.json().get("ready") is True:
                    return base
            except Exception:
                pass
            await asyncio.sleep(0.05)
    raise AssertionError("subprocess server did not become ready")


@pytest.mark.asyncio
async def test_crash_recovery_unit_and_real_sigkill_subprocess_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = "CRASH_SLOW_STREAM_MARKER"
    expected = "z" * 200 + " end"
    recovered_reply = "RECOVERED_OK_REPLY"

    def responder(protocol: str, body: dict) -> dict[str, Any]:
        msgs = body.get("messages") or []
        # Only the very first user prompt carries the crash marker; history of later
        # runs in same session would also contain it, so use a separate session or
        # match exact marker token on the last user message.
        last_user = ""
        for m in reversed(msgs):
            if m.get("role") == "user":
                last_user = str(m.get("content") or "")
                break
        if last_user.startswith(marker):
            return slow_spec(expected, delay_s=0.12)
        return {"content": recovered_reply, "finish_reason": "stop"}

    env = await make_chat_env(tmp_path, monkeypatch, name="crash", responder=responder)
    procs: list[asyncio.subprocess.Process] = []
    try:
        # Part A: SQL running row -> recover_platform_state -> immediate 202.
        sid_a = (await env.new_session())["id"]

        async def _seed_running(session):
            session.add(
                ChatRun(id="orphan-running-a", session_id=sid_a, status="running", created_at=utcnow())
            )
            session.add(
                SteeringAction(
                    id="sa-survive",
                    session_id=sid_a,
                    status="pending",
                    action_json={"kind": "hint", "text": "survives recovery"},
                )
            )

        await run_write_tx(env.sf, _seed_running)
        blocked = await env.send_msg(sid_a, "blocked by active row")
        assert blocked.status_code == 409
        rec = await recover_platform_state(env.sf)
        assert rec["chat_runs_interrupted"] >= 1
        assert (await env.run_rows(sid_a))[0]["status"] == "interrupted"
        r_a = await env.send_msg(sid_a, "fresh after recovery A")
        assert r_a.status_code == 202

        async def _a_done():
            rows = await env.run_rows(sid_a)
            return len(rows) >= 2 and all(r["status"] != "queued" and r["status"] != "running" for r in rows)

        assert await wait_until(_a_done, timeout=8.0)

        # Part B: real SIGKILL Uvicorn subprocess mid-stream, restart same DB.
        sid_b = (await env.new_session())["id"]
        cookies = dict(env.client.cookies)
        env_dict = dict(os.environ)
        env_dict["MENDICANT_SECRET_KEY"] = TEST_SECRET_KEY
        env_dict["PYTHONPATH"] = str(REPO_ROOT) + (
            os.pathsep + env_dict["PYTHONPATH"] if env_dict.get("PYTHONPATH") else ""
        )

        async def _start_sub() -> str:
            port = free_port()
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                SUBPROCESS_FACTORY,
                env.url,
                str(port),
                env=env_dict,
                cwd=str(REPO_ROOT),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            procs.append(proc)
            return await _wait_subprocess_ready(proc, port)

        base1 = await _start_sub()
        async with httpx.AsyncClient(base_url=base1, cookies=cookies, timeout=15.0, trust_env=False) as c1:
            r1 = await c1.post(
                f"/api/chat/sessions/{sid_b}/messages",
                json={"content": f"{marker} start"},
                headers=csrf_header(c1),
            )
            assert r1.status_code == 202, r1.text
            rid_b = r1.json()["run_id"]

            async def _in_stream():
                j = (await c1.get(f"/api/chat/sessions/{sid_b}/active-run")).json()
                if j["active_run"] and j["partial_text"]:
                    return j
                return None

            assert await wait_until(_in_stream, timeout=8.0, interval=0.05) is not None

        # Hard SIGKILL process group leader (uvicorn single process).
        procs[0].kill()
        await procs[0].wait()

        base2 = await _start_sub()
        rows_b = await env.run_rows(sid_b)
        assert rows_b[0]["id"] == rid_b and rows_b[0]["status"] == "interrupted"

        async with httpx.AsyncClient(base_url=base2, cookies=cookies, timeout=15.0, trust_env=False) as c2:
            t0 = time.monotonic()
            r2 = await c2.post(
                f"/api/chat/sessions/{sid_b}/messages",
                json={"content": "normal message after SIGKILL restart"},
                headers=csrf_header(c2),
            )
            assert r2.status_code == 202, r2.text
            assert time.monotonic() - t0 < 0.6

            # Pending steering card survived crash and can be confirmed via HTTP.
            async def _sa_pending():
                sa = await run_read_tx(
                    env.sf, lambda s: s.get(SteeringAction, "sa-survive")
                )
                return sa is not None and sa.status == "pending"

            assert await _sa_pending()
            conf = await c2.post(
                f"/api/chat/sessions/{sid_b}/steering/confirm",
                json={"action_id": "sa-survive", "confirm": True},
                headers=csrf_header(c2),
            )
            assert conf.status_code == 404
            conf_ok = await c2.post(
                f"/api/chat/sessions/{sid_a}/steering/confirm",
                json={"action_id": "sa-survive", "confirm": True},
                headers=csrf_header(c2),
            )
            assert conf_ok.status_code == 200 and conf_ok.json()["status"] == "applied"

            async def _b_assistant():
                resp = await c2.get(f"/api/chat/sessions/{sid_b}/messages?limit=50")
                items = resp.json()["items"]
                return next(
                    (
                        m
                        for m in items
                        if m["role"] == "assistant" and m["content"] == recovered_reply
                    ),
                    None,
                )

            assert await wait_until(_b_assistant, timeout=10.0, interval=0.1) is not None
    finally:
        for proc in procs:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
        await env.close()


@pytest.mark.asyncio
async def test_chat_tools_allowlist_real_bash_and_hitl_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def responder(protocol: str, body: dict) -> dict[str, Any]:
        msgs = body.get("messages") or []
        last = msgs[-1] if msgs else {}
        has_tool_reply = any(m.get("role") == "tool" for m in msgs)
        if has_tool_reply:
            tool_text = str(last.get("content") or "")
            return {"content": f"Final summary saw {tool_text[:80]}", "finish_reason": "stop"}
        last_user = ""
        for m in reversed(msgs):
            if m.get("role") == "user":
                last_user = str(m.get("content") or "")
                break
        if "RUN_BASH_ECHO" in last_user:
            return {
                "tool_calls": [
                    {
                        "name": "bash",
                        "arguments": {"command": "printf CHAT_BASH_STDOUT_OK"},
                    }
                ],
                "finish_reason": "tool_calls",
            }
        if "RUN_BASH_HITL" in last_user:
            return {
                "tool_calls": [
                    {
                        "name": "bash",
                        "arguments": {"command": "printf CHAT_HITL_BASH_OK"},
                    }
                ],
                "finish_reason": "tool_calls",
            }
        return {"content": "NO_TOOL_NEEDED", "finish_reason": "stop"}

    env = await make_chat_env(tmp_path, monkeypatch, name="tools", responder=responder)
    try:
        # Trigger lazy default ChatManager and verify safe local executor default False.
        sid_std = (await env.new_session())["id"]
        ar_probe = await env.client.get(f"/api/chat/sessions/{sid_std}/active-run")
        assert ar_probe.status_code == 200
        default_cm = env.app.state.chat_manager
        assert default_cm.tool_runtime.allow_local_executor is False

        # Now inject explicit local-executor ChatManager for bash execution tests.
        await default_cm.aclose()
        local_rt = RealToolRuntime(env.sf, allow_local_executor=True)
        cm = ChatManager(
            env.sf,
            pool=env.app.state.llm_pool,
            tool_runtime=local_rt,
        )
        env.app.state.chat_manager = cm
        r0 = await env.send_msg(sid_std, "RUN_BASH_ECHO please")
        assert r0.status_code == 202

        async def _std_done():
            rows = await env.run_rows(sid_std)
            return rows and rows[0]["status"] in ("completed", "failed") and rows[0] or None

        run_done = await wait_until(_std_done, timeout=15.0, interval=0.1)
        assert run_done and run_done["status"] == "completed", run_done
        first_tools = env.mock.requests[0]["body"].get("tools") or []
        tool_names = [t["function"]["name"] for t in first_tools]
        assert len(tool_names) <= 15
        assert "upsert_asset" in tool_names and "propose_finding" in tool_names and "search_worker_traces" in tool_names
        assert "record_fact" not in tool_names and "get_worker_trace" not in tool_names
        assert len(tool_names) == len(set(tool_names))

        # Bash output returned to model on second call and WorkerSteps tagged with session_id.
        assert len(env.mock.requests) >= 2
        tool_msgs = [
            m for m in env.mock.requests[1]["body"]["messages"] if m.get("role") == "tool"
        ]
        assert any("CHAT_BASH_STDOUT_OK" in str(m.get("content")) for m in tool_msgs)
        steps = await run_read_tx(
            env.sf,
            lambda s: s.execute(
                select(WorkerStep).where(WorkerStep.session_id == sid_std)
            ),
        )
        assert steps.scalars().first() is not None
        tool_fin = await env.events(sid_std, "tool.finished")
        assert any((e.payload or {}).get("tool_name") == "bash" for e in tool_fin)
        msgs_std = await env.messages(sid_std)
        assert any(m["role"] == "assistant" and "CHAT_BASH_STDOUT_OK" in (m["content"] or "") for m in msgs_std)

        # Task session with always_ask_categories on active_recon triggers real HITL approval.
        tid = await env.seed_task(config={"always_ask_categories": ["active_recon"]})
        sid_task = (await env.new_session(engagement_id=tid))["id"]
        r_t = await env.send_msg(sid_task, "RUN_BASH_HITL please")
        assert r_t.status_code == 202
        rt_id = r_t.json()["run_id"]

        async def _approval_pending():
            j = (await env.client.get(f"/api/chat/sessions/{sid_task}/active-run")).json()
            if j["active_run"] and j["pending_approval_ids"]:
                return j
            return None

        pending_info = await wait_until(_approval_pending, timeout=10.0, interval=0.05)
        assert pending_info is not None
        assert pending_info["active_run"]["id"] == rt_id
        aid = pending_info["pending_approval_ids"][0]

        # Task tool schemas include record_fact and get_worker_trace within cap 15.
        task_tools_found = any(
            "record_fact" in names and "get_worker_trace" in names and len(names) <= 15
            for req in env.mock.requests
            for names in [[t["function"]["name"] for t in (req["body"].get("tools") or [])]]
        )
        assert task_tools_found

        ap = await env.post(f"/api/approvals/{aid}/approve", json={})
        assert ap.status_code == 200, ap.text

        async def _task_done():
            rows = await env.run_rows(sid_task)
            return rows and rows[0]["status"] == "completed" and rows[0] or None

        assert await wait_until(_task_done, timeout=15.0, interval=0.1)
        task_msgs = await env.messages(sid_task)
        assert any(
            m["role"] == "assistant" and "CHAT_HITL_BASH_OK" in (m["content"] or "")
            for m in task_msgs
        )
        ap_rows = await run_read_tx(
            env.sf, lambda s: s.get(ToolApproval, aid)
        )
        assert ap_rows.status == "approved"
    finally:
        await env.close()
