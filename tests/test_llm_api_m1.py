from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from mendicant.api.routers import llm as llm_router
from mendicant.api.routers import mcp_tools as mcp_router
from mendicant.db.models import LLMProfile, MCPServer
from mendicant.db.tx import run_read_tx
from mendicant.llm.pool import LLMProfilePool
from mendicant.llm.prompts import get_default_prompt, seed_role_configs
from tests.support import build_test_app
from tests.support.mock_openai_server import MockLLMServer

pytestmark = pytest.mark.asyncio


@pytest.fixture
def api_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", "t3-test-master-key-0123456789abcdef")
    monkeypatch.setenv("MENDICANT_ARTIFACT_DIR", str(tmp_path / "artifacts"))


async def test_llm_profile_crud_encryption_defaults_and_bindings(session_factory, api_env):
    app = build_test_app(session_factory, llm_router)
    key = "sk-ant-testkey1234567890SECRET"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r1 = await client.post("/api/llm-profiles", json={"name": "P1", "model": "m1", "base_url": "http://127.0.0.1:9999/v1", "api_key": key, "is_default": True})
        assert r1.status_code == 201, r1.text
        p1 = r1.json()
        assert key not in r1.text and p1["has_api_key"] is True
        assert p1["api_key_last4"] == key[-4:] and p1["key_hint"] == key[-4:]

        # Raw column check
        raw_ct = await run_read_tx(session_factory, lambda s: s.scalar(select(LLMProfile.__table__.c.api_key_ciphertext).where(LLMProfile.__table__.c.id == p1["id"])))
        assert raw_ct and key not in raw_ct

        r2 = await client.post("/api/llm-profiles", json={"name": "P2", "model": "m2", "base_url": "http://127.0.0.1:9999/v1"})
        assert r2.status_code == 201
        p2 = r2.json()
        moved = await client.patch(f"/api/llm-profiles/{p1['id']}", json={"base_url": "http://127.0.0.1:9901"})
        assert moved.status_code == 400 and key not in moved.text

        # PATCH omitting api_key preserves ciphertext
        rp = await client.patch(f"/api/llm-profiles/{p1['id']}", json={"temperature": 0.4})
        assert rp.status_code == 200 and key not in rp.text
        raw_ct2 = await run_read_tx(session_factory, lambda s: s.scalar(select(LLMProfile.__table__.c.api_key_ciphertext).where(LLMProfile.__table__.c.id == p1["id"])))
        assert raw_ct2 == raw_ct

        # Swap default to P2 atomically
        rp2 = await client.patch(f"/api/llm-profiles/{p2['id']}", json={"is_default": True})
        assert rp2.status_code == 200
        lst = (await client.get("/api/llm-profiles")).json()
        assert [x["name"] for x in lst["items"] if x["is_default"]] == ["P2"]

        # Unsafe URLs rejected 400
        for bad_url in ("file:///tmp/x", "http://169.254.169.254/v1"):
            rb = await client.post("/api/llm-profiles", json={"name": "bad-" + str(len(bad_url)), "model": "m", "base_url": bad_url})
            assert rb.status_code == 400

        # Bind role to P1 -> delete 409 then reassign to P2
        rbind = await client.patch("/api/roles/worker", json={"llm_profile_id": p1["id"]})
        assert rbind.status_code == 200
        rd = await client.delete(f"/api/llm-profiles/{p1['id']}")
        assert rd.status_code == 409 and rd.json()["error"]["code"] == "profile_in_use"
        rd2 = await client.request("DELETE", f"/api/llm-profiles/{p1['id']}", json={"reassign_to_profile_id": p2["id"]})
        assert rd2.status_code == 200 and rd2.json()["deleted"] is True
        role_after = (await client.get("/api/roles/worker")).json()
        assert role_after["llm_profile_id"] == p2["id"]

        # clear_api_key
        rc = await client.patch(f"/api/llm-profiles/{p2['id']}", json={"clear_api_key": True})
        assert rc.status_code == 200 and rc.json()["has_api_key"] is False and rc.json()["api_key_last4"] is None


