"""M1 steering card classification, confirmation, scope and hint delivery tests."""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from mendicant.agents.scope import EngagementScope
from mendicant.db.models import (
    ActivityEvent,
    AppSetting,
    AuditLog,
    Goal,
    SteeringAction,
    ToolApproval,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.chat import ChatManager
from mendicant.engine.steering import SteeringEngine
from tests.test_chat_m1 import ChatEnv, make_chat_env, wait_until


async def _get_sa(sf, aid: str) -> dict[str, Any] | None:
    async def _q(session):
        row = await session.get(SteeringAction, aid)
        if row is None:
            return None
        return {
            "id": row.id,
            "session_id": row.session_id,
            "status": row.status,
            "action_json": row.action_json,
            "result_summary": row.result_summary,
        }

    return await run_read_tx(sf, _q)


@pytest.mark.asyncio
async def test_task_scope_cards_confirm_cancel_isolation_and_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_scope = EngagementScope(allowed_networks=["127.0.0.1/32"]).to_dict()
    llm_calls: list[dict] = []

    def responder(protocol: str, body: dict) -> dict[str, Any]:
        llm_calls.append(body)
        return {"content": "NORMAL_MODEL_REPLY", "finish_reason": "stop"}

    env = await make_chat_env(
        tmp_path, monkeypatch, name="steer_task", responder=responder
    )
    try:
        tid = await env.seed_task(scope=base_scope, config={})
        sid = (await env.new_session(engagement_id=tid))["id"]
        other_sid = (await env.new_session())["id"]

        r_card = await env.send_msg(
            sid,
            "please allow 127.0.0.5/32 in scope",
            steer_mode=True,
        )
        assert r_card.status_code == 202, r_card.text
        cb = r_card.json()
        assert cb["run_id"] is None and isinstance(cb["message_id"], int)
        aid = cb["steering_action_id"]
        assert aid and cb["steering_action"]["kind"] == "scope_change"
        assert cb["steering_action"]["action"] == "allow"

        # Unconfirmed card must not apply scope, bump revision, or start an LLM run.
        sa = await _get_sa(env.sf, aid)
        assert sa and sa["status"] == "pending"

        async def _eng_state():
            async def _q(session):
                from mendicant.db.models import Engagement

                e = await session.get(Engagement, tid)
                return e.scope_json, e.policy_revision

            return await run_read_tx(env.sf, _q)

        scope_now, rev_now = await _eng_state()
        assert scope_now["allowed_networks"] == ["127.0.0.1/32"] and rev_now == 1
        assert await env.run_rows(sid) == []
        assert llm_calls == []

        # Confirming with wrong session id -> 404 and card stays pending.
        r_wrong = await env.post(
            f"/api/chat/sessions/{other_sid}/steering/confirm",
            json={"action_id": aid, "confirm": True},
        )
        assert r_wrong.status_code == 404
        assert (await _get_sa(env.sf, aid))["status"] == "pending"

        # Seed pending approval at old revision so scope apply invalidates it atomically.
        ap_id = str(uuid.uuid4())

        async def _seed_ap(session):
            session.add(
                ToolApproval(
                    id=ap_id,
                    engagement_id=tid,
                    tool_name="http_request",
                    args={"url": "http://127.0.0.1/"},
                    args_sha256="a" * 64,
                    policy_revision=1,
                    status="pending",
                    safety_class="active_recon",
                )
            )

        await run_write_tx(env.sf, _seed_ap)

        # Also send a normal non-steer message first: unconfirmed scope card text must be
        # excluded from LLM chat history so model never applies unconfirmed scope edits.
        r_norm = await env.send_msg(sid, "just summarize what you can do")
        assert r_norm.status_code == 202
        assert await wait_until(
            lambda: _status_is(env, sid, 0, "completed"), timeout=10.0
        )
        assert len(llm_calls) == 1
        hist_contents = [str(m.get("content")) for m in llm_calls[0]["messages"]]
        assert not any("please allow 127.0.0.5/32 in scope" in c for c in hist_contents)
        assert any("just summarize what you can do" in c for c in hist_contents)

        # Confirm correct session with confirm:true -> applied atomically.
        r_conf = await env.post(
            f"/api/chat/sessions/{sid}/steering/confirm",
            json={"action_id": aid, "confirm": True},
        )
        assert r_conf.status_code == 200, r_conf.text
        cb_ok = r_conf.json()
        assert cb_ok["status"] == "applied"
        assert cb_ok["policy_revision"] == 2
        assert cb_ok["invalidated_approvals"] == 1
        assert cb_ok["result_summary"]

        scope_after, rev_after = await _eng_state()
        assert "127.0.0.5/32" in scope_after["allowed_networks"]
        assert "127.0.0.1/32" in scope_after["allowed_networks"]
        assert rev_after == 2

        ap_row = await run_read_tx(env.sf, lambda s: s.get(ToolApproval, ap_id))
        assert ap_row.status == "rejected"

        evs = await env.events(sid)  # chat-scoped events
        scope_evs = await run_read_tx(
            env.sf,
            lambda s: s.execute(
                select(ActivityEvent).where(
                    ActivityEvent.kind == "task.scope_updated",
                    ActivityEvent.engagement_id == tid,
                )
            ),
        )
        assert scope_evs.scalars().first() is not None
        _ = evs
        audits = await run_read_tx(
            env.sf,
            lambda s: s.execute(select(AuditLog).where(AuditLog.target_id.in_([aid, tid]))),
        )
        actions = [a.action for a in audits.scalars().all()]
        assert "steering.applied" in actions and "task.scope_updated" in actions

        # Re-confirm -> 409 steering_action_already_decided.
        r_again = await env.post(
            f"/api/chat/sessions/{sid}/steering/confirm",
            json={"action_id": aid, "approve": True},
        )
        assert r_again.status_code == 409
        assert r_again.json()["error"]["code"] == "steering_action_already_decided"
        assert r_again.json()["error"]["details"]["current_status"] == "applied"

        # Cancel second card via confirm:false -> cancelled and scope unchanged.
        r_deny = await env.send_msg(
            sid, "block 10.20.30.0/24 out of scope", steer_mode=True
        )
        aid2 = r_deny.json()["steering_action_id"]
        assert r_deny.json()["steering_action"]["action"] == "deny"
        r_canc = await env.post(
            f"/api/chat/sessions/{sid}/steering/confirm",
            json={"action_id": aid2, "confirm": False},
        )
        assert r_canc.status_code == 200 and r_canc.json()["status"] == "cancelled"
        scope_unch, rev_unch = await _eng_state()
        assert scope_unch == scope_after and rev_unch == 2

        # Apply deny card via steering_action_id alias + decision key.
        r_deny2 = await env.send_msg(
            sid, "deny badhost.example and 10.99.0.0/16", steer_mode=True
        )
        aid3 = r_deny2.json()["steering_action_id"]
        r_dapp = await env.post(
            f"/api/chat/sessions/{sid}/steering/confirm",
            json={"steering_action_id": aid3, "decision": "apply"},
        )
        assert r_dapp.status_code == 200 and r_dapp.json()["status"] == "applied"
        scope_den, _ = await _eng_state()
        assert "10.99.0.0/16" in scope_den["denied_targets"]
        assert "badhost.example" in scope_den["denied_targets"]

        # Invalid scope patch (0.0.0.0/0 forbidden) rolls back CAS -> card stays pending.
        bad_aid = str(uuid.uuid4())

        async def _seed_bad(session):
            session.add(
                SteeringAction(
                    id=bad_aid,
                    session_id=sid,
                    engagement_id=tid,
                    status="pending",
                    action_json={
                        "kind": "scope_change",
                        "action": "allow",
                        "scope_patch": {"allowed_networks": ["0.0.0.0/0"]},
                        "summary": "bad",
                    },
                )
            )

        await run_write_tx(env.sf, _seed_bad)
        r_bad = await env.post(
            f"/api/chat/sessions/{sid}/steering/confirm",
            json={"action_id": bad_aid, "approve": True},
        )
        assert r_bad.status_code == 400
        assert (await _get_sa(env.sf, bad_aid))["status"] == "pending"
    finally:
        await env.close()


async def _status_is(env: ChatEnv, sid: str, idx: int, status: str) -> bool:
    rows = await env.run_rows(sid)
    return len(rows) > idx and rows[idx]["status"] == status


@pytest.mark.asyncio
async def test_standalone_scope_persists_across_managers_and_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = await make_chat_env(tmp_path, monkeypatch, name="steer_std")
    cm_extra: ChatManager | None = None
    try:
        sid = (await env.new_session())["id"]
        cm = getattr(env.app.state, "chat_manager", None) or ChatManager(env.sf)
        env.app.state.chat_manager = cm
        assert await cm.get_scope_dict(sid) == {}

        r = await env.send_msg(sid, "allow 10.10.1.0/24 in scope", steer_mode=True)
        assert r.status_code == 202 and r.json()["run_id"] is None
        aid = r.json()["steering_action_id"]
        conf = await env.post(
            f"/api/chat/sessions/{sid}/steering/confirm",
            json={"action_id": aid},
        )
        assert conf.status_code == 200 and conf.json()["status"] == "applied"

        sc_cached = await cm.get_scope_dict(sid)
        assert "10.10.1.0/24" in sc_cached.get("allowed_networks", [])
        setting = await run_read_tx(
            env.sf, lambda s: s.get(AppSetting, f"chat_scope:{sid}")
        )
        assert setting is not None
        assert "10.10.1.0/24" in setting.value_json["v"]["allowed_networks"]

        # Brand-new ChatManager instance with cold cache reads persisted scope from DB.
        cm_extra = ChatManager(env.sf)
        sc_fresh = await cm_extra.get_scope_dict(sid)
        assert "10.10.1.0/24" in sc_fresh.get("allowed_networks", [])
    finally:
        if cm_extra is not None:
            await cm_extra.aclose()
        await env.close()


@pytest.mark.asyncio
async def test_hint_steering_idle_run_and_active_run_operator_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hint_marker = "prioritize checking HTTP headers carefully"
    steer_marker = "focus on TLS cipher configuration details"
    state = {"mode": "idle"}

    def responder(protocol: str, body: dict) -> dict[str, Any]:
        msgs = body.get("messages") or []
        joined = json.dumps(msgs)
        if steer_marker in joined:
            return {"content": "Active hint final reply", "finish_reason": "stop"}
        if state["mode"] == "active_first":
            state["mode"] = "active_wait_hint"
            return {
                "tool_calls": [
                    {
                        "name": "search_worker_traces",
                        "arguments": {"query": "http service banners search query"},
                    }
                ],
                "finish_reason": "tool_calls",
                "__delay_s": 0.22,
            }
        if state["mode"] == "active_wait_hint":
            if any(m.get("role") == "tool" for m in msgs):
                return {"content": "Active hint final reply", "finish_reason": "stop"}
            return {"content": "Active hint final reply", "finish_reason": "stop"}
        return {"content": "Hint acknowledged cleanly", "finish_reason": "stop"}

    env = await make_chat_env(
        tmp_path, monkeypatch, name="steer_hint", responder=responder
    )
    try:
        # 1) Idle hint confirm creates a new queued ChatRun in the same tx and runs it.
        sid = (await env.new_session())["id"]
        r_card = await env.send_msg(sid, hint_marker, steer_mode=True)
        assert r_card.status_code == 202
        cb = r_card.json()
        assert cb["run_id"] is None and cb["steering_action"]["kind"] == "hint"
        aid = cb["steering_action_id"]
        assert await env.run_rows(sid) == []

        conf = await env.post(
            f"/api/chat/sessions/{sid}/steering/confirm",
            json={"action_id": aid, "confirm": True},
        )
        assert conf.status_code == 200, conf.text
        cbody = conf.json()
        assert cbody["status"] == "applied" and cbody["run_id"]
        assert cbody["message_id"] and cbody["steered_into_run"] is False

        assert await wait_until(
            lambda: _status_is(env, sid, 0, "completed"), timeout=10.0
        )
        msgs = await env.messages(sid)
        hint_rows = [m for m in msgs if m["payload"].get("steering_hint")]
        assert len(hint_rows) == 1 and hint_rows[0]["content"] == hint_marker
        assert not hint_rows[0]["payload"].get("steer_mode")
        assert any(
            m["role"] == "assistant" and m["content"] == "Hint acknowledged cleanly"
            for m in msgs
        )
        sent_prompts = json.dumps(env.mock.requests[-1]["body"]["messages"])
        assert hint_marker in sent_prompts

        # 2) Hint confirmed while a run is active steers active run operator queue.
        state["mode"] = "active_first"
        sid2 = (await env.new_session())["id"]
        req_count_before = len(env.mock.requests)
        r_run = await env.send_msg(sid2, "start slow tool turn for steering")
        assert r_run.status_code == 202
        active_rid = r_run.json()["run_id"]

        # Wait for first model call to be in flight on mock server.
        assert await wait_until(
            lambda: len(env.mock.requests) > req_count_before, timeout=6.0, interval=0.02
        )
        await asyncio.sleep(0.1)

        r_hc = await env.send_msg(sid2, steer_marker, steer_mode=True)
        h_aid = r_hc.json()["steering_action_id"]
        r_conf2 = await env.post(
            f"/api/chat/sessions/{sid2}/steering/confirm",
            json={"action_id": h_aid, "approve": True},
        )
        assert r_conf2.status_code == 200, r_conf2.text
        cb2 = r_conf2.json()
        assert cb2["status"] == "applied" and cb2["steered_into_run"] is True
        assert cb2["run_id"] == active_rid

        assert await wait_until(
            lambda: _status_is(env, sid2, 0, "completed"), timeout=10.0
        )
        # Exactly one chat_runs row was ever created for this session.
        assert len(await env.run_rows(sid2)) == 1
        new_requests = env.mock.requests[req_count_before:]
        assert len(new_requests) >= 2
        second_msgs = json.dumps(new_requests[1]["body"]["messages"])
        assert steer_marker in second_msgs and "[Operator steering]" in second_msgs
    finally:
        await env.close()


@pytest.mark.asyncio
async def test_goal_add_and_classify_pure_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = await make_chat_env(tmp_path, monkeypatch, name="steer_goal")
    try:
        # Pure classifier rules (static method without instance).
        deny = SteeringEngine.classify("block 10.5.0.0/16 and never touch evil.org")
        assert deny["kind"] == "scope_change" and deny["action"] == "deny"
        assert "10.5.0.0/16" in deny["scope_patch"]["denied_targets"]
        assert "evil.org" in deny["scope_patch"]["denied_targets"]

        allow_ip = SteeringEngine.classify("allow 192.168.7.9 in scope")
        assert allow_ip["kind"] == "scope_change" and allow_ip["action"] == "allow"
        assert allow_ip["scope_patch"]["allowed_networks"] == ["192.168.7.9/32"]

        bad_ip = SteeringEngine.classify("allow 999.999.1.1 in scope")
        assert bad_ip["kind"] == "hint"

        g_std = SteeringEngine.classify("add goal: check headers", has_engagement=False)
        assert g_std["kind"] == "hint"
        g_task = SteeringEngine.classify("add goal: check headers", has_engagement=True)
        assert g_task["kind"] == "goal_add" and g_task["title"] == "check headers"

        tid = await env.seed_task()
        sid = (await env.new_session(engagement_id=tid))["id"]
        r = await env.send_msg(
            sid, "add goal: map TLS certificates on 127.0.0.1", steer_mode=True
        )
        assert r.status_code == 202
        cb = r.json()
        assert cb["steering_action"]["kind"] == "goal_add" and cb["run_id"] is None
        aid = cb["steering_action_id"]

        conf = await env.post(
            f"/api/chat/sessions/{sid}/steering/confirm",
            json={"action_id": aid, "decision": "confirm"},
        )
        assert conf.status_code == 200 and conf.json()["status"] == "applied"
        gid = conf.json()["goal_id"]
        goal = await run_read_tx(env.sf, lambda s: s.get(Goal, gid))
        assert goal is not None and goal.engagement_id == tid
        assert goal.status == "active" and goal.title == "map TLS certificates on 127.0.0.1"

        async def _count_goal_ev(session):
            return int(
                await session.scalar(
                    select(func.count(ActivityEvent.id)).where(
                        ActivityEvent.kind == "goal.created",
                        ActivityEvent.engagement_id == tid,
                    )
                )
                or 0
            )

        cnt = await run_read_tx(env.sf, _count_goal_ev)
        assert cnt >= 1
    finally:
        await env.close()
