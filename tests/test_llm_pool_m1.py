from __future__ import annotations

import asyncio
import json
import time

import pytest
from sqlalchemy import select

from mendicant.db.models import Engagement, LLMCallRecord, LLMProfile, LLMUsageEvent
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.evidence.artifacts import read_artifact_bytes
from mendicant.llm.pool import LLMProfilePool
from mendicant.llm.types import LLMError, UsageLimitExceeded
from mendicant.security.crypto import encrypt_value
from tests.support.mock_openai_server import MockLLMServer

pytestmark = pytest.mark.asyncio


@pytest.fixture
def pool_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", "t3-test-master-key-0123456789abcdef")
    monkeypatch.setenv("MENDICANT_ARTIFACT_DIR", str(tmp_path / "artifacts"))


async def _seed_profile(sf, pid, name, base_url, model, *, default=False, max_concurrent=1, ctx=None, max_tokens=512, key="sk-secret-profile-key-1234567890"):
    ct, nonce = encrypt_value(key, aad=f"llm_profile:{pid}:api_key")
    async def _w(session):
        session.add(
            LLMProfile(
                id=pid, name=name, provider="custom", provider_type="openai_compatible", protocol="openai",
                model=model, base_url=base_url, api_key_ciphertext=ct, api_key_nonce=nonce, api_key_last4="7890",
                is_default=default, enabled=True, max_concurrent=max_concurrent, context_window_k=ctx, max_tokens=max_tokens, timeout_s=5.0,
            )
        )
    await run_write_tx(sf, _w)
    return key


async def test_pool_failover_usage_artifacts_and_pinned_rule(session_factory, pool_env):
    with MockLLMServer() as srv:
        def responder(protocol, body):
            if body.get("model") == "model-a":
                return {"__status": 429, "__body": {"error": {"message": "rate limit"}}}
            return {"content": "from-model-b", "finish_reason": "stop"}

        srv.responder = responder
        pa = await _seed_profile(session_factory, "prof-a", "A", srv.base_url, "model-a", default=True)
        await _seed_profile(session_factory, "prof-b", "B", srv.base_url, "model-b")
        pool = LLMProfilePool(session_factory)
        try:
            res = await pool.complete(role="worker", messages=[{"role": "user", "content": "hello pool"}])
            assert res.profile_id == "prof-b" and res.content == "from-model-b"
            assert len(srv.requests) == 2

            async def _rows(session):
                recs = list((await session.execute(select(LLMCallRecord).order_by(LLMCallRecord.created_at.asc()))).scalars())
                uses = list((await session.execute(select(LLMUsageEvent))).scalars())
                req_b = await read_artifact_bytes(session, next(r for r in recs if r.status == "ok").request_artifact_id)
                res_b = await read_artifact_bytes(session, next(r for r in recs if r.status == "ok").response_artifact_id)
                return recs, uses, req_b, res_b

            recs, uses, req_b, res_b = await run_read_tx(session_factory, _rows)
            assert sorted(r.status for r in recs) == ["error", "ok"]
            assert sum(1 for u in uses if u.ok) == 1 and sum(1 for u in uses if not u.ok) == 1
            assert b"from-model-b" in res_b and pa.encode() not in req_b
            assert pa.encode() not in res_b

            n_before = len(srv.requests)
            with pytest.raises(LLMError):
                await pool.complete(role="worker", profile_id="prof-a", messages=[{"role": "user", "content": "pinned"}])
            assert len(srv.requests) == n_before + 1  # no failover on explicit pin
            assert srv.requests[-1]["body"]["model"] == "model-a"
        finally:
            await pool.aclose()


async def test_pool_budget_gate_blocks_before_http(session_factory, pool_env):
    with MockLLMServer() as srv:
        await _seed_profile(session_factory, "pb", "Budget", srv.base_url, "m-budget")
        eid = "task-budget-1"
        async def _w(session):
            session.add(Engagement(id=eid, name="budget-task", objective="test", rules_of_engagement="ro", token_budget=10, tokens_used=10, status="running", state_version=2))
        await run_write_tx(session_factory, _w)
        pool = LLMProfilePool(session_factory)
        try:
            with pytest.raises(UsageLimitExceeded):
                await pool.complete(role="worker", engagement_id=eid, messages=[{"role": "user", "content": "x"}])
            assert len(srv.requests) == 0
            eng = await run_read_tx(session_factory, lambda s: s.get(Engagement, eid))
            assert eng.status == "paused" and eng.status_reason == "budget_exhausted" and eng.state_version == 3
            async def _recs(session):
                return list((await session.execute(select(LLMCallRecord))).scalars())
            recs = await run_read_tx(session_factory, _recs)
            assert len(recs) == 1 and recs[0].status == "usage_limited"
        finally:
            await pool.aclose()


async def test_pool_context_compaction_and_uncompactable_overflow(session_factory, pool_env):
    with MockLLMServer() as srv:
        await _seed_profile(session_factory, "pc", "Ctx", srv.base_url, "m-ctx", ctx=2, max_tokens=900)
        pool = LLMProfilePool(session_factory)
        try:
            huge_tool = "A" * 20000
            res = await pool.complete(role="worker", messages=[{"role": "user", "content": "inspect"}, {"role": "tool", "tool_call_id": "t1", "content": huge_tool}])
            assert res.profile_id == "pc"
            sent_msgs = srv.requests[-1]["body"]["messages"]
            total_chars = sum(len(json.dumps(m)) for m in sent_msgs)
            assert total_chars < 8000

            n_before = len(srv.requests)
            with pytest.raises(LLMError) as ei:
                await pool.complete(role="worker", messages=[{"role": "user", "content": "q"}], system_prompt="S" * 20000)
            assert ei.value.kind == "context_overflow"
            assert len(srv.requests) == n_before
        finally:
            await pool.aclose()


async def test_pool_cancellation_during_http_and_semaphore(session_factory, pool_env):
    with MockLLMServer() as srv:
        def slow(protocol, body):
            time.sleep(0.4)
            return {"content": "slow done"}

        srv.responder = slow
        await _seed_profile(session_factory, "ps", "Slow", srv.base_url, "m-slow", max_concurrent=1)
        pool = LLMProfilePool(session_factory)
        try:
            ev1 = asyncio.Event()
            t1 = asyncio.create_task(pool.complete(role="worker", cancel_event=ev1, messages=[{"role": "user", "content": "one"}]))
            await asyncio.sleep(0.08)
            ev1.set()
            t0 = time.monotonic()
            with pytest.raises(LLMError) as ei:
                await t1
            assert ei.value.kind == "cancelled"
            assert time.monotonic() - t0 < 0.5

            ev2 = asyncio.Event()
            t_first = asyncio.create_task(pool.complete(role="worker", cancel_event=asyncio.Event(), messages=[{"role": "user", "content": "first"}]))
            await asyncio.sleep(0.05)
            t_second = asyncio.create_task(pool.complete(role="worker", cancel_event=ev2, messages=[{"role": "user", "content": "second"}]))
            await asyncio.sleep(0.05)
            ev2.set()
            with pytest.raises(LLMError) as ei2:
                await t_second
            assert ei2.value.kind == "cancelled"
            await t_first
        finally:
            await pool.aclose()
