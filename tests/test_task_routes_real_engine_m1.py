"""Real-engine task/chat route E2E against a real `mendicant serve` process.

Exercises genuine `app.state.task_manager` / `app.state.chat_manager` through the
mounted wave-2 routers: task CRUD + start/pause/resume/stop lifecycle, optimistic
scope update, global emergency-stop gating, LLM pool apply, and a merged-app chat
turn with the main-agent role binding.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from tests.lab.serve_harness import RunningServeProcess, poll_until
from tests.lab.vuln_lab import VulnerableLab
from tests.m1_auth_helpers import free_port
from tests.support.mock_openai_server import MockLLMServer


def _rt_responder(lab_base_url: str):
    def responder(protocol: str, body: dict):
        model = str(body.get("model") or "")
        messages = body.get("messages") or []
        usage = {"prompt_tokens": 10, "completion_tokens": 5}
        if model == "model-rt-d":
            return {
                "content": '{"goals": [{"title": "RT probe goal", "description": "rt", "completion_criteria": ["probe complete"], "priority": 5, "subgoals": []}]}',
                "usage": usage,
            }
        if model == "model-rt-p":
            raw = next((m.get("content") for m in reversed(messages) if m.get("role") == "user"), "{}")
            try:
                ctx = json.loads(raw)
            except Exception:
                ctx = {}
            goals = ctx.get("goals") or []
            if int(ctx.get("intents_total_count") or 0) == 0 and goals:
                return {
                    "content": json.dumps(
                        {
                            "think_summary": "one probe intent",
                            "plan_updates": [],
                            "emit_intents": [
                                {
                                    "instruction": f"Probe {lab_base_url}/healthz via http_request",
                                    "priority": 5,
                                    "goal_id": goals[0]["id"],
                                    "plan_step_key": None,
                                    "asset_ids": [],
                                    "skill_tags": ["web"],
                                    "allowed_mcp_categories": [],
                                    "depends_on_fact_ids": [],
                                }
                            ],
                            "prove_goals": [],
                        }
                    ),
                    "usage": usage,
                }
            return {
                "content": '{"think_summary": "idle", "plan_updates": [], "emit_intents": [], "prove_goals": []}',
                "usage": usage,
            }
        if model == "model-rt-w":
            stage = sum(1 for m in messages if m.get("role") == "tool")
            if stage == 0:
                return {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_rt1",
                            "name": "http_request",
                            "arguments": {"method": "GET", "url": f"{lab_base_url}/healthz"},
                        }
                    ],
                    "finish_reason": "tool_calls",
                    "usage": usage,
                }
            return {"content": "probe complete", "usage": usage}
        if model == "model-rt-chat":
            return {"content": "hello from chat route test", "usage": usage}
        return {"content": "fallback", "usage": usage}

    return responder


@pytest.mark.asyncio
async def test_task_routes_with_real_engine_lifecycle(tmp_path: Path) -> None:
    db_file = tmp_path / "routes.db"
    with VulnerableLab() as lab, MockLLMServer() as mock:
        mock.responder = _rt_responder(lab.base_url)
        srv = RunningServeProcess(db_file, free_port(), dev_local_executor=True, log_name="serve-rt.log")
        await srv.start()
        admin = None
        try:
            admin, _pw = await srv.setup_admin()
            profiles = {}
            for role, model in (
                ("d", "model-rt-d"),
                ("p", "model-rt-p"),
                ("w", "model-rt-w"),
                ("chat", "model-rt-chat"),
            ):
                r = await admin.post(
                    "/api/llm-profiles",
                    json={
                        "name": f"RT {role}",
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

            rp = await admin.patch("/api/roles/main_agent", json={"llm_profile_id": profiles["chat"]})
            assert rp.status_code == 200, rp.text
            apply = await admin.post("/api/settings/llm/apply", json={})
            assert apply.status_code == 200 and apply.json()["applied"] is True, apply.text
            assert apply.json().get("loaded_profiles") == 4, apply.json()

            t = await admin.post(
                "/api/tasks",
                json={
                    "name": "RT lifecycle task",
                    "objective": "Exercise real task manager via HTTP routes",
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
            assert t.json()["status"] == "draft"

            patch = await admin.patch(f"/api/tasks/{task_id}", json={"name": "RT lifecycle task v2"})
            assert patch.status_code == 200 and patch.json()["name"] == "RT lifecycle task v2"

            lst = await admin.get("/api/tasks?sort=priority&limit=10")
            assert lst.status_code == 200 and lst.json()["total"] >= 1

            sv = (await admin.get(f"/api/tasks/{task_id}/scope")).json()["state_version"]
            scope_put = await admin.put(
                f"/api/tasks/{task_id}/scope",
                json={
                    "scope": {"allowed_networks": ["127.0.0.1/32"], "allowed_ports": [80, 443, lab.port]},
                    "expected_state_version": sv,
                },
            )
            assert scope_put.status_code == 200 and scope_put.json()["applied"] is True, scope_put.text

            started = await admin.post(f"/api/tasks/{task_id}/start", json={})
            assert started.status_code == 200 and started.json()["status"] == "running", started.text

            # Worker completes the single probe intent quickly; then pause/resume/stop cleanly.
            async def _probe_done():
                con = sqlite3.connect(f"file:{db_file.as_posix()}?mode=ro", uri=True, timeout=5)
                try:
                    n = con.execute(
                        "SELECT COUNT(*) FROM intents WHERE engagement_id=? AND status='completed'", (task_id,)
                    ).fetchone()[0]
                finally:
                    con.close()
                return n if n >= 1 else None

            await poll_until(_probe_done, timeout_s=20.0, interval_s=0.2, description="probe intent completed via real worker")

            paused = await admin.post(f"/api/tasks/{task_id}/pause", json={})
            assert paused.status_code == 200 and paused.json()["status"] == "paused", paused.text
            resumed = await admin.post(f"/api/tasks/{task_id}/resume", json={})
            assert resumed.status_code == 200 and resumed.json()["status"] == "running", resumed.text

            ov = await admin.get(f"/api/tasks/{task_id}/overview")
            assert ov.status_code == 200
            ov_body = ov.json()
            for key in ("coverage", "goals", "workers", "task_plans", "facts", "budget", "emergency_stop", "policy_revision"):
                assert key in ov_body, f"missing overview key {key}: {list(ov_body.keys())}"

            estop = await admin.post("/api/emergency-stop", json={})
            assert estop.status_code == 200, estop.text
            blocked_start = await admin.post(f"/api/tasks/{task_id}/start", json={})
            assert blocked_start.status_code == 409 and blocked_start.json()["error"]["code"] == "emergency_stop_active"
            cleared = await admin.post("/api/emergency-stop/clear", json={})
            assert cleared.status_code == 200, cleared.text
            resume2 = await admin.post(f"/api/tasks/{task_id}/resume", json={"clear_emergency_stop": True})
            assert resume2.status_code == 200 and resume2.json()["status"] == "running", resume2.text

            stopped = await admin.post(f"/api/tasks/{task_id}/stop", json={})
            assert stopped.status_code == 200 and stopped.json()["status"] == "stopped", stopped.text
            detail = (await admin.get(f"/api/tasks/{task_id}")).json()
            assert detail["status"] == "stopped"

            # Merged-app chat turn through the real chat manager.
            cs = await admin.post("/api/chat/sessions", json={"title": "RT chat"})
            assert cs.status_code == 200, cs.text
            chat_sid = cs.json()["id"]
            msg = await admin.post(f"/api/chat/sessions/{chat_sid}/messages", json={"content": "say hi"})
            assert msg.status_code == 202, msg.text
            run_id = msg.json()["run_id"]

            async def _chat_answered():
                msgs = await admin.get(f"/api/chat/sessions/{chat_sid}/messages")
                if msgs.status_code != 200:
                    return None
                items = msgs.json().get("items") or msgs.json().get("messages") or []
                for m in items:
                    if m.get("role") == "assistant" and "hello from chat route test" in str(m.get("content") or ""):
                        return m
                return None

            answer = await poll_until(_chat_answered, timeout_s=20.0, interval_s=0.2, description="chat assistant answered on merged app")
            assert answer["run_id"] == run_id

            deleted = await admin.request("DELETE", f"/api/tasks/{task_id}", json={"confirm_name": "RT lifecycle task v2"})
            assert deleted.status_code == 200, deleted.text
        finally:
            if admin is not None:
                await admin.aclose()
            await srv.stop(sigkill=False)
