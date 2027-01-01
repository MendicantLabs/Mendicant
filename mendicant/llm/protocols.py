"""Compatibility wrappers delegating to the shared mendicant.inference adapters."""

from __future__ import annotations

from typing import Any, Callable

import httpx

from mendicant.inference.adapters.anthropic_messages import (
    AnthropicMessagesAdapter,
    anthropic_url,
)
from mendicant.inference.adapters.openai_chat import (
    OpenAIChatAdapter,
    openai_chat_url,
)
from mendicant.inference.registry import ANTHROPIC_MESSAGES, OPENAI_CHAT
from mendicant.inference.types import (
    InferenceRequest,
    ReasoningOptions,
    adapter_profile_from_obj,
)
from mendicant.llm.types import LLMCallResult

openai_url = openai_chat_url

__all__ = [
    "anthropic_url",
    "complete_anthropic",
    "complete_openai",
    "openai_url",
]


async def complete_openai(
    client: httpx.AsyncClient,
    *,
    profile: Any,
    messages: list[dict],
    tools: list[dict] | None = None,
    system_prompt: str | None = None,
    max_tokens: int | None = None,
    temperature: float | None = None,
    tool_choice: Any = None,
    cancel_event: Any = None,
    on_delta: Callable | None = None,
    stream: bool = False,
    reasoning: ReasoningOptions | None = None,
) -> LLMCallResult:
    adapter = OpenAIChatAdapter()
    ap = adapter_profile_from_obj(profile, OPENAI_CHAT)
    req = InferenceRequest(
        messages=messages,
        system_prompt=system_prompt,
        tools=tools,
        tool_choice=tool_choice,
        max_tokens=max_tokens,
        temperature=temperature,
        reasoning=reasoning,
    )
    return await adapter.complete(
        client, ap, req, on_delta=on_delta, cancel_event=cancel_event, stream=stream
    )


async def complete_anthropic(
    client: httpx.AsyncClient,
    *,
    profile: Any,
    messages: list[dict],
    tools: list[dict] | None = None,
    system_prompt: str | None = None,
    max_tokens: int | None = None,
    temperature: float | None = None,
    tool_choice: Any = None,
    cancel_event: Any = None,
    on_delta: Callable | None = None,
    stream: bool = False,
    reasoning: ReasoningOptions | None = None,
) -> LLMCallResult:
    adapter = AnthropicMessagesAdapter()
    ap = adapter_profile_from_obj(profile, ANTHROPIC_MESSAGES)
    req = InferenceRequest(
        messages=messages,
        system_prompt=system_prompt,
        tools=tools,
        tool_choice=tool_choice,
        max_tokens=max_tokens,
        temperature=temperature,
        reasoning=reasoning,
    )
    return await adapter.complete(
        client, ap, req, on_delta=on_delta, cancel_event=cancel_event, stream=stream
    )

