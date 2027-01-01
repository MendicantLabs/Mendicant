"""Unit tests for the five shared inference protocol adapters (mock transport, no network)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from mendicant.inference.adapters.anthropic_messages import AnthropicMessagesAdapter
from mendicant.inference.adapters.ollama_native import OllamaNativeAdapter
from mendicant.inference.adapters.openai_chat import OpenAIChatAdapter
from mendicant.inference.adapters.openai_completions import OpenAICompletionsAdapter
from mendicant.inference.adapters.openai_responses import OpenAIResponsesAdapter
from mendicant.inference.registry import get_adapter, normalize_protocol
from mendicant.inference.types import AdapterProfile, InferenceRequest, ReasoningOptions
from mendicant.llm.types import LLMError

pytestmark = pytest.mark.asyncio


def _profile(proto: str, base: str, **kw: Any) -> AdapterProfile:
    return AdapterProfile(
        profile_id="p1",
        protocol=proto,
        base_url=base,
        model=kw.pop("model", "test-model"),
        api_key=kw.pop("api_key", None),
        **kw,
    )


async def test_registry_aliases_and_unknown_protocols_never_fall_back():
    assert normalize_protocol("openai") == "openai_chat"
    assert normalize_protocol("openai_compatible") == "openai_chat"
    assert normalize_protocol("anthropic") == "anthropic_messages"
    for key in ("openai_chat", "openai_responses", "openai_completions", "anthropic_messages", "ollama_native"):
        assert get_adapter(key).name == key
    for bad in ("unknown-proto", "litellm", "gemini", "", None):
        with pytest.raises(ValueError):
            normalize_protocol(bad)


async def test_openai_chat_serialization_reasoning_usage_and_extra_params():
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        seen.append(body)
        return httpx.Response(
            200,
            json={
                "model": "m-out",
                "choices": [{"message": {"content": "  <think>inline thought</think>Final answer", "reasoning_content": "field thought"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 3}},
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        adapter = OpenAIChatAdapter()
        ap = _profile("openai_chat", "https://api.example.com/v1", api_key="sk-secret-123456789012", extra_params={"top_p": 0.8})
        res = await adapter.complete(
            client, ap,
            InferenceRequest(messages=[{"role": "user", "content": "Hi"}], max_tokens=None, temperature=None, reasoning=ReasoningOptions(effort="high")),
            stream=False,
        )
        assert res.content == "Final answer"
        assert res.reasoning and "field thought" in res.reasoning and "inline thought" in res.reasoning
        assert res.input_tokens == 12 and res.output_tokens == 5 and res.cache_read_tokens == 3
        assert seen[0]["top_p"] == 0.8 and seen[0]["reasoning_effort"] == "high"
        assert "max_tokens" not in seen[0] and "temperature" not in seen[0]
        assert seen[0]["messages"][0] == {"role": "user", "content": "Hi"}

        # Reserved key in extra_params rejected before network
        bad = InferenceRequest(messages=[{"role": "user", "content": "Hi"}], extra_params={"model": "evil"})
        before = len(seen)
        with pytest.raises(LLMError, match="reserved"):
            await adapter.complete(client, ap, bad, stream=False)
        assert len(seen) == before

        # tool_choice capability validation on unknown shape
        with pytest.raises(LLMError):
            await adapter.complete(client, ap, InferenceRequest(messages=[{"role": "user", "content": "x"}], tool_choice=123), stream=False)


async def test_openai_chat_model_discovery_pagination():
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        if "after=" in str(request.url):
            return httpx.Response(200, json={"data": [{"id": "m-page2"}], "has_more": False})
        return httpx.Response(200, json={"data": [{"id": "m-page1"}], "has_more": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        models = await OpenAIChatAdapter().list_models(client, _profile("openai_chat", "https://api.example.com/v1"))
        assert [m.id for m in models] == ["m-page1", "m-page2"]
        assert len(urls) == 2 and "after=m-page1" in urls[1]


async def test_openai_responses_request_and_response_and_stream():
    seen_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        seen_bodies.append(body)
        assert str(request.url) == "https://api.openai.com/v1/responses"
        if body["stream"]:
            completed = {
                "model": "gpt-resp",
                "status": "completed",
                "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Done"}]}],
                "usage": {"input_tokens": 8, "output_tokens": 5, "input_tokens_details": {"cached_tokens": 2}, "output_tokens_details": {"reasoning_tokens": 3}},
            }
            raw = f"event: response.output_text.delta\ndata: {json.dumps({'type': 'response.output_text.delta', 'delta': 'Done'})}\n\n"
            raw += f"event: response.completed\ndata: {json.dumps({'type': 'response.completed', 'response': completed})}\n\n"
            return httpx.Response(200, content=raw.encode(), headers={"content-type": "text/event-stream"})
        return httpx.Response(
            200,
            json={
                "model": "gpt-resp",
                "status": "completed",
                "output": [
                    {"type": "function_call", "call_id": "call_abc", "name": "get_weather", "arguments": '{"city":"Rome"}'},
                ],
                "usage": {"input_tokens": 10, "output_tokens": 7, "input_tokens_details": {"cached_tokens": 1}, "output_tokens_details": {"reasoning_tokens": 4}},
            },
        )

    messages = [
        {"role": "assistant", "content": "checking", "tool_calls": [{"id": "call_prev", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_prev", "content": "prev result"},
    ]
    adapter = OpenAIResponsesAdapter()
    ap = _profile("openai_responses", "https://api.openai.com/v1", api_key="sk-test123456789012345")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res = await adapter.complete(
            client, ap,
            InferenceRequest(messages=messages, system_prompt="Be terse", max_tokens=None, reasoning=ReasoningOptions(effort="medium"), tools=[{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}], tool_choice="auto"),
            stream=False,
        )
        body = seen_bodies[0]
        assert body["instructions"] == "Be terse" and body["store"] is False
        assert "max_output_tokens" not in body
        assert body["reasoning"] == {"effort": "medium"}
        assert body["tools"][0]["type"] == "function" and body["tools"][0]["name"] == "get_weather"
        types = [i.get("type", i.get("role")) for i in body["input"]]
        assert "function_call" in types and "function_call_output" in types
        assert res.tool_calls[0].id == "call_abc" and res.tool_calls[0].arguments == {"city": "Rome"}
        assert res.cache_read_tokens == 1 and res.reasoning_tokens == 4 and res.output_tokens == 7

        pieces: list[str] = []

        async def on_delta(p: str) -> None:
            pieces.append(p)

        sr = await adapter.complete(client, ap, InferenceRequest(messages=[{"role": "user", "content": "hi"}]), on_delta=on_delta, stream=True)
        assert "".join(pieces) == "Done" and sr.content == "Done"


async def test_openai_completions_prompt_tools_and_fallbacks():
    bodies: list[dict[str, Any]] = []
    sent_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent_count
        sent_count += 1
        body = json.loads(request.content.decode())
        bodies.append(body)
        return httpx.Response(
            200,
            json={
                "model": "legacy-m",
                "choices": [{"text": '{"tool_calls":[{"name":"get_weather","arguments":{"city":"Paris"}}]}', "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 8},
            },
        )

    adapter = OpenAICompletionsAdapter()
    ap = _profile("openai_completions", "http://127.0.0.1:9000/v1")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # Forced tool_choice rejected before any HTTP
        with pytest.raises(LLMError, match="tool_choice"):
            await adapter.complete(client, ap, InferenceRequest(messages=[{"role": "user", "content": "x"}], tool_choice="required"), stream=False)
        assert sent_count == 0

        res = await adapter.complete(
            client, ap,
            InferenceRequest(
                messages=[{"role": "user", "content": "Weather?"}],
                max_tokens=None,
                tools=[{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}],
            ),
            stream=False,
        )
        assert bodies[0]["max_tokens"] == 1024  # documented protocol-required fallback
        assert str("http://127.0.0.1:9000/v1/completions") in (adapter.inference_url(ap.base_url))
        assert "Available tools:" in bodies[0]["prompt"]
        assert len(res.tool_calls) == 1 and res.tool_calls[0].name == "get_weather" and res.tool_calls[0].arguments == {"city": "Paris"}
        assert res.content == ""


async def test_anthropic_headers_thinking_validation_and_replay_and_discovery():
    captured_headers: list[dict[str, str]] = []
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(dict(request.headers))
        if request.method == "GET":
            assert str(request.url).startswith("https://api.anthropic.com/v1/models")
            return httpx.Response(200, json={"data": [{"id": "claude-x", "display_name": "Claude X"}], "has_more": False})
        body = json.loads(request.content.decode())
        bodies.append(body)
        return httpx.Response(
            200,
            json={
                "model": "claude-x",
                "stop_reason": "tool_use",
                "content": [
                    {"type": "thinking", "thinking": "step by step", "signature": "sig-abc"},
                    {"type": "tool_use", "id": "toolu_9", "name": "get_weather", "input": {"city": "Lima"}},
                ],
                "usage": {"input_tokens": 30, "output_tokens": 12, "cache_read_input_tokens": 5},
            },
        )

    adapter = AnthropicMessagesAdapter()
    ap = _profile("anthropic_messages", "https://api.anthropic.com", api_key="sk-ant-123456789012345")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # Thinking constraints rejected pre-HTTP
        with pytest.raises(LLMError, match="temperature"):
            await adapter.complete(
                client, ap,
                InferenceRequest(messages=[{"role": "user", "content": "x"}], temperature=0.5, max_tokens=5000, reasoning=ReasoningOptions(budget_tokens=2000)),
                stream=False,
            )
        assert not bodies

        res = await adapter.complete(
            client, ap,
            InferenceRequest(
                messages=[
                    {
                        "role": "assistant",
                        "content": "",
                        "reasoning_blocks": [{"type": "thinking", "thinking": "prior thought", "signature": "prior-sig"}],
                        "tool_calls": [{"id": "toolu_prev", "name": "f", "arguments": {}}],
                    },
                    {"role": "tool", "tool_call_id": "toolu_prev", "content": "ok"},
                ],
                max_tokens=None,
                temperature=None,
                reasoning=ReasoningOptions(budget_tokens=1024),
            ),
            stream=False,
        )
        sent = bodies[0]
        assert sent["max_tokens"] == 4096  # protocol-required fallback
        assert sent["thinking"] == {"type": "enabled", "budget_tokens": 1024}
        assert "temperature" not in sent
        first_assistant = sent["messages"][0]
        assert first_assistant["role"] == "assistant"
        assert first_assistant["content"][0]["type"] == "thinking"
        assert first_assistant["content"][0]["signature"] == "prior-sig"
        assert first_assistant["content"][-1]["type"] == "tool_use"
        assert captured_headers[0]["x-api-key"] == "sk-ant-123456789012345"
        assert "authorization" not in captured_headers[0]
        assert res.reasoning == "step by step" and res.reasoning_blocks[0]["signature"] == "sig-abc"
        assert res.tool_calls[0].name == "get_weather" and res.cache_read_tokens == 5

        models = await adapter.list_models(client, ap)
        assert [m.id for m in models] == ["claude-x"]


async def test_ollama_native_ndjson_tools_and_capability_rejection():
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).endswith("/api/chat")
        body = json.loads(request.content.decode())
        seen.append(body)
        lines = [
            {"model": "qwen", "done": False, "message": {"role": "assistant", "content": "", "thinking": "considering"}},
            {"model": "qwen", "done": False, "message": {"role": "assistant", "content": "Hello "}},
            {"model": "qwen", "done": True, "done_reason": "stop", "message": {"role": "assistant", "content": "world", "tool_calls": [{"function": {"name": "t1", "arguments": {"a": 1}}}]}, "prompt_eval_count": 21, "eval_count": 9},
        ]
        # Omit trailing newline to test final line handling
        raw = "\n".join(json.dumps(line) for line in lines)
        return httpx.Response(200, content=raw.encode(), headers={"content-type": "application/x-ndjson"})

    adapter = OllamaNativeAdapter()
    ap = _profile("ollama_native", "http://127.0.0.1:11434/v1", context_window_k=8)
    assert adapter.inference_url(ap.base_url) == "http://127.0.0.1:11434/api/chat"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(LLMError, match="tool_choice"):
            await adapter.complete(client, ap, InferenceRequest(messages=[{"role": "user", "content": "x"}], tool_choice="required"), stream=False)
        assert not seen

        deltas: list[str] = []

        async def on_d(p: str) -> None:
            deltas.append(p)

        res = await adapter.complete(
            client, ap,
            InferenceRequest(messages=[{"role": "user", "content": "Hi"}], max_tokens=None, reasoning=ReasoningOptions(effort="low")),
            on_delta=on_d, stream=True,
        )
        assert seen[0]["options"] == {"num_ctx": 8192}
        assert "num_predict" not in seen[0]["options"] and seen[0]["think"] is True
        assert "".join(deltas) == "Hello world" and res.content == "Hello world"
        assert res.reasoning == "considering"
        assert res.input_tokens == 21 and res.output_tokens == 9
        assert res.tool_calls[0].name == "t1" and res.tool_calls[0].arguments == {"a": 1}
