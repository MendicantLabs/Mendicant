"""OpenAI Responses API protocol adapter."""

from __future__ import annotations

import json
from typing import Any

import httpx

from mendicant.llm.types import LLMCallResult, LLMError, ToolInvocation
from mendicant.inference.adapters.base import ProtocolAdapter
from mendicant.inference.adapters.openai_chat import openai_models_url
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
    text_content,
)
from mendicant.inference.types import AdapterProfile, InferenceRequest, ModelInfo


def responses_url(base_url: str) -> str:
    base = (base_url or "").rstrip("/")
    if base.endswith("/responses"):
        return base
    if base.endswith("/chat/completions"):
        return base[: -len("/chat/completions")] + "/responses"
    return base + "/responses"


def _responses_input(messages: list[dict[str, Any]], system_prompt: str | None) -> tuple[str | None, list[dict[str, Any]]]:
    instructions: list[str] = [system_prompt] if system_prompt else []
    items: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role", "user")
        if role == "system":
            text = text_content(msg.get("content"))
            if text:
                instructions.append(text)
            continue
        if role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": str(msg.get("tool_call_id") or msg.get("tool_use_id") or ""),
                    "output": text_content(msg.get("content")),
                }
            )
            continue
        text = text_content(msg.get("content"))
        if role == "assistant":
            if text:
                items.append({"role": "assistant", "content": [{"type": "output_text", "text": text}]})
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                name = tc.get("name") or fn.get("name") or ""
                args = tc.get("arguments", fn.get("arguments", {}))
                raw_args = args if isinstance(args, str) else json.dumps(args or {})
                items.append(
                    {
                        "type": "function_call",
                        "call_id": str(tc.get("id") or ""),
                        "name": str(name),
                        "arguments": raw_args,
                    }
                )
            continue
        items.append({"role": "user", "content": [{"type": "input_text", "text": text}]})
    return ("\n\n".join(instructions) if instructions else None), items


def _responses_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    oa = normalize_openai_tools(tools)
    if not oa:
        return None
    out = []
    for t in oa:
        fn = t.get("function") or {}
        item: dict[str, Any] = {
            "type": "function",
            "name": fn.get("name") or "",
            "description": fn.get("description") or "",
            "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
        }
        out.append(item)
    return out or None


