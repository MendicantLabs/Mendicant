"""Integration tests for unified pools, profile CRUD defects, discovery, and capabilities."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from mendicant.db.models import LLMProfile
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.llm.pool import LLMProfilePool
from mendicant.llm.types import LLMError
from tests.support import build_test_app
from tests.support.mock_inference_protocols import ProtocolMockServer

pytestmark = pytest.mark.asyncio


@pytest.fixture
def api_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", "unified-test-master-key-0123456789abcd")
    monkeypatch.setenv("MENDICANT_ARTIFACT_DIR", str(tmp_path / "artifacts"))


async def test_crud_editor_defects_and_auth_mutual_exclusion(session_factory, api_env):
    from mendicant.api.routers import llm as llm_router
    app = build_test_app(session_factory, llm_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # Create disabled profile with temperature set
        r = await client.post("/api/llm-profiles", json={
            "name": "edit-target",
            "model": "m1",
            "base_url": "http://127.0.0.1:9901/v1",
            "temperature": 0.7,
            "enabled": False,
            "api_key": "sk-stored-key-123456789012",
        })
        assert r.status_code == 201, r.text
        pid = r.json()["id"]
        assert r.json()["enabled"] is False and r.json()["auth_method"] == "api_key"

        # Omitting enabled on PATCH keeps disabled; clearing temperature with explicit null clears DB value
        rp = await client.patch(f"/api/llm-profiles/{pid}", json={"temperature": None, "name": "edit-renamed"})
        assert rp.status_code == 200, rp.text
        body = rp.json()
        assert body["enabled"] is False and body["temperature"] is None and body["name"] == "edit-renamed"

        # Explicit None on max_tokens/context_window_k also clears (not re-defaulted to 1024/32)
        await client.patch(f"/api/llm-profiles/{pid}", json={"max_tokens": 500, "context_window_k": 16})
        rp2 = await client.patch(f"/api/llm-profiles/{pid}", json={"max_tokens": None, "context_window_k": None, "max_concurrent": 0})
        assert rp2.status_code == 200
        assert rp2.json()["max_tokens"] is None and rp2.json()["context_window_k"] is None
        assert rp2.json()["max_concurrent"] == 0

        # Consistent create vs partial validation on merged cross-field cap
        await client.patch(f"/api/llm-profiles/{pid}", json={"context_window_k": 4})
        bad_merged = await client.patch(f"/api/llm-profiles/{pid}", json={"max_tokens": 4000})
        assert bad_merged.status_code == 400 and bad_merged.json()["error"]["code"] == "invalid_profile"
        bad_conc = await client.patch(f"/api/llm-profiles/{pid}", json={"max_concurrent": -1})
        assert bad_conc.status_code == 400

        # Auth mutual exclusion: env switch clears stored ciphertext; api_key switch clears env
        r_env = await client.patch(f"/api/llm-profiles/{pid}", json={"api_key_env": "MY_CUSTOM_ENV"})
        assert r_env.status_code == 200 and r_env.json()["api_key_env"] == "MY_CUSTOM_ENV"
        assert r_env.json()["has_api_key"] is False and r_env.json()["auth_method"] == "env"
        raw_env = await run_read_tx(session_factory, lambda s: s.get(LLMProfile, pid))
        assert raw_env.api_key_ciphertext is None and raw_env.api_key_nonce is None

        r_key = await client.patch(f"/api/llm-profiles/{pid}", json={"api_key": "sk-new-stored-key-987654321"})
        assert r_key.status_code == 200 and r_key.json()["api_key_env"] is None and r_key.json()["has_api_key"] is True
        assert "sk-new-stored-key" not in r_key.text

        both = await client.post("/api/llm-profiles", json={
            "name": "both-auth", "model": "m", "base_url": "http://127.0.0.1:9901/v1",
            "api_key": "sk-a-123456789012345", "api_key_env": "ENV_X",
        })
        assert both.status_code == 400
        bad_env_mode = await client.post("/api/llm-profiles", json={
            "name": "env-no-var", "model": "m", "base_url": "http://127.0.0.1:9901/v1",
            "auth_method": "env",
        })
        assert bad_env_mode.status_code == 400

        # Unknown / removed protocols rejected on both create and patch
        for proto in ("litellm", "gemini", "nonexistent"):
            ru = await client.post("/api/llm-profiles", json={
                "name": f"bad-{proto}", "model": "m", "base_url": "http://127.0.0.1:9901/v1", "protocol": proto,
            })
            assert ru.status_code == 400 and ru.json()["error"]["code"] == "invalid_profile"
            rup = await client.patch(f"/api/llm-profiles/{pid}", json={"protocol": proto})
            assert rup.status_code == 400

        # All 5 canonical protocols accepted and canonicalized
        for proto in ("openai_chat", "openai_responses", "openai_completions", "anthropic_messages", "ollama_native"):
            ok = await client.post("/api/llm-profiles", json={
                "name": f"canon-{proto}", "model": "m", "base_url": "http://127.0.0.1:9901", "protocol": proto,
            })
            assert ok.status_code == 201, ok.text
            assert ok.json()["protocol"] == proto
            assert ok.json()["timeout_s"] == 300.0 and ok.json()["max_concurrent"] == 0

        # Legacy alias normalized at write boundary
        legacy = await client.post("/api/llm-profiles", json={
            "name": "legacy-openai", "model": "m", "base_url": "http://127.0.0.1:9901/v1", "protocol": "openai",
        })
        assert legacy.status_code == 201 and legacy.json()["protocol"] == "openai_chat"


async def test_unsaved_test_and_safe_stored_key_reuse(session_factory, api_env):
    from mendicant.api.routers import llm as llm_router

    app = build_test_app(session_factory, llm_router)
    with ProtocolMockServer() as srv_a, ProtocolMockServer() as srv_b:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            stored_key = "sk-saved-secret-123456789012345"
            r = await client.post("/api/llm-profiles", json={
                "name": "saved-a",
                "model": "saved-model",
                "base_url": srv_a.base_url + "/v1",
                "protocol": "openai_chat",
                "api_key": stored_key,
            })
            pid = r.json()["id"]

            # Editor Test Connection with unsaved model + unsaved base_url (profile_id included for context)
            # must NOT silently use stored key on changed URL.
            blocked = await client.post("/api/llm-profiles/test", json={
                "profile_id": pid, "base_url": srv_b.base_url + "/v1", "model": "unsaved-model", "protocol": "openai_chat",
            })
            assert blocked.status_code == 400 and "Stored API credentials" in blocked.text

            # Supplying explicit unsaved key + unsaved model works and hits server B only.
            ok_b = await client.post("/api/llm-profiles/test", json={
                "profile_id": pid, "base_url": srv_b.base_url + "/v1", "model": "unsaved-model",
                "protocol": "openai_chat", "api_key": "sk-inline-new-999999999999", "max_tokens": None, "temperature": None,
            })
            assert ok_b.status_code == 200 and ok_b.json()["ok"] is True, ok_b.text
            chat_posts_b = [q for q in srv_b.requests if q["method"] == "POST" and q["path"].endswith("/chat/completions")]
            assert chat_posts_b and chat_posts_b[0]["body"]["model"] == "unsaved-model"
            assert chat_posts_b[0]["headers"].get("Authorization") == "Bearer sk-inline-new-999999999999"
            assert "max_tokens" not in chat_posts_b[0]["body"]
            assert len(srv_a.requests) == 0

            # Unsaved editor with unchanged base_url reuses stored encrypted key server-side and never leaks it.
            ok_a = await client.post("/api/llm-profiles/test", json={
                "profile_id": pid, "base_url": srv_a.base_url + "/v1", "model": "edited-model", "protocol": "openai_chat",
            })
            assert ok_a.status_code == 200 and ok_a.json()["ok"] is True and stored_key not in ok_a.text
            chat_posts_a = [q for q in srv_a.requests if q["method"] == "POST" and q["path"].endswith("/chat/completions")]
            assert chat_posts_a and chat_posts_a[0]["headers"].get("Authorization") == f"Bearer {stored_key}"

            # Saved profile card test uses saved config via /{id}/test with empty body.
            card_test = await client.post(f"/api/llm-profiles/{pid}/test", json={})
            assert card_test.status_code == 200 and card_test.json()["ok"] is True and card_test.json()["tool_calling_ok"] is True


async def test_discovery_independent_and_capabilities_and_redaction(session_factory, api_env):
    from mendicant.api.routers import llm as llm_router

    app = build_test_app(session_factory, llm_router)
    with ProtocolMockServer() as srv:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            # Unsaved discovery without model selection works
            r = await client.post("/api/llm-profiles/models", json={
                "base_url": srv.base_url + "/v1", "protocol": "openai_chat",
            })
            assert r.status_code == 200 and r.json()["ok"] is True, r.text
            assert set(r.json()["model_ids"]) == {"served-alpha", "served-beta"}
            assert r.json()["checked_at"]

            # Ollama native discovery hits /api/tags
            srv.served_model_ids = ["ollama-a", "ollama-b"]
            ro = await client.post("/api/llm-profiles/models", json={
                "base_url": srv.base_url, "protocol": "ollama_native",
            })
            assert ro.status_code == 200 and set(ro.json()["model_ids"]) == {"ollama-a", "ollama-b"}
            assert any(q["path"] == "/api/tags" for q in srv.requests)

            # Per-profile Refresh models route with stored key
            key = "sk-discovery-secret-123456789"
            pc = await client.post("/api/llm-profiles", json={
                "name": "disc-prof", "model": "served-alpha", "base_url": srv.base_url + "/v1", "api_key": key,
            })
            pid = pc.json()["id"]
            rc = await client.post(f"/api/llm-profiles/{pid}/models", json={})
            assert rc.status_code == 200 and rc.json()["ok"] is True and key not in rc.text
            get_calls = [q for q in srv.requests if q["method"] == "GET"]
            assert get_calls[-1]["headers"].get("Authorization") == f"Bearer {key}"

            # Error body containing key is redacted and never leaks secret
            srv.models_status = 401
            srv.models_error_body = f"bad key: {key} is invalid"
            r_err = await client.post(f"/api/llm-profiles/{pid}/models", json={})
            assert r_err.status_code == 200 and r_err.json()["ok"] is False
            assert key not in r_err.text and "<redacted>" in r_err.json()["error_redacted"]
            srv.models_status = 200

            # Capability probe distinguishes tri-state and does not assume support
            srv.served_model_ids = ["served-alpha", "served-beta"]
            cap = await client.post(f"/api/llm-profiles/{pid}/capabilities", json={"model": "served-alpha"})
            assert cap.status_code == 200 and cap.json()["ok"] is True
            caps = cap.json()["capabilities"]
            for k in ("model_listing", "streaming", "tool_calling", "tool_choice", "reasoning"):
                assert caps[k]["status"] in ("supported", "unsupported", "unknown")
            assert caps["tool_calling"]["status"] == "supported"


async def test_pool_concurrency_unlimited_capped_cancel_and_hot_reload(session_factory, api_env):
    def _insert(pid: str, max_conc: int, base: str) -> None:
        async def _w(s):
            s.add(LLMProfile(
                id=pid, name=pid, provider="custom", model="m", base_url=base, protocol="openai_chat",
                timeout_s=10.0, max_concurrent=max_conc, enabled=True, extra_params={},
            ))
        return _w

    with ProtocolMockServer(delay_s=0.15) as srv:
        for pid, mc in (("unlim", 0), ("cap1", 1)):
            await run_write_tx(session_factory, _insert(pid, mc, srv.base_url))

        pool = LLMProfilePool(session_factory)
        try:
            # Unlimited: 4 concurrent calls overlap
            srv.max_active = 0
            res = await asyncio.gather(*[
                pool.complete(role="worker", profile_id="unlim", messages=[{"role": "user", "content": f"hi {i}"}])
                for i in range(4)
            ])
            assert all(r.content == "CHAT_OK" for r in res)
            assert srv.max_active >= 2

            # Cap 1: calls serialize on server
            srv.max_active = 0
            await asyncio.gather(*[
                pool.complete(role="worker", profile_id="cap1", messages=[{"role": "user", "content": f"hi {i}"}])
                for i in range(3)
            ])
            assert srv.max_active == 1

            # Queued semaphore cancellation does not leak permit or deadlock later calls
            srv.delay_s = 0.35
            first = asyncio.create_task(pool.complete(role="worker", profile_id="cap1", messages=[{"role": "user", "content": "first"}]))
            await asyncio.sleep(0.05)
            cancel_ev = asyncio.Event()
            second = asyncio.create_task(pool.complete(role="worker", profile_id="cap1", messages=[{"role": "user", "content": "second"}], cancel_event=cancel_ev))
            await asyncio.sleep(0.05)
            cancel_ev.set()
            with pytest.raises(LLMError) as ei:
                await second
            assert ei.value.kind == "cancelled"
            await first
            srv.delay_s = 0.05
            third = await pool.complete(role="worker", profile_id="cap1", messages=[{"role": "user", "content": "third"}])
            assert third.content == "CHAT_OK"

            # Hot reload with concurrency change while a call is in flight does not release wrong semaphore
            srv.delay_s = 0.2
            inflight = asyncio.create_task(pool.complete(role="worker", profile_id="unlim", messages=[{"role": "user", "content": "inflight"}]))
            await asyncio.sleep(0.03)

            async def _chg(s):
                row = await s.get(LLMProfile, "unlim")
                row.max_concurrent = 2

            await run_write_tx(session_factory, _chg)
            await pool.reload_from_db()
            r_in = await inflight
            assert r_in.content == "CHAT_OK"
        finally:
            await pool.aclose()


async def test_pool_unknown_protocol_no_fallback_and_profile_precedence(session_factory, api_env):
    from mendicant.inference.registry import get_adapter

    with ProtocolMockServer() as srv:
        async def _seed(s):
            s.add(LLMProfile(
                id="legacy-openai-row", name="legacy-openai-row", provider="custom", model="m",
                base_url=srv.base_url, protocol="openai", timeout_s=300.0, max_concurrent=0, enabled=True,
                temperature=0.8, extra_params={"top_p": 0.77},
            ))
            s.add(LLMProfile(
                id="bad-proto-row", name="bad-proto-row", provider="custom", model="m",
                base_url=srv.base_url, protocol="weird-unknown-proto", timeout_s=300.0, max_concurrent=0, enabled=True,
            ))

        await run_write_tx(session_factory, _seed)
        pool = LLMProfilePool(session_factory)
        try:
            before = len(srv.requests)
            with pytest.raises(LLMError) as ei:
                await pool.complete(role="worker", profile_id="bad-proto-row", messages=[{"role": "user", "content": "hi"}])
            assert ei.value.kind == "bad_request" and "weird-unknown-proto" in str(ei.value)
            assert len(srv.requests) == before  # zero network call on unknown protocol

            # Legacy 'openai' row works via openai_chat with profile temperature and extra_params applied
            out = await pool.complete(role="worker", profile_id="legacy-openai-row", messages=[{"role": "user", "content": "hi"}])
            assert out.content == "CHAT_OK"
            posts = [q["body"] for q in srv.requests if q["method"] == "POST" and q["path"].endswith("/chat/completions")]
            assert posts[-1]["top_p"] == 0.77 and posts[-1]["temperature"] == 0.8
            assert "max_tokens" not in posts[-1]  # blank max_tokens truly omitted (no context window set)

            # Explicit request temperature override beats profile temperature; profile reasoning_effort omitted unless set
            await pool.complete(role="worker", profile_id="legacy-openai-row", messages=[{"role": "user", "content": "hi"}], temperature=0.25)
            posts2 = [q["body"] for q in srv.requests if q["method"] == "POST" and q["path"].endswith("/chat/completions")]
            assert posts2[-1]["temperature"] == 0.25
            assert get_adapter("openai").name == "openai_chat"
        finally:
            await pool.aclose()


async def test_secondary_pool_shared_adapter_and_priorities(session_factory, api_env):
    import httpx

    from mendicant.inference.registry import get_adapter
    from mendicant.inference.types import AdapterProfile, InferenceRequest
    from mendicant.providers.pool import LLMProfilePool as AgentPool, LLMProfileSpec, PRIORITY_WORKER
    from mendicant.providers.usage import UsageLimits, UsageLimitExceeded as WindowLimit

    def adapter_profile(spec):
        return AdapterProfile(
            profile_id=spec.id,
            protocol=spec.protocol or "openai_chat",
            base_url=spec.base_url or "",
            model=spec.model,
            timeout_s=spec.timeout_s,
            max_tokens=spec.max_tokens,
            context_window_k=spec.context_window_k,
            extra_params=spec.extra_params,
        )

    async def complete_messages(spec, messages):
        ap = adapter_profile(spec)
        adapter = get_adapter(ap.protocol)
        async with httpx.AsyncClient(follow_redirects=False) as client:
            return await adapter.complete(client, ap, InferenceRequest(messages=messages), stream=True)

    with ProtocolMockServer() as srv:
        spec = LLMProfileSpec(
            id="ag-ollama", name="ag-ollama", provider="ollama", model="m",
            base_url=srv.base_url, protocol="ollama_native", max_concurrent=0,
        )
        assert LLMProfileSpec(id="d", name="d", provider="ollama", model="m", base_url=srv.base_url).protocol == "ollama_native"
        assert LLMProfileSpec(id="e", name="e", provider="ollama", model="m", base_url=srv.base_url, protocol="openai_chat").protocol == "openai_chat"

        usage_events: list[dict[str, Any]] = []

        async def _hook(ev: dict[str, Any]) -> None:
            usage_events.append(ev)

        pool = AgentPool([spec], pool_id="pool-test", default_usage_hook=_hook, usage_limits=UsageLimits(max_calls_per_window=10))
        assert pool.status()["ag-ollama"]["waiters"] == 0
        text = await pool.call(
            lambda p: complete_messages(p, [{"role": "user", "content": "hello ollama"}]),
            priority=PRIORITY_WORKER, agent_name="pool-test", only_profile_id=spec.id,
        )
        # pool.call returns the adapter result; unwrap its text for this assertion.
        text_value = text.content if hasattr(text, "content") else str(text)
        assert "OLLAMA" in text_value

        spec_o = LLMProfileSpec(
            id="ag-openai", name="ag-openai", provider="openai", model="m",
            base_url=srv.base_url, protocol="openai_chat", max_concurrent=1,
        )
        pool2 = AgentPool([spec_o], pool_id="pool-test2", default_usage_hook=_hook, usage_limits=UsageLimits(max_calls_per_window=1))

        async def turn_call(messages):
            usage_box: dict[str, Any] = {}

            async def _run(profile):
                res = await complete_messages(profile, messages)
                usage_box.update({
                    "input_tokens": int(res.input_tokens or 0),
                    "output_tokens": int(res.output_tokens or 0),
                    "cached_tokens": int(res.cache_read_tokens or 0),
                    "cost_usd": res.cost_usd,
                })
                return res

            return await pool2.call(
                _run, priority=PRIORITY_WORKER, agent_name="worker",
                only_profile_id=spec_o.id,
                usage_extra=usage_box,
            )

        res = await turn_call([{"role": "user", "content": "hi"}])
        assert res.content.startswith("CHAT_") and res.input_tokens > 0
        assert any(ev.get("input_tokens", 0) > 0 for ev in usage_events)

        with pytest.raises(WindowLimit):
            await turn_call([{"role": "user", "content": "second"}])
