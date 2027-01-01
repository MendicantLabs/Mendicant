from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from mendicant.llm.protocols import complete_anthropic, complete_openai
from mendicant.llm.types import LLMError
from tests.support.mock_openai_server import MockLLMServer

pytestmark = pytest.mark.asyncio


@pytest.fixture
def master_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", "t3-test-master-key-0123456789abcdef")
    monkeypatch.setenv("MENDICANT_ARTIFACT_DIR", str(tmp_path / "artifacts"))


async def test_openai_nonstream_tool_calls_and_malformed(master_env):
    with MockLLMServer() as srv:
        srv.enqueue_openai(
            {
                "content": "Using tools",
                "tool_calls": [
                    {"id": "call_a", "name": "bash", "arguments": {"command": "echo hi"}},
                    {"id": "call_b", "name": "bash", "raw_arguments": "{bad json"},
                ],
                "finish_reason": "tool_calls",
            }
        )
        prof = SimpleNamespace(base_url=srv.base_url, model="m1", api_key="sk-testsecretkey123456789", timeout_s=10, max_tokens=256)
        async with httpx.AsyncClient(follow_redirects=False) as client:
            res = await complete_openai(client, profile=prof, messages=[{"role": "user", "content": "go"}])
        assert res.content == "Using tools"
        assert res.tool_calls[0].arguments == {"command": "echo hi"}
        assert res.tool_calls[1].parse_error
        assert res.tool_calls[1].raw_arguments == "{bad json"
        assert res.input_tokens == 14 and res.output_tokens == 9
        assert srv.requests[0]["had_authorization"] is True


async def test_openai_sse_fragmented_tool_calls_and_delta(master_env):
    with MockLLMServer() as srv:
        srv.enqueue_openai(
            {
                "content": "Checking output",
                "tool_calls": [{"id": "call_xyz", "name": "http_request", "arguments": {"url": "http://example.test/a", "method": "GET"}}],
                "finish_reason": "tool_calls",
            }
        )
        prof = SimpleNamespace(base_url=srv.base_url, model="m1", api_key="", timeout_s=10, max_tokens=256)
        pieces: list[str] = []

        async def on_delta(p):
            pieces.append(p)
            await asyncio.sleep(0)

        async with httpx.AsyncClient(follow_redirects=False) as client:
            res = await complete_openai(client, profile=prof, messages=[{"role": "user", "content": "stream"}], stream=True, on_delta=on_delta)
        assert "".join(pieces) == "Checking output" and len(pieces) >= 3
        assert res.content == "Checking output"
        assert len(res.tool_calls) == 1
        assert res.tool_calls[0].id == "call_xyz"
        assert res.tool_calls[0].arguments == {"url": "http://example.test/a", "method": "GET"}
        assert res.input_tokens == 14


async def test_openai_stream_400_fallbacks(master_env):
    with MockLLMServer() as srv:
        def responder(protocol, body):
            if body.get("stream"):
                if "stream_options" in body:
                    return {"__status": 400, "__body": {"error": {"message": "stream_options unsupported"}}}
                return {"__status": 400, "__body": {"error": {"message": "streaming unsupported"}}}
            return {"content": "NON_STREAM_OK", "finish_reason": "stop"}

        srv.responder = responder
        prof = SimpleNamespace(base_url=srv.base_url, model="m1", api_key=None, timeout_s=10, max_tokens=256)
        async with httpx.AsyncClient(follow_redirects=False) as client:
            res = await complete_openai(client, profile=prof, messages=[{"role": "user", "content": "hi"}], stream=True)
        assert res.content == "NON_STREAM_OK"
        assert [r["body"].get("stream") for r in srv.requests] == [True, True, False]

    with MockLLMServer() as srv:
        def generic_400(protocol, body):
            if body.get("stream"):
                return {"__status": 400, "__body": {"error": {"message": "stream disabled"}}}
            return {"content": "FALLBACK_OK"}

        srv.responder = generic_400
        prof = SimpleNamespace(base_url=srv.base_url, model="m1", api_key=None, timeout_s=10, max_tokens=256)
        async with httpx.AsyncClient(follow_redirects=False) as client:
            res = await complete_openai(client, profile=prof, messages=[{"role": "user", "content": "hi"}], stream=True)
        assert res.content == "FALLBACK_OK"
        assert len(srv.requests) == 2


