"""L5 Scenario B hard-gate E2E: one-click retest against real lab and real ToolGate.

Runs real ``mendicant serve`` subprocess + real HTTP MockLLMServer + real
VulnerableLab on loopback. Exercises real RetestManager -> TurnRunner -> LLM
profile pool HTTP calls -> ToolGate policy evaluation -> local http_request
execution -> fresh evidence citation -> structured verdict tool -> SQL updates.
No Docker daemon required.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from mendicant.db.base import make_engine, session_factory as make_sf
from mendicant.db.models import AssetNode, Evidence, Finding, FindingAsset
from mendicant.db.tx import run_write_tx
from tests.lab.serve_harness import RunningServeProcess, poll_until
from tests.lab.vuln_lab import LAB_FLAG, VulnerableLab
from tests.m1_auth_helpers import free_port
from tests.support.mock_openai_server import MockLLMServer

TEST_API_KEY = "sk-mock-l5-retest-key-1234567890SECRET"


def _ro_one(db_file: Path, sql: str, params: tuple = ()):
    con = sqlite3.connect(f"file:{db_file.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        return con.execute(sql, params).fetchone()
    finally:
        con.close()


def _make_retest_responder(lab_url: str):
    def responder(protocol: str, body: dict) -> dict:
        assert protocol == "openai"
        messages = body.get("messages") or []
        call_names: dict[str, str] = {}
        for m in messages:
            if m.get("role") == "assistant":
                for tc in m.get("tool_calls") or []:
                    call_names[tc.get("id")] = (tc.get("function") or {}).get("name")

        http_tool_msgs = []
        for m in messages:
            if m.get("role") == "tool":
                nm = call_names.get(m.get("tool_call_id"), "")
                if nm == "submit_retest_verdict":
                    return {"content": "Retest verdict recorded.", "finish_reason": "stop"}
                if nm in ("http_request", "http__request"):
                    http_tool_msgs.append(str(m.get("content") or ""))

        if not http_tool_msgs:
            return {
                "tool_calls": [
                    {"id": "retest-call-http-1", "name": "http_request", "arguments": {"url": f"{lab_url}/api/items/2", "method": "GET"}}
                ],
                "finish_reason": "tool_calls",
            }

        last_obs = http_tool_msgs[-1]
        m_id = re.search(r"\[tool_execution_id=([^\]]+)\]", last_obs)
        cited = [m_id.group(1)] if m_id else []
        if "HTTP/200" in last_obs and LAB_FLAG in last_obs:
            concl = "still_reproducible"
        elif "HTTP/403" in last_obs:
            concl = "fixed"
        else:
            concl = "cannot_confirm"
        return {
            "tool_calls": [
                {
                    "id": "retest-call-verdict-1",
                    "name": "submit_retest_verdict",
                    "arguments": {
                        "conclusion": concl,
                        "reasoning": f"Fresh HTTP observation compared to original IDOR PoC: {concl}",
                        "evidence_step_ids": cited,
                    },
                }
            ],
            "finish_reason": "tool_calls",
        }

    return responder


@pytest.mark.asyncio
async def test_l5_scenario_b_retest_three_verdicts_and_history(tmp_path: Path) -> None:
    mock = MockLLMServer()
    lab = VulnerableLab(host="127.0.0.1").start()
    srv = RunningServeProcess(tmp_path / "scenario_b.db", free_port(), dev_local_executor=True)
    await srv.start()
    admin = None
    engine = None
    try:
        admin, _pw = await srv.setup_admin()
        mock.responder = _make_retest_responder(lab.base_url)

        prof = await admin.post(
            "/api/llm-profiles",
            json={
                "name": "L5 retest profile",
                "provider": "custom",
                "provider_type": "openai_compatible",
                "protocol": "openai",
                "model": "model-retester",
                "base_url": mock.base_url,
                "api_key": TEST_API_KEY,
                "max_tokens": 1024,
                "context_window_k": 32,
                "timeout_s": 20.0,
                "enabled": True,
            },
        )
        assert prof.status_code in (200, 201), prof.text
        assert TEST_API_KEY not in prof.text
        profile_id = prof.json()["id"]

        # Task stays in draft (never started -> zero background planner/worker LLM calls).
        t = await admin.post(
            "/api/tasks",
            json={
                "name": "L5 Scenario B Retest Task",
                "objective": "Authorized local IDOR retest",
                "mode": "guided",
                "scope": {"allowed_networks": ["127.0.0.1/32"]},
            },
        )
        assert t.status_code in (200, 201), t.text
        task_id = t.json()["id"]
        task_detail = (await admin.get(f"/api/tasks/{task_id}")).json()
        assert task_detail.get("status") in ("draft", "pending")

        # Seed an already verified finding + PoC + anchored asset + original evidence.
        engine = make_engine(f"sqlite+aiosqlite:///{srv.db_file.as_posix()}")
        sf = make_sf(engine)

        async def _seed(s):
            node = AssetNode(node_type="endpoint", value=f"{lab.base_url}/api/items/2")
            s.add(node)
            await s.flush()
            f = Finding(
                title="IDOR exposes customer item 2",
                severity="high",
                status="verified",
                engagement_id=task_id,
                description="Unauthenticated GET on /api/items/2 returns private customer record",
                reproduction_steps=f"curl -s {lab.base_url}/api/items/2",
                remediation="Enforce ownership checks on item fetch",
            )
            s.add(f)
            await s.flush()
            s.add(FindingAsset(finding_id=f.id, asset_node_id=node.id))
            s.add(
                Evidence(
                    finding_id=f.id,
                    engagement_id=task_id,
                    tool_name="http_request",
                    sha256="0" * 64,
                    content_preview=f"original proof {LAB_FLAG}",
                )
            )
            return f.id

        finding_id = await run_write_tx(sf, _seed)
        await engine.dispose()
        engine = None

        async def _run_once(expected: str, label: str) -> dict:
            r = await admin.post(
                f"/api/findings/{finding_id}/retest",
                json={"llm_profile_id": profile_id, "context_note": f"L5 Scenario B {label}"},
            )
            assert r.status_code == 202, f"{label} start failed: {r.status_code} {r.text}"
            body = r.json()
            rid = body["id"]
            assert body["session_id"]

            async def _done():
                d = (await admin.get(f"/api/retests/{rid}")).json()
                return d if d.get("status") in ("completed", "failed", "cancelled") else None

            done = await poll_until(_done, timeout_s=45.0, interval_s=0.2, description=f"{label} retest completion")
            assert done["status"] == "completed", f"{label} retest failed: {done}"
            assert done["conclusion"] == expected, f"{label}: {done}"
            return done

        # 1. Vulnerable -> still_reproducible.
        hits0 = lab.hit_count("/api/items/2")
        d1 = await _run_once("still_reproducible", "vulnerable")
        assert len(d1["evidence_ids"]) >= 1
        assert lab.hit_count("/api/items/2") > hits0, "retest must issue fresh HTTP requests to the target"
        assert len(d1["evidence_artifacts"]) >= 1
        assert d1["evidence_artifacts"][0]["download_url"]

        row1 = _ro_one(
            srv.db_file,
            "SELECT status, retest_status, reproduction_steps FROM findings WHERE id = ?",
            (finding_id,),
        )
        assert row1[0] == "verified" and row1[1] == "still_reproducible"
        assert f"{lab.base_url}/api/items/2" in row1[2]

        # Session kind is retest and trace persisted with tool messages.
        sess_row = _ro_one(srv.db_file, "SELECT kind FROM chat_sessions WHERE id = ?", (d1["session_id"],))
        assert sess_row == ("retest",)
        tool_cnt = _ro_one(
            srv.db_file,
            "SELECT count(*) FROM chat_messages WHERE session_id = ? AND role = 'tool'",
            (d1["session_id"],),
        )
        assert tool_cnt and tool_cnt[0] >= 2

        # 2. Patched lab -> fixed (retest_status fixed, original status/evidence/PoC preserved).
        lab.set_patched(True)
        hits1 = lab.hit_count("/api/items/2")
        await _run_once("fixed", "patched")
        assert lab.hit_count("/api/items/2") > hits1
        row2 = _ro_one(
            srv.db_file,
            "SELECT status, retest_status, reproduction_steps FROM findings WHERE id = ?",
            (finding_id,),
        )
        assert row2 == row1[:1] + ("fixed", row1[2]), f"unexpected finding row after fixed: {row2}"
        ev_cnt = _ro_one(srv.db_file, "SELECT count(*) FROM evidence WHERE finding_id = ?", (finding_id,))
        assert ev_cnt and ev_cnt[0] == 1

        # 3. Target stopped -> cannot_confirm; workflow status unchanged; history keeps all runs.
        lab.stop()
        await _run_once("cannot_confirm", "target stopped")
        row3 = _ro_one(srv.db_file, "SELECT status, retest_status FROM findings WHERE id = ?", (finding_id,))
        assert row3[0] == "verified"
        assert row3[1] == "cannot_confirm"

        hist = (await admin.get(f"/api/findings/{finding_id}/retests")).json()
        assert hist["total"] == 3
        assert {x["conclusion"] for x in hist["items"]} == {"still_reproducible", "fixed", "cannot_confirm"}
        for item in hist["items"]:
            assert item["session_url"].startswith(f"/tasks/{task_id}?chat=open&session=")

        task_retests = (await admin.get(f"/api/tasks/{task_id}/retests")).json()
        assert task_retests["total"] == 3
        assert all(x["finding_title"] == "IDOR exposes customer item 2" for x in task_retests["items"])

        # Evidence IDs cited by run 1 never include out-of-scope or nonexistent IDs.
        assert set(d1["evidence_ids"]).issubset({x["id"] for x in d1["evidence_artifacts"]})
    finally:
        if engine is not None:
            await engine.dispose()
        if admin is not None:
            await admin.aclose()
        await srv.stop()
        mock.stop()
        # Lab may already be stopped in run 3.
        try:
            lab.stop()
        except Exception:
            pass
