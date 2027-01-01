from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from mendicant.api.routers import mcp_tools as mcp_router
from mendicant.llm.types import ToolInvocation
from mendicant.tools.gate import ToolGate
from mendicant.tools.runtime import RealToolRuntime
from tests.support import build_test_app

pytestmark = pytest.mark.asyncio


@pytest.fixture
def ct_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", "t3-test-master-key-0123456789abcdef")
    monkeypatch.setenv("MENDICANT_ARTIFACT_DIR", str(tmp_path / "artifacts"))
    return tmp_path


async def test_custom_tools_api_validation_dry_run_and_no_shell_injection(session_factory, ct_env):
    app = build_test_app(session_factory, mcp_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        bad = await client.post("/api/custom-tools", json={"name": "bad", "description": "d", "executable": "echo", "argv_template": ["{missing_param}"], "input_schema": {"type": "object", "properties": {}}})
        assert bad.status_code == 400
        assert "missing_param" in str(bad.json()["error"]["details"]["undeclared"])

        bad_exe = await client.post("/api/custom-tools", json={"name": "badexe", "description": "d", "executable": "sh -c", "argv_template": [], "input_schema": {"type": "object", "properties": {}}})
        assert bad_exe.status_code == 400

        good = await client.post("/api/custom-tools", json={"name": "echo_ct", "description": "echo args safely", "executable": "echo", "argv_template": ["--", "{payload}"], "input_schema": {"type": "object", "properties": {"payload": {"type": "string"}}, "required": ["payload"]}})
        assert good.status_code == 201, good.text
        ct_id = good.json()["id"]

        marker = ct_env / "PWNED_CT"
        payload = f"hello; touch {marker} && $(id)"
        dry = await client.post(f"/api/custom-tools/{ct_id}/test", json={"dry_run": True, "sample_args": {"payload": payload}})
        assert dry.status_code == 200 and dry.json()["dry_run"] is True and dry.json()["shell"] is False
        assert dry.json()["argv"] == ["echo", "--", payload] and not marker.exists()

        unconfirmed = await client.post(f"/api/custom-tools/{ct_id}/test", json={"dry_run": False, "confirmed": False})
        assert unconfirmed.status_code == 400

        policy = SimpleNamespace()
        async def _eval(**kw):
            return SimpleNamespace(allowed=True, requires_approval=False, reason="ok", safety_class="local_write", category="custom", blocked_by_scope=False)
        policy.evaluate = _eval
        rt = RealToolRuntime(session_factory, allow_local_executor=True)
        gate = ToolGate(session_factory, runtime=rt, policy_gate=policy)
        res = await gate.invoke(ToolInvocation(id="ct1", name="custom__echo_ct", arguments={"payload": payload}), context=SimpleNamespace(engagement_id=None, intent_id=None, scope=SimpleNamespace(allows=lambda t: True), mode="auto", revision=1, block_unreviewed_skills=False))
        assert not res.is_error, res.content
        assert payload in res.content and not marker.exists()

        # Skills trust API changes trust visible in skills list
        tr = await client.post("/api/skills/custom__echo_ct/trust", json={"trust": "reviewed"})
        assert tr.status_code == 200 and tr.json()["trust"] == "reviewed"
        skills = (await client.get("/api/skills", params={"q": "echo_ct"})).json()
        match = [s for s in skills["items"] if s["name"] == "custom__echo_ct"]
        assert match and match[0]["trust"] == "reviewed"

        qtr = await client.post("/api/skills/custom__echo_ct/trust", json={"trust": "quarantined"})
        assert qtr.status_code == 200
        from mendicant.tools.quarantine import is_tool_quarantined

        assert await is_tool_quarantined(session_factory, "custom__echo_ct") is True