async def test_llm_connection_test_calls_and_roles(session_factory, api_env):
    app = build_test_app(session_factory, llm_router)
    with MockLLMServer() as srv:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            rt = await client.post("/api/llm-profiles/test", json={"name": "conn", "base_url": srv.base_url, "model": "mock-model", "protocol": "openai", "api_key": "sk-key123456789012345", "fetch_models": True})
            assert rt.status_code == 200, rt.text
            body = rt.json()
            assert body["ok"] is True and body["tool_calling_ok"] is True and body["models"]

            pc = await client.post("/api/llm-profiles", json={"name": "used", "model": "mock-model", "base_url": srv.base_url, "api_key": "sk-key123456789012345"})
            pid = pc.json()["id"]
            pool = LLMProfilePool(session_factory)
            try:
                await pool.complete(role="worker", profile_id=pid, messages=[{"role": "user", "content": "Reply with the single word: OK"}])
            finally:
                await pool.aclose()
            calls = (await client.get("/api/llm-calls")).json()
            assert calls["total"] >= 1
            cid = calls["items"][0]["id"]
            det = await client.get(f"/api/llm-calls/{cid}")
            assert det.status_code == 200 and det.json()["request"] is not None and det.json()["response"] is not None

            roles = (await client.get("/api/roles")).json()
            assert roles["total"] == 6
            patch = await client.patch("/api/roles/planner", json={"system_prompt": "CUSTOM PLANNER PROMPT"})
            assert patch.status_code == 200 and patch.json()["prompt_is_custom"] is True
            await seed_role_configs(session_factory)
            still = (await client.get("/api/roles/planner")).json()
            assert still["system_prompt"] == "CUSTOM PLANNER PROMPT"
            reset = await client.post("/api/roles/planner/reset")
            assert reset.status_code == 200 and reset.json()["prompt_is_custom"] is False
            assert reset.json()["system_prompt"] == get_default_prompt("planner")


async def test_mcp_api_crud_secret_encryption_and_test(session_factory, api_env):
    app = build_test_app(session_factory, mcp_router)
    fixture = str(Path(__file__).resolve().parent / "support" / "mcp_fixture_server.py")
    secret = "super-secret-mcp-token-123"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post("/api/mcp-servers", json={"name": "stdio-api-srv", "transport": "stdio", "command": sys.executable, "args": [fixture], "env": {"API_TOKEN": secret, "PLAIN": "ok"}, "headers": {"Authorization": "Bearer tok-secret-999"}})
        assert r.status_code == 201, r.text
        sid = r.json()["id"]
        assert secret not in r.text and "tok-secret-999" not in r.text
        raw_env = await run_read_tx(session_factory, lambda s: s.scalar(select(MCPServer.__table__.c.env_ciphertext).where(MCPServer.__table__.c.id == sid)))
        assert raw_env and secret not in raw_env

        gl = await client.get("/api/mcp-servers")
        assert gl.status_code == 200 and secret not in gl.text and "tok-secret-999" not in gl.text
        assert gl.json()["items"][0]["env"]["API_TOKEN"] == "<redacted>"

        dup = await client.post("/api/mcp-servers", json={"name": "stdio-api-srv", "transport": "stdio", "command": sys.executable})
        assert dup.status_code == 409
        bad_url = await client.post("/api/mcp-servers", json={"name": "bad-url-srv", "transport": "http", "url": "file:///etc/passwd"})
        assert bad_url.status_code == 400

        before_status = (await client.get(f"/api/mcp-servers/{sid}")).json()["last_status"]
        tr = await client.post(f"/api/mcp-servers/{sid}/test")
        assert tr.status_code == 200 and tr.json()["ok"] is True
        assert "echo" in [t["name"] for t in tr.json()["tools"]]
        after_status = (await client.get(f"/api/mcp-servers/{sid}")).json()["last_status"]
        assert after_status == before_status

        dt = await client.delete(f"/api/mcp-servers/{sid}")
        assert dt.status_code == 200 and dt.json()["deleted"] is True


async def test_profile_context_cap_validation_clean_400(session_factory, api_env):
    app = build_test_app(session_factory, llm_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post("/api/llm-profiles", json={"name": "ctxbad", "model": "m", "base_url": "http://127.0.0.1:12345/v1", "context_window_k": 4, "max_tokens": 4000})
        assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_profile"
        ok = await client.post("/api/llm-profiles", json={"name": "ctxok", "model": "m", "base_url": "http://127.0.0.1:12345/v1", "context_window_k": 4, "max_tokens": 3999})
        assert ok.status_code == 201
