"""L5 Scenario C hard-gate E2E: non-blocking refresh-safe chat with SSE resume.

Real ``mendicant serve`` subprocess + real MockLLMServer streaming SSE chunks over
~3s. Posts a chat message (202 immediate), confirms concurrent message gets 409
``chat_run_active``, disconnects the live SSE HTTP stream mid-run (simulating page
refresh), reconnects with ``Last-Event-ID`` header, and proves exact delta/event
replay with zero loss or duplication plus complete non-partial assistant SQL row.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path

import httpx
import pytest

from tests.lab.serve_harness import RunningServeProcess, SSECollector, poll_until
from tests.m1_auth_helpers import SSEBlockReader, free_port
from tests.support.mock_openai_server import MockLLMServer

TEST_API_KEY = "sk-mock-l5-chat-key-1234567890SECRET"
FULL_TEXT = (
    "REFRESH_SAFE_CHAT_VERDICT: authorized scope retained, session resume cursor verified, "
    "and the complete assistant narrative survives a mid-stream browser refresh without losing "
    "or duplicating a single token across the reconnect boundary."
)


def _chat_responder(protocol: str, body: dict) -> dict:
    assert protocol == "openai"
    return {"content": FULL_TEXT, "finish_reason": "stop", "__delay_s": 0.6}


def _ro_one(db_file: Path, sql: str, params: tuple = ()):
    con = sqlite3.connect(f"file:{db_file.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        return con.execute(sql, params).fetchone()
    finally:
        con.close()


def _session_deltas(events: list[dict]) -> str:
    return "".join(
        str(e["data"].get("payload", {}).get("text_delta") or "")
        for e in events
        if e.get("event") == "chat.delta_batch"
    )


@pytest.mark.asyncio
async def test_l5_scenario_c_chat_nonblocking_refresh_resume_and_409(tmp_path: Path) -> None:
    mock = MockLLMServer()
    mock.responder = _chat_responder
    srv = RunningServeProcess(tmp_path / "scenario_c.db", free_port(), dev_local_executor=True)
    await srv.start()
    admin = None
    sse1 = None
    sse2_client = None
    sse2_resp = None
    sse2_task = None
    try:
        admin, _pw = await srv.setup_admin()
        prof = await admin.post(
            "/api/llm-profiles",
            json={
                "name": "L5 slow stream profile",
                "provider": "custom",
                "provider_type": "openai_compatible",
                "protocol": "openai",
                "model": "model-slow-stream",
                "base_url": mock.base_url,
                "api_key": TEST_API_KEY,
                "max_tokens": 1024,
                "context_window_k": 32,
                "timeout_s": 30.0,
                "enabled": True,
            },
        )
        assert prof.status_code in (200, 201), prof.text
        profile_id = prof.json()["id"]

        cs = await admin.post(
            "/api/chat/sessions",
            json={"title": "Scenario C refresh chat", "mode": "guided", "llm_profile_id": profile_id},
        )
        assert cs.status_code == 200, cs.text
        sid = cs.json()["id"]

        # Live-only SSE tail before sending (no cursor supplied -> starts at current MAX(id)).
        sess_cookie = admin.cookies.get("mendicant_session")
        assert sess_cookie
        sse1 = SSECollector(srv.base_url, sess_cookie, query=f"session_id={sid}")
        await sse1.start()
        await asyncio.sleep(0.2)

        t0 = time.monotonic()
        post_r = await admin.post(
            f"/api/chat/sessions/{sid}/messages",
            json={"content": "Please stream the full scenario C analysis slowly."},
        )
        post_elapsed = time.monotonic() - t0
        assert post_r.status_code == 202, post_r.text
        assert post_elapsed < 1.5, f"POST must return 202 non-blocking, took {post_elapsed:.2f}s"
        run_id = post_r.json()["run_id"]
        assert run_id

        # Concurrent message to same session while active run -> 409 chat_run_active.
        conc = await admin.post(
            f"/api/chat/sessions/{sid}/messages",
            json={"content": "A concurrent second prompt that must conflict."},
        )
        assert conc.status_code == 409, conc.text
        assert conc.json()["error"]["code"] == "chat_run_active"

        # Wait until several streamed chunks have arrived (mid-stream, before completion).
        async def _mid_stream():
            done = [e for e in sse1.events if e["event"] == "chat.run_completed"]
            deltas = _session_deltas(sse1.events)
            if done or not deltas:
                return None
            return deltas if len(deltas) >= 25 and len(deltas) < len(FULL_TEXT) else None

        partial_seen = await poll_until(_mid_stream, timeout_s=10.0, interval_s=0.05, description="mid-stream delta batches")
        cursor = max(int(e["id"]) for e in sse1.events if isinstance(e.get("id"), int))

        # Refresh check: messages endpoint exposes active run and accumulated partial text.
        refresh_mid = await admin.get(f"/api/chat/sessions/{sid}/messages")
        assert refresh_mid.status_code == 200
        active_info = refresh_mid.json()["active_run"]
        assert active_info is not None and active_info.get("status") in ("running", "queued")
        assert len(refresh_mid.json().get("active_run", {}).get("partial_text") or "") >= 1

        # Close live HTTP SSE stream (page refresh disconnect).
        await sse1.close()
        sse1 = None

        # Reconnect with Last-Event-ID header and collect replayed + live events to completion.
        sse2_client = httpx.AsyncClient(
            cookies={"mendicant_session": sess_cookie},
            timeout=httpx.Timeout(15.0, read=30.0),
        )
        req = sse2_client.build_request(
            "GET",
            f"{srv.base_url}/api/events?session_id={sid}",
            headers={"Last-Event-ID": str(cursor)},
        )
        sse2_resp = await sse2_client.send(req, stream=True)
        assert sse2_resp.status_code == 200
        reader = SSEBlockReader(sse2_resp)
        reconnected: list[dict] = []
        stop_reading = asyncio.Event()

        async def _pump():
            while not stop_reading.is_set():
                ev_name, ev_id, _raw, data = await reader.next_event_block(timeout=20.0)
                reconnected.append({"id": ev_id, "event": ev_name, "data": data})
                if ev_name == "chat.run_completed":
                    stop_reading.set()
                    return

        sse2_task = asyncio.create_task(_pump())
        await asyncio.wait_for(sse2_task, timeout=15.0)

        ids = [e["id"] for e in reconnected if isinstance(e.get("id"), int)]
        assert ids, f"no replayed events received after cursor {cursor}"
        assert all(i > cursor for i in ids), f"replayed event <= Last-Event-ID {cursor}: {ids}"
        assert ids == sorted(set(ids)), f"replayed IDs must be strictly ascending without duplicates: {ids}"
        kinds = [e["event"] for e in reconnected]
        assert "chat.run_completed" in kinds, f"missing chat.run_completed in {kinds}"
        assert any(
            e["event"] == "chat.message_created" and e["data"]["payload"].get("role") == "assistant"
            for e in reconnected
        ), f"missing assistant chat.message_created in {kinds}"

        # Exact token accounting across disconnect + Last-Event-ID replay.
        after_text = _session_deltas(reconnected)
        assert partial_seen + after_text == FULL_TEXT, (
            f"token mismatch across reconnect: {len(partial_seen)} + {len(after_text)} != {len(FULL_TEXT)}"
        )

        # Full assistant message persisted non-partially in SQL and chat run completed.
        row = _ro_one(
            srv.db_file,
            "SELECT content, json_extract(payload, '$.partial') FROM chat_messages "
            "WHERE session_id = ? AND role = 'assistant' ORDER BY id DESC LIMIT 1",
            (sid,),
        )
        assert row is not None and row[0] == FULL_TEXT and int(row[1]) == 0
        run_row = _ro_one(srv.db_file, "SELECT status, session_id FROM chat_runs WHERE id = ?", (run_id,))
        assert run_row == ("completed", sid)

        # Mock streamed over ~3s in multiple real HTTP SSE chunks.
        with mock.lock:
            cts = list(mock.chunk_times)
        assert len(cts) >= 5, f"expected multiple streamed chunks, got {len(cts)}"
        span = max(cts) - min(cts)
        assert span >= 2.4, f"expected ~3s slow stream span, observed {span:.2f}s over {len(cts)} chunks"

        # API messages listing returns the full assistant message for post-refresh reload.
        msgs = await admin.get(f"/api/chat/sessions/{sid}/messages")
        assert msgs.json()["active_run"] is None
        assistant_msgs = [m for m in msgs.json()["items"] if m["role"] == "assistant"]
        assert assistant_msgs and assistant_msgs[0]["content"] == FULL_TEXT
    finally:
        if sse1 is not None:
            await sse1.close()
        if sse2_task is not None and not sse2_task.done():
            sse2_task.cancel()
        if sse2_resp is not None:
            await sse2_resp.aclose()
        if sse2_client is not None:
            await sse2_client.aclose()
        if admin is not None:
            await admin.aclose()
        await srv.stop()
        mock.stop()
