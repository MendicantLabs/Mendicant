from __future__ import annotations

import asyncio
import time

import pytest

from mendicant.llm.pool import LLMProfilePool
from mendicant.llm.turn_runner import ToolDispatchResult, TurnRunner
from tests.test_llm_pool_m1 import _seed_profile
from tests.support.mock_openai_server import MockLLMServer

pytestmark = pytest.mark.asyncio


@pytest.fixture
def tr_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", "t3-test-master-key-0123456789abcdef")
    monkeypatch.setenv("MENDICANT_ARTIFACT_DIR", str(tmp_path / "artifacts"))


def _tools():
    return [{"type": "function", "function": {"name": "echo_tool", "description": "echo", "parameters": {"type": "object", "properties": {"x": {"type": "string"}}}}}]


async def test_turn_runner_two_tools_real_loop(session_factory, tr_env):
    with MockLLMServer() as srv:
        await _seed_profile(session_factory, "tr1", "TR1", srv.base_url, "m-tr")
        srv.enqueue_openai({"content": "doing", "tool_calls": [{"id": "call_1", "name": "echo_tool", "arguments": {"x": "a"}}, {"id": "call_2", "name": "echo_tool", "arguments": {"x": "b"}}], "finish_reason": "tool_calls"})
        srv.enqueue_openai({"content": "FINAL_SUMMARY", "finish_reason": "stop"})
        pool = LLMProfilePool(session_factory)
        seen = []
        sunk = []

        async def disp(inv, **kw):
            seen.append(inv.id)
            return ToolDispatchResult(content="ok-" + inv.arguments["x"])

        runner = TurnRunner(pool, tool_dispatcher=disp, event_sink=lambda ev: sunk.append(ev["type"]))
        try:
            events = [ev async for ev in runner.run(role="worker", system_prompt="sys", messages=[{"role": "user", "content": "go"}], tools=_tools())]
        finally:
            await pool.aclose()
        types = [e["type"] for e in events]
        assert types.count("tool_started") == 2 and types.count("tool_finished") == 2
        assert types[-1] == "turn_completed"
        assert types.index("tool_finished") > types.index("tool_started")
        final = events[-1]
        assert final["content"] == "FINAL_SUMMARY" and final["tool_calls_made"] == 2
        assert seen == ["call_1", "call_2"]
        assert sunk == types
        tool_msgs = [m for m in srv.requests[1]["body"]["messages"] if m.get("role") == "tool"]
        assert [m["tool_call_id"] for m in tool_msgs] == ["call_1", "call_2"]


