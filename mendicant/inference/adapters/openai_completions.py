"""OpenAI Legacy Text Completions protocol adapter."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

from mendicant.llm.types import LLMCallResult, LLMError, ToolInvocation
from mendicant.inference.adapters.base import ProtocolAdapter
from mendicant.inference.adapters.openai_chat import openai_models_url, openai_usage
from mendicant.inference.http_common import (
    HTTPFailure,
    aiter_sse_events,
    clean_secret_key,
    emit_delta,
    merge_extra_params,
    normalize_openai_tools,
    parse_args,
    parse_tool_choice,
    raise_http_error,
    split_think_tags,
    text_content,
    transport_exception,
    validate_llm_url,
)
from mendicant.inference.types import (
    AdapterProfile,
    InferenceRequest,
    LEGACY_COMPLETIONS_FALLBACK_MAX_TOKENS,
    ModelInfo,
)


def completions_url(base_url: str) -> str:
    base = (base_url or "").rstrip("/")
    if base.endswith("/chat/completions"):
        return base[: -len("/chat/completions")] + "/completions"
    if base.endswith("/completions"):
        return base
    return base + "/completions"


def _flatten_prompt(messages: list[dict[str, Any]], system_prompt: str | None) -> str:
    parts: list[str] = []
    if system_prompt:
        parts.append(f"System: {system_prompt}")
    for msg in messages:
        role = msg.get("role", "user")
        if role == "tool":
            label = "Tool result"
        elif role == "system":
            label = "System"
        elif role == "assistant":
            label = "Assistant"
        else:
            label = "User"
        text = text_content(msg.get("content"))
        calls = msg.get("tool_calls") or []
        if calls:
            wire_names = []
            for tc in calls:
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                wire_names.append(str(tc.get("name") or fn.get("name") or "tool"))
            text = (text + "\n" if text else "") + f"[Called tools: {', '.join(wire_names)}]"
        parts.append(f"{label}: {text}")
    parts.append("Assistant:")
    return "\n\n".join(parts)


def _tool_prompt_block(tools: list[dict[str, Any]] | None) -> str:
    oa = normalize_openai_tools(tools) or []
    schemas = [
        {
            "name": (t.get("function") or {}).get("name"),
            "description": (t.get("function") or {}).get("description") or "",
            "parameters": (t.get("function") or {}).get("parameters") or {"type": "object"},
        }
        for t in oa
    ]
    return (
        "You may call a tool by responding with ONLY a JSON object of the form "
        '{"tool_calls":[{"name":"<tool_name>","arguments":{...}}]}. '
        "If no tool is needed, respond in plain text without JSON.\nAvailable tools:\n"
        + json.dumps(schemas, ensure_ascii=False)
        + "\n\n"
    )


def _extract_tool_json(text: str, tools: list[dict[str, Any]] | None) -> tuple[str, list[ToolInvocation], str | None]:
    known = {
        str((t.get("function") or {}).get("name") or t.get("name") or "")
        for t in (tools or [])
    }
    known.discard("")
    stripped = text.strip()
    candidates = [stripped]
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, flags=re.DOTALL)
    candidates = fenced + candidates
    first_brace = stripped.find("{")
    last_brace = stripped.rfind("}")
    if first_brace >= 0 and last_brace > first_brace:
        candidates.append(stripped[first_brace : last_brace + 1])
    for cand in candidates:
        try:
            parsed = json.loads(cand)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        raw_calls = parsed.get("tool_calls")
        if isinstance(parsed.get("name"), str) and not isinstance(raw_calls, list):
            raw_calls = [parsed]
        if not isinstance(raw_calls, list):
            continue
        calls: list[ToolInvocation] = []
        for idx, rc in enumerate(raw_calls):
            if not isinstance(rc, dict) or str(rc.get("name") or "") not in known:
                calls = []
                break
            args, raw_str, perr = parse_args(rc.get("arguments", rc.get("parameters", {})))
            calls.append(
                ToolInvocation(
                    id=str(rc.get("id") or f"call_{idx}"),
                    name=str(rc.get("name")),
                    arguments=args,
                    raw_arguments=raw_str,
                    parse_error=perr,
                )
            )
        if calls:
            return "", calls, None
    visible, reasoning = split_think_tags(text)
    return visible, [], reasoning


class OpenAICompletionsAdapter(ProtocolAdapter):
    name = "openai_completions"
    label = "OpenAI Legacy Completions"
    reserved_body_keys = frozenset({"model", "prompt", "stream"})

    @property
    def capabilities(self) -> dict[str, Any]:
        return {
            "native_tools": False,
            "prompt_tools": True,
            "forced_tool_choice": False,
            "named_tool_choice": False,
            "tool_choice_none": True,
            "reasoning_effort": False,
            "reasoning_budget": False,
            "thinking_replay": False,
            "streaming": True,
        }

    def inference_url(self, base_url: str) -> str:
        return completions_url(base_url)

    def discovery_url(self, base_url: str) -> str:
        return openai_models_url(base_url)

    def build_headers(self, profile: AdapterProfile, *, for_models: bool = False) -> dict[str, str]:
        headers = {"content-type": "application/json"}
        key = clean_secret_key(profile.api_key)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def validate_request(self, req: InferenceRequest) -> None:
        super().validate_request(req)
        try:
            mode, _ = parse_tool_choice(req.tool_choice)
        except ValueError as exc:
            raise LLMError(str(exc), kind="bad_request") from exc
        if mode in ("required", "named"):
            raise LLMError(
                "openai_completions has no native forced tool_choice; omit tool_choice or use auto for prompt-based tool mode",
                kind="bad_request",
            )
        if req.reasoning and not req.reasoning.is_empty():
            raise LLMError(
                "openai_completions does not support reasoning parameters",
                kind="bad_request",
            )

    def _prompt_tool_mode(self, req: InferenceRequest) -> bool:
        mode, _ = parse_tool_choice(req.tool_choice)
        return bool(req.tools) and mode != "none"

    def serialize_request(
        self, profile: AdapterProfile, req: InferenceRequest, *, stream: bool
    ) -> dict[str, Any]:
        prompt = _flatten_prompt(req.messages, req.system_prompt)
        if self._prompt_tool_mode(req):
            prompt = _tool_prompt_block(req.tools) + prompt
        body: dict[str, Any] = {"model": profile.model, "prompt": prompt, "stream": bool(stream)}
        mt = req.max_tokens if req.max_tokens is not None else profile.max_tokens
        body["max_tokens"] = (
            int(mt) if mt is not None else LEGACY_COMPLETIONS_FALLBACK_MAX_TOKENS
        )
        temperature = req.temperature if req.temperature is not None else profile.temperature
        if temperature is not None:
            body["temperature"] = temperature
        if req.top_p is not None:
            body["top_p"] = req.top_p
        if req.stop is not None:
            body["stop"] = req.stop
        return merge_extra_params(
            body, profile.extra_params, req.extra_params, reserved=self.reserved_body_keys
        )

    def parse_response(self, data: dict[str, Any], profile: AdapterProfile) -> LLMCallResult:
        # Kept compatible with callers that use parse_response for non-prompt-tool payloads;
        # complete() overrides via _parse_with_tools when tools were supplied.
        return self._parse_with_tools(data, profile, None, None)

    def _parse_with_tools(
        self, data: dict[str, Any], profile: AdapterProfile, tools: list[dict[str, Any]] | None, req_tool_choice: Any
    ) -> LLMCallResult:
        choices = data.get("choices") or []
        first = choices[0] if choices and isinstance(choices[0], dict) else {}
        raw_text = str(first.get("text") or "")
        mode, _ = parse_tool_choice(req_tool_choice)
        use_tools = bool(tools) and mode != "none"
        if use_tools:
            visible, calls, reasoning = _extract_tool_json(raw_text, tools)
            content = visible
        else:
            content, reasoning = split_think_tags(raw_text)
            calls = []
        tin, tout, cached, cost = openai_usage(data)
        return LLMCallResult(
            content=content,
            tool_calls=calls,
            input_tokens=tin,
            output_tokens=tout,
            cache_read_tokens=cached,
            cost_usd=cost,
            model=str(data.get("model") or profile.model),
            profile_id=profile.profile_id,
            finish_reason=str(first.get("finish_reason") or ("tool_calls" if calls else "stop")),
            reasoning=reasoning,
        )

    async def complete(
        self,
        client: httpx.AsyncClient,
        profile: AdapterProfile,
        req: InferenceRequest,
        *,
        on_delta: Any = None,
        cancel_event: Any = None,
        stream: bool = True,
    ) -> LLMCallResult:
        self.validate_config(profile)
        self.validate_request(req)
        tools = req.tools if self._prompt_tool_mode(req) else None
        try:
            if not stream:
                body = self.serialize_request(profile, req, stream=False)
                url = validate_llm_url(self.inference_url(profile.base_url))
                resp = await client.post(
                    url,
                    json=body,
                    headers=self.build_headers(profile),
                    timeout=float(profile.timeout_s or 300.0),
                )
                if resp.status_code >= 400:
                    raise HTTPFailure(resp.status_code, resp.content)
                data = resp.json()
                return self._parse_with_tools(data, profile, tools, req.tool_choice)

            url = validate_llm_url(self.inference_url(profile.base_url))
            pieces: list[str] = []
            usage_data: dict[str, Any] = {}
            finish_reason = ""
            model = profile.model
            async with client.stream(
                "POST",
                url,
                json=self.serialize_request(profile, req, stream=True),
                headers=self.build_headers(profile),
                timeout=float(profile.timeout_s or 300.0),
            ) as resp:
                if resp.status_code >= 400:
                    raise HTTPFailure(resp.status_code, await resp.aread())
                async for chunk in aiter_sse_events(resp, cancel_event):
                    if chunk.get("usage"):
                        usage_data = chunk
                    if chunk.get("model"):
                        model = str(chunk["model"])
                    choices = chunk.get("choices") or []
                    if not choices or not isinstance(choices[0], dict):
                        continue
                    choice = choices[0]
                    if choice.get("finish_reason"):
                        finish_reason = str(choice["finish_reason"])
                    piece = str(choice.get("text") or "")
                    if piece:
                        pieces.append(piece)
                        if not tools:
                            await emit_delta(on_delta, piece)
            full_text = "".join(pieces)
            if tools:
                visible, calls, reasoning = _extract_tool_json(full_text, tools)
                content = visible
                if content:
                    await emit_delta(on_delta, content)
            else:
                content, reasoning = split_think_tags(full_text)
                calls = []
            tin, tout, cached, cost = openai_usage(usage_data)
            return LLMCallResult(
                content=content,
                tool_calls=calls,
                input_tokens=tin,
                output_tokens=tout,
                cache_read_tokens=cached,
                cost_usd=cost,
                model=model,
                profile_id=profile.profile_id,
                finish_reason=finish_reason or ("tool_calls" if calls else "stop"),
                reasoning=reasoning,
            )
        except HTTPFailure as exc:
            raise_http_error(exc.status, exc.body, profile.api_key)
        except LLMError:
            raise
        except Exception as exc:
            raise transport_exception(exc, self.label, profile.api_key) from exc

    async def parse_stream(
        self,
        resp: httpx.Response,
        profile: AdapterProfile,
        *,
        on_delta: Any = None,
        cancel_event: Any = None,
    ) -> LLMCallResult:
        pieces: list[str] = []
        usage_data: dict[str, Any] = {}
        finish_reason = ""
        model = profile.model
        async for chunk in aiter_sse_events(resp, cancel_event):
            if chunk.get("usage"):
                usage_data = chunk
            if chunk.get("model"):
                model = str(chunk["model"])
            choices = chunk.get("choices") or []
            if not choices or not isinstance(choices[0], dict):
                continue
            choice = choices[0]
            if choice.get("finish_reason"):
                finish_reason = str(choice["finish_reason"])
            piece = str(choice.get("text") or "")
            if piece:
                pieces.append(piece)
                await emit_delta(on_delta, piece)
        content, reasoning = split_think_tags("".join(pieces))
        tin, tout, cached, cost = openai_usage(usage_data)
        return LLMCallResult(
            content=content,
            tool_calls=[],
            input_tokens=tin,
            output_tokens=tout,
            cache_read_tokens=cached,
            cost_usd=cost,
            model=model,
            profile_id=profile.profile_id,
            finish_reason=finish_reason or "stop",
            reasoning=reasoning,
        )

    async def list_models(
        self, client: httpx.AsyncClient, profile: AdapterProfile, *, timeout_s: float = 30.0
    ) -> list[ModelInfo]:
        from mendicant.inference.adapters.openai_chat import OpenAIChatAdapter

        return await OpenAIChatAdapter().list_models(client, profile, timeout_s=timeout_s)