async def test_error_kinds_and_api_key_redaction(master_env):
    with MockLLMServer() as srv:
        key = "sk-super-private-key-abcdef123456"
        prof = SimpleNamespace(base_url=srv.base_url, model="m1", api_key=key, timeout_s=2, max_tokens=64)
        srv.fail_next(400, "maximum context length exceeded")
        srv.fail_next(401, f"bad key {key}")
        srv.fail_next(503, "upstream unavailable")
        srv.fail_next(429, "rate limited")
        async with httpx.AsyncClient(follow_redirects=False) as client:
            for expected, status in (("context_overflow", 400), ("auth", 401), ("server", 503), ("rate_limit", 429)):
                with pytest.raises(LLMError) as ei:
                    await complete_openai(client, profile=prof, messages=[{"role": "user", "content": "x"}], stream=False)
                assert ei.value.kind == expected
                assert ei.value.status_code == status
                assert key not in str(ei.value)


async def test_anthropic_nonstream_stream_and_alternation(master_env):
    with MockLLMServer() as srv:
        srv.enqueue_anthropic({"content": [{"type": "text", "text": "hello "}, {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "Rome"}}], "stop_reason": "tool_use"})
        srv.enqueue_anthropic({"content": "Recovered", "tool_calls": [{"id": "toolu_2", "name": "bash", "arguments": {"command": "id"}}], "stop_reason": "tool_use"})
        srv.enqueue_anthropic({"content": [{"type": "tool_use", "id": "toolu_3", "name": "bash", "input": {"command": "whoami && uname"}}], "stop_reason": "tool_use"})
        prof = SimpleNamespace(base_url=srv.base_url, model="claude-test", api_key="sk-ant-testkey1234567890", max_tokens=1024, timeout_s=10)
        messages = [
            {"role": "system", "content": "You are scoped."},
            {"role": "user", "content": "Start"},
            {"role": "assistant", "content": "Calling", "tool_calls": [{"id": "prev_1", "name": "bash", "arguments": {"command": "pwd"}}]},
            {"role": "tool", "tool_call_id": "prev_1", "content": "out-1"},
            {"role": "tool", "tool_call_id": "prev_0", "content": "out-0"},
            {"role": "user", "content": "Continue"},
        ]
        tools = [{"type": "function", "function": {"name": "bash", "description": "Run", "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}}]
        async with httpx.AsyncClient(follow_redirects=False) as client:
            r1 = await complete_anthropic(client, profile=prof, messages=messages, tools=tools, system_prompt="Extra system", tool_choice={"type": "function", "function": {"name": "bash"}})
            assert r1.tool_calls[0].arguments == {"city": "Rome"}
            body1 = srv.requests[-1]["body"]
            user_tool_msgs = [m for m in body1["messages"] if m["role"] == "user" and any(b.get("type") == "tool_result" for b in m["content"])]
            assert len(user_tool_msgs) == 1
            trs = [b for b in user_tool_msgs[0]["content"] if b["type"] == "tool_result"]
            assert [b["tool_use_id"] for b in trs] == ["prev_1", "prev_0"]
            roles = [m["role"] for m in body1["messages"]]
            assert all(roles[i] != roles[i + 1] for i in range(len(roles) - 1))
            assert "Extra system" in body1["system"] and "You are scoped." in body1["system"]
            assert body1["max_tokens"] > 0 and body1["tools"][0]["input_schema"]["type"] == "object"
            assert body1["tool_choice"] == {"type": "tool", "name": "bash"}

            r2 = await complete_anthropic(client, profile=prof, messages=[{"role": "user", "content": "hi"}], tools=tools, stream=True)
            assert r2.content == "Recovered"
            assert r2.tool_calls[0].arguments == {"command": "id"}

            deltas = []
            r3 = await complete_anthropic(client, profile=prof, messages=[{"role": "user", "content": "stream tool"}], tools=tools, stream=True, on_delta=lambda p: deltas.append(p))
            assert r3.tool_calls[0].arguments == {"command": "whoami && uname"}
            assert r3.tool_calls[0].parse_error is None