async def test_turn_runner_malformed_duplicate_cap_and_steer(session_factory, tr_env):
    with MockLLMServer() as srv:
        await _seed_profile(session_factory, "tr2", "TR2", srv.base_url, "m-tr2")
        srv.enqueue_openai({"content": "", "tool_calls": [{"id": "bad1", "name": "echo_tool", "raw_arguments": "{bad"}]})
        srv.enqueue_openai({"content": "fixed after malformed"})
        pool = LLMProfilePool(session_factory)
        calls = []

        async def disp(inv):
            calls.append(inv.id)
            return ToolDispatchResult(content="should not run for bad json")

        runner = TurnRunner(pool, tool_dispatcher=disp)
        try:
            out = await runner.run_collect(role="worker", system_prompt="", messages=[{"role": "user", "content": "u"}], tools=_tools())
            assert out["content"] == "fixed after malformed"
            assert calls == []
            assert any(m.get("role") == "tool" and m.get("tool_call_id") == "bad1" for m in srv.requests[1]["body"]["messages"])

            # Duplicate failing signature refused once
            srv.enqueue_openai({"tool_calls": [{"id": "d1", "name": "echo_tool", "arguments": {"x": "same"}}]})
            srv.enqueue_openai({"tool_calls": [{"id": "d2", "name": "echo_tool", "arguments": {"x": "same"}}]})
            srv.enqueue_openai({"content": "stopped duplicating"})
            fail_calls = []

            async def fail_disp(inv):
                fail_calls.append(inv.arguments)
                return ToolDispatchResult(content="boom", is_error=True)

            r2 = TurnRunner(pool, tool_dispatcher=fail_disp)
            out2 = await r2.run_collect(role="worker", system_prompt="", messages=[{"role": "user", "content": "u2"}], tools=_tools())
            assert out2["content"] == "stopped duplicating" and len(fail_calls) == 1

            # max_tool_calls cap
            def inf(protocol, body):
                return {"tool_calls": [{"id": f"inf_{len(body['messages'])}", "name": "echo_tool", "arguments": {"x": "y"}}]}

            srv.responder = inf
            count = []

            async def ok_disp(inv):
                count.append(1)
                return "ok"

            r3 = TurnRunner(pool, tool_dispatcher=ok_disp)
            out3 = await r3.run_collect(role="worker", system_prompt="", messages=[{"role": "user", "content": "loop"}], tools=_tools(), max_tool_calls=3)
            assert out3["finish_reason"] == "max_tool_calls" and len(count) == 3

            # Operator steering live during tool dispatch
            srv.responder = None
            srv.enqueue_openai({"tool_calls": [{"id": "s1", "name": "echo_tool", "arguments": {"x": "q"}}]})
            srv.enqueue_openai({"content": "steered summary"})
            q = asyncio.Queue()
            q.put_nowait("prioritize host 10.10.0.9")
            steer_events = []

            async def steer_disp(inv):
                q.put_nowait("also check 10.10.0.10")
                return "done"

            r4 = TurnRunner(pool, tool_dispatcher=steer_disp)
            async for ev in r4.run(role="worker", system_prompt="", messages=[{"role": "user", "content": "initial"}], tools=_tools(), operator_messages=q):
                steer_events.append(ev)
            assert sum(1 for e in steer_events if e["type"] == "operator_steer") == 2
            last_req_msgs = srv.requests[-1]["body"]["messages"]
            joined = " ".join(str(m.get("content")) for m in last_req_msgs if m.get("role") == "user")
            assert "prioritize host 10.10.0.9" in joined and "also check 10.10.0.10" in joined

            # Cancel inside tool dispatcher
            ev = asyncio.Event()
            srv.enqueue_openai({"tool_calls": [{"id": "c1", "name": "echo_tool", "arguments": {"x": "z"}}]})

            async def cancel_disp(inv):
                ev.set()
                return "did one"

            r5 = TurnRunner(pool, tool_dispatcher=cancel_disp)
            types5 = [e["type"] async for e in r5.run(role="worker", system_prompt="", messages=[{"role": "user", "content": "cancel"}], tools=_tools(), cancel_event=ev)]
            assert types5[-1] == "turn_cancelled"
        finally:
            await pool.aclose()


async def test_turn_runner_streaming_deltas_forwarded_live(session_factory, tr_env):
    with MockLLMServer() as srv:
        await _seed_profile(session_factory, "tr3", "TR3", srv.base_url, "m-tr3")
        srv.stream_delay_s = 0.03
        srv.enqueue_openai({"content": "AlphaBetaGammaDeltaEpsilonZeta"})
        pool = LLMProfilePool(session_factory)
        runner = TurnRunner(pool, tool_dispatcher=lambda inv: "unused")
        first_delta_t = None
        last_delta_t = None
        delta_count = 0
        completed_t = None
        try:
            async for ev in runner.run(role="main_agent", system_prompt="", messages=[{"role": "user", "content": "stream please"}], tools=[]):
                if ev["type"] == "assistant_delta":
                    if first_delta_t is None:
                        first_delta_t = time.time()
                    last_delta_t = time.time()
                    delta_count += 1
                elif ev["type"] == "turn_completed":
                    completed_t = time.time()
        finally:
            srv.stream_delay_s = 0.0
            await pool.aclose()
        assert delta_count >= 3
        assert completed_t is not None and last_delta_t <= completed_t
        # First delta arrived well before server finished sending the last chunk.
        assert first_delta_t is not None and first_delta_t < srv.last_chunk_at - 0.05