class OpenAIResponsesAdapter(ProtocolAdapter):
    name = "openai_responses"
    label = "OpenAI Responses"
    reserved_body_keys = frozenset({"model", "input", "stream", "tools"})

    @property
    def capabilities(self) -> dict[str, Any]:
        return {
            "native_tools": True,
            "prompt_tools": False,
            "forced_tool_choice": True,
            "named_tool_choice": True,
            "tool_choice_none": True,
            "reasoning_effort": True,
            "reasoning_budget": False,
            "thinking_replay": False,
            "streaming": True,
        }

    def inference_url(self, base_url: str) -> str:
        return responses_url(base_url)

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
            parse_tool_choice(req.tool_choice)
        except ValueError as exc:
            raise LLMError(str(exc), kind="bad_request") from exc
        if req.reasoning and req.reasoning.budget_tokens is not None:
            raise LLMError(
                "openai_responses uses reasoning_effort rather than budget_tokens; use extra_params for server-specific fields",
                kind="bad_request",
            )

    def serialize_request(
        self, profile: AdapterProfile, req: InferenceRequest, *, stream: bool
    ) -> dict[str, Any]:
        instructions, input_items = _responses_input(req.messages, req.system_prompt)
        body: dict[str, Any] = {
            "model": profile.model,
            "input": input_items,
            "stream": bool(stream),
            "store": False,
        }
        if instructions:
            body["instructions"] = instructions
        rtools = _responses_tools(req.tools)
        if rtools:
            body["tools"] = rtools
        max_tokens = req.max_tokens if req.max_tokens is not None else profile.max_tokens
        temperature = req.temperature if req.temperature is not None else profile.temperature
        if max_tokens is not None:
            body["max_output_tokens"] = max_tokens
        if temperature is not None:
            body["temperature"] = temperature
        if req.top_p is not None:
            body["top_p"] = req.top_p
        mode, name = parse_tool_choice(req.tool_choice)
        if mode in ("auto", "required", "none"):
            body["tool_choice"] = mode
        elif mode == "named":
            body["tool_choice"] = {"type": "function", "name": name}
        if req.reasoning and req.reasoning.effort:
            body["reasoning"] = {"effort": req.reasoning.effort}
        return merge_extra_params(
            body, profile.extra_params, req.extra_params, reserved=self.reserved_body_keys
        )

    def parse_response(self, data: dict[str, Any], profile: AdapterProfile) -> LLMCallResult:
        texts: list[str] = []
        reasoning_texts: list[str] = []
        calls: list[ToolInvocation] = []
        for idx, item in enumerate(data.get("output") or []):
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "function_call":
                args, raw_str, parse_err = parse_args(item.get("arguments", "{}"))
                calls.append(
                    ToolInvocation(
                        id=str(item.get("call_id") or item.get("id") or f"call_{idx}"),
                        name=str(item.get("name") or ""),
                        arguments=args,
                        raw_arguments=raw_str,
                        parse_error=parse_err,
                    )
                )
            elif itype == "message":
                for part in item.get("content") or []:
                    if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                        texts.append(str(part.get("text") or ""))
            elif itype == "reasoning":
                for part in item.get("summary") or []:
                    if isinstance(part, dict) and part.get("text"):
                        reasoning_texts.append(str(part["text"]))
        usage = data.get("usage") or {}
        details_in = usage.get("input_tokens_details") or {}
        details_out = usage.get("output_tokens_details") or {}
        status = str(data.get("status") or "completed")
        inc = data.get("incomplete_details") or {}
        finish = "stop"
        if status == "incomplete":
            finish = "length" if "max_output_tokens" in str(inc.get("reason") or "") else "incomplete"
        elif calls:
            finish = "tool_calls"
        reasoning_tokens = details_out.get("reasoning_tokens")
        return LLMCallResult(
            content="".join(texts),
            tool_calls=calls,
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            cache_read_tokens=int(details_in.get("cached_tokens") or 0),
            cost_usd=float(usage["cost"]) if isinstance(usage.get("cost"), (int, float)) else None,
            model=str(data.get("model") or profile.model),
            profile_id=profile.profile_id,
            finish_reason=finish,
            reasoning="\n".join(reasoning_texts) or None,
            reasoning_tokens=int(reasoning_tokens) if reasoning_tokens is not None else None,
        )

    async def parse_stream(
        self,
        resp: httpx.Response,
        profile: AdapterProfile,
        *,
        on_delta: Any = None,
        cancel_event: Any = None,
    ) -> LLMCallResult:
        pieces: list[str] = []
        final_response: dict[str, Any] | None = None
        async for ev in aiter_sse_events(resp, cancel_event):
            etype = ev.get("type")
            if etype == "response.output_text.delta":
                piece = str(ev.get("delta") or "")
                if piece:
                    pieces.append(piece)
                    await emit_delta(on_delta, piece)
            elif etype == "response.completed" or etype == "response.incomplete":
                candidate = ev.get("response")
                if isinstance(candidate, dict):
                    final_response = candidate
            elif etype == "response.failed":
                failed = ev.get("response") or {}
                err = failed.get("error") or ev.get("error") or {}
                raise LLMError(
                    f"Responses stream failed: {json.dumps(err, default=str)[:300]}",
                    kind="bad_request",
                )
        if final_response is not None:
            result = self.parse_response(final_response, profile)
            if not result.content and pieces:
                result.content = "".join(pieces)
            return result
        return LLMCallResult(
            content="".join(pieces),
            model=profile.model,
            profile_id=profile.profile_id,
            finish_reason="stop",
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
        try:
            return await super().complete(
                client, profile, req, on_delta=on_delta, cancel_event=cancel_event, stream=stream
            )
        except LLMError as exc:
            if stream and exc.status_code in (400, 404, 405, 501):
                body = self.serialize_request(profile, req, stream=False)
                try:
                    return await self._post_nonstream(client, profile, body, cancel_event=cancel_event)
                except HTTPFailure as fe:
                    raise_http_error(fe.status, fe.body, profile.api_key)
            raise

    async def list_models(
        self, client: httpx.AsyncClient, profile: AdapterProfile, *, timeout_s: float = 30.0
    ) -> list[ModelInfo]:
        from mendicant.inference.adapters.openai_chat import OpenAIChatAdapter

        return await OpenAIChatAdapter().list_models(client, profile, timeout_s=timeout_s)
