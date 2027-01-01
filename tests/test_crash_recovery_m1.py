"""M1 crash recovery hard gate: real SIGKILL of `mendicant serve` mid-work and restart.

Verifies running intents, tasks and chat runs become `interrupted` (never `queued`),
zero automatic replay of prior external side effects or LLM worker loops, pending
steering cards survive restart and remain confirmable, partial unique chat-run
index releases for new messages, and manual requeue-as-new creates a new row.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from tests.lab.serve_harness import AuthedClient, RunningServeProcess, poll_until
from tests.lab.vuln_lab import VulnerableLab
from tests.m1_auth_helpers import free_port
from tests.support.mock_openai_server import MockLLMServer


def _scalar(db_file: Path, sql: str, params: tuple = ()):
    con = sqlite3.connect(f"file:{db_file.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        row = con.execute(sql, params).fetchone()
        return row[0] if row else None
    finally:
        con.close()


def _make_crash_responder(lab_base_url: str):
    def responder(protocol: str, body: dict) -> dict | None:
        model = str(body.get("model") or "")
        messages = body.get("messages") or []
        if model == "model-crash-d":
            return {
                "content": '{"goals": [{"title": "Single crash probe goal", "description": "crash gate", "completion_criteria": ["probe done"], "priority": 5, "subgoals": []}]}',
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
            }
        if model == "model-crash-p":
            # Planner: emit single intent once, never prove goal and never emit again.
            import json

            raw = next((m.get("content") for m in reversed(messages) if m.get("role") == "user"), "{}")
            try:
                ctx = json.loads(raw)
            except Exception:
                ctx = {}
            goals = ctx.get("goals") or []
            gid = goals[0]["id"] if goals else None
            if int(ctx.get("intents_total_count") or 0) == 0 and gid:
                return {
                    "content": json.dumps(
                        {
                            "think_summary": "Emit one crash probe intent",
                            "plan_updates": [],
                            "emit_intents": [
                                {
                                    "instruction": f"Perform one-time crash side effect probe at {lab_base_url}/search?q=crash_once",
                                    "priority": 5,
                                    "goal_id": gid,
                                    "plan_step_key": None,
                                    "asset_ids": [],
                                    "skill_tags": ["web"],
                                    "allowed_mcp_categories": ["web-assessment"],
                                    "depends_on_fact_ids": [],
                                }
                            ],
                            "prove_goals": [],
                        }
                    ),
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                }
            return {
                "content": '{"think_summary": "holding after initial emission", "plan_updates": [], "emit_intents": [], "prove_goals": []}',
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
            }
        if model == "model-crash-w":
            stage = sum(1 for m in messages if m.get("role") == "tool")
            if stage == 0:
                return {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_crash_step1",
                            "name": "http_request",
                            "arguments": {"method": "GET", "url": f"{lab_base_url}/search?q=crash_once"},
                        }
                    ],
                    "finish_reason": "tool_calls",
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                }
            # Stage 1: block HTTP response for 25s so SIGKILL lands mid-LLM-request AFTER side effect 1.
            return {"content": "too late after crash", "__initial_delay_s": 25.0, "usage": {"prompt_tokens": 20, "completion_tokens": 10}}
        if model == "model-crash-c":
            return {
                "content": "streaming slow chat token stream before crash " * 6,
                "__delay_s": 0.25,
                "usage": {"prompt_tokens": 15, "completion_tokens": 20},
            }
        return {"content": "fallback", "usage": {"prompt_tokens": 10, "completion_tokens": 5}}

    return responder


@pytest.mark.asyncio
async def test_sigkill_restart_interrupts_and_never_replays(tmp_path: Path) -> None:
    db_file = tmp_path / "crash.db"
    with VulnerableLab() as lab, MockLLMServer() as mock:
        mock.responder = _make_crash_responder(lab.base_url)
        srv = RunningServeProcess(db_file, free_port(), dev_local_executor=True, log_name="serve-1.log")
        await srv.start()
        admin = None
        try:
            admin, password = await srv.setup_admin()
            profiles = {}
            for role, model in (("d", "model-crash-d"), ("p", "model-crash-p"), ("w", "model-crash-w"), ("c", "model-crash-c")):
                r = await admin.post(
                    "/api/llm-profiles",
                    json={
                        "name": f"Crash {role} profile",
                        "provider": "custom",
                        "provider_type": "openai_compatible",
                        "protocol": "openai",
                        "model": model,
                        "base_url": mock.base_url,
                        "max_tokens": 1024,
                        "context_window_k": 32,
                        "timeout_s": 30.0,
                        "enabled": True,
                    },
                )
                assert r.status_code in (200, 201), r.text
                profiles[role] = r.json()["id"]
            # Pin main_agent chat role to crash-c profile via role_configs PATCH (or active default).
            # Simpler: pin via /api/settings/llm/active default profile = chat profile? Task bindings pin task roles,
            # chat uses main_agent role config binding: PATCH /api/roles/main_agent with llm_profile_id.
            role_patch = await admin.patch(
                "/api/roles/main_agent", json={"llm_profile_id": profiles["c"]}
            )
            assert role_patch.status_code == 200, role_patch.text

            t = await admin.post(
                "/api/tasks",
                json={
                    "name": "Crash recovery task",
                    "objective": "Crash recovery E2E verification",
                    "mode": "guided",
                    "concurrency": 1,
                    "scope": {"allowed_networks": ["127.0.0.1/32"]},
                    "config": {
                        "role_bindings": {
                            "decomposer": profiles["d"],
                            "planner": profiles["p"],
                            "worker": profiles["w"],
                        },
                        "planner_debounce_s": 0.1,
                        "planner_fallback_tick_s": 5.0,
                    },
                },
            )
            assert t.status_code == 200, t.text
            task_id = t.json()["id"]

            cs = await admin.post("/api/chat/sessions", json={"title": "Crash chat"})
            assert cs.status_code == 200, cs.text
            chat_sid = cs.json()["id"]

            st = await admin.post(f"/api/tasks/{task_id}/start", json={})
            assert st.status_code == 200 and st.json()["status"] == "running", st.text

            msg = await admin.post(
                f"/api/chat/sessions/{chat_sid}/messages", json={"content": "stream slowly until crash"}
            )
            assert msg.status_code == 202, msg.text
            chat_run_id = msg.json()["run_id"]

            # Pending steering card created BEFORE crash (scope_change on standalone session).
            steer = await admin.post(
                f"/api/chat/sessions/{chat_sid}/messages",
                json={"content": "allow 127.0.0.9/32 in scope", "steer_mode": True},
            )
            assert steer.status_code == 202, steer.text
            steering_id = steer.json()["steering_action_id"]

            # Wait until side effect happened once AND worker is blocked on stage-1 LLM call,
            # AND chat run is running.
            async def _crash_ready():
                w_calls = sum(
                    1 for r in mock.requests if r["body"].get("model") == "model-crash-w"
                )
                c_status = _scalar(db_file, "SELECT status FROM chat_runs WHERE id=?", (chat_run_id,))
                i_status = _scalar(db_file, "SELECT status FROM intents WHERE engagement_id=? AND status='running'", (task_id,))
                return (
                    lab.hit_count("/search") == 1
                    and w_calls >= 2
                    and c_status == "running"
                    and i_status == "running"
                )

            await poll_until(
                _crash_ready, timeout_s=30.0, interval_s=0.1, description="worker and chat running at crash point"
            )
            running_intent_ids = [r[0] for r in _sqlite_ro_rows_all(db_file, "SELECT id FROM intents WHERE engagement_id=? AND status='running'", (task_id,))]
            assert len(running_intent_ids) == 1
            old_intent_id = running_intent_ids[0]

            # REAL SIGKILL crash (no lifespan, no graceful stop).
            await srv.stop(sigkill=True)
            assert srv.proc.returncode is not None
            await admin.aclose()
            admin = None

            # Restart brand new mendicant serve process on SAME database and SAME port.
            srv.proc = None
            srv.log_path = tmp_path / "serve-2.log"
            await srv.start(timeout_s=40.0)

            # Verify recovered SQL states before any login.
            assert _scalar(db_file, "SELECT status FROM engagements WHERE id=?", (task_id,)) == "interrupted"
            assert _scalar(db_file, "SELECT status_reason FROM engagements WHERE id=?", (task_id,)) == "process_restarted"
            assert _scalar(db_file, "SELECT status FROM intents WHERE id=?", (old_intent_id,)) == "interrupted"
            assert _scalar(db_file, "SELECT status FROM chat_runs WHERE id=?", (chat_run_id,)) == "interrupted"
            assert _scalar(db_file, "SELECT status FROM steering_actions WHERE id=?", (steering_id,)) == "pending"

            hits_at_restart = lab.hit_count("/search")
            worker_calls_at_restart = sum(1 for r in mock.requests if r["body"].get("model") == "model-crash-w")
            await asyncio.sleep(3.0)
            assert lab.hit_count("/search") == hits_at_restart == 1, "side effect replayed after restart!"
            assert sum(1 for r in mock.requests if r["body"].get("model") == "model-crash-w") == worker_calls_at_restart, (
                "worker LLM loop auto-resumed after restart"
            )

            # Login fresh admin on restarted server and exercise API.
            admin = AuthedClient(srv.base_url, timeout=20.0)
            login = await admin.post("/api/auth/login", json={"username": "admin", "password": password})
            assert login.status_code == 200, login.text
            t_after = await admin.get(f"/api/tasks/{task_id}")
            assert t_after.status_code == 200 and t_after.json()["status"] == "interrupted"
            assert t_after.json()["status_reason"] == "process_restarted"

            # Manual requeue-as-new creates a NEW queued intent and leaves interrupted row untouched.
            rq = await admin.post(f"/api/intents/{old_intent_id}/requeue-as-new")
            assert rq.status_code == 200, rq.text
            new_intent_id = rq.json()["id"]
            assert new_intent_id != old_intent_id and rq.json()["status"] == "queued"
            assert _scalar(db_file, "SELECT status FROM intents WHERE id=?", (old_intent_id,)) == "interrupted"

            # New chat message accepted immediately on previously interrupted session (202, not 409).
            msg2 = await admin.post(
                f"/api/chat/sessions/{chat_sid}/messages", json={"content": "fresh message after crash"}
            )
            assert msg2.status_code == 202, msg2.text
            new_run_id = msg2.json()["run_id"]
            cancel = await admin.post(f"/api/chat/runs/{new_run_id}/cancel", json={})
            assert cancel.status_code == 200, cancel.text

            # Pending steering card survived crash and can be confirmed via API.
            conf = await admin.post(
                f"/api/chat/sessions/{chat_sid}/steering/confirm",
                json={"action_id": steering_id, "confirm": True},
            )
            assert conf.status_code == 200 and conf.json()["status"] == "applied", conf.text
            assert _scalar(db_file, "SELECT status FROM steering_actions WHERE id=?", (steering_id,)) == "applied"

            # Still no automatic external side effect replay after manual inspection actions.
            assert lab.hit_count("/search") == 1
        finally:
            if admin is not None:
                await admin.aclose()
            await srv.stop(sigkill=False)


def _sqlite_ro_rows_all(db_file: Path, sql: str, params: tuple = ()) -> list[tuple]:
    con = sqlite3.connect(f"file:{db_file.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()
