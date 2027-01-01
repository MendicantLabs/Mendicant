"""OpenAI Chat Completions protocol adapter (also used by external LiteLLM gateways)."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

import httpx

from mendicant.llm.types import LLMCallResult, LLMError, ToolInvocation
from mendicant.inference.adapters.base import ProtocolAdapter
from mendicant.inference.http_common import (
    HTTPFailure,
    aiter_sse_events,
    clean_secret_key,
    check_cancel,
    emit_delta,
    merge_extra_params,
    normalize_openai_tools,
    openai_messages,
    parse_args,
    parse_tool_choice,
    raise_http_error,
    split_think_tags,
    text_content,
    transport_exception,
    validate_llm_url,
)
from mendicant.inference.types import AdapterProfile, InferenceRequest, ModelInfo


def openai_chat_url(base_url: str) -> str:
    base = (base_url or "").rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def openai_models_url(base_url: str) -> str:
    base = (base_url or "").rstrip("/")
    for suffix in ("/chat/completions", "/responses", "/completions"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    return base + "/models"


def openai_usage(data: dict[str, Any]) -> tuple[int, int, int, float | None]:
    usage = data.get("usage") or {}
    if not isinstance(usage, dict):
        usage = {}
    details = usage.get("prompt_tokens_details") or {}
    cached = 0
    if isinstance(details, dict):
        cached = int(details.get("cached_tokens") or 0)
    cached = cached or int(usage.get("cached_tokens") or 0)
    cost = data.get("cost", usage.get("cost"))
    cost_usd = float(cost) if isinstance(cost, (int, float)) else None
    return (
        int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0),
        int(usage.get("completion_tokens") or usage.get("output_tokens") or 0),
        cached,
        cost_usd,
    )


def _reasoning_effort(req: InferenceRequest) -> str | None:
    if not req.reasoning or req.reasoning.is_empty():
        return None
    if req.reasoning.budget_tokens is not None:
        raise LLMError(
            "openai_chat supports reasoning_effort; put server-specific token budgets in extra_params",
            kind="bad_request",
        )
    return req.reasoning.effort


class OpenAIChatAdapter(ProtocolAdapter):
    name = "openai_chat"
    label = "OpenAI Chat Completions"
    reserved_body_keys = frozenset({"model", "messages", "stream"})

    @property
    def capabilities(self) -> dict[str, Any]:
        return {
            "native_tools": True,
            "prompt_tools": True,
            "forced_tool_choice": True,
            "named_tool_choice": True,
            "tool_choice_none": True,
            "reasoning_effort": True,
            "reasoning_budget": False,
            "thinking_replay": False,
            "streaming": True,
            "reasoning_content_field": True,
        }

    def inference_url(self, base_url: str) -> str:
        return openai_chat_url(base_url)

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
            _reasoning_effort(req)
        except LLMError:
            raise
        except ValueError as exc:
            raise LLMError(str(exc), kind="bad_request") from exc

    def serialize_request(
        self, profile: AdapterProfile, req: InferenceRequest, *, stream: bool
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": profile.model,
            "messages": openai_messages(req.messages, req.system_prompt),
            "stream": bool(stream),
        }
        oa_tools = normalize_openai_tools(req.tools)
        if oa_tools:
            body["tools"] = oa_tools
        max_tokens = req.max_tokens if req.max_tokens is not None else profile.max_tokens
        temperature = req.temperature if req.temperature is not None else profile.temperature
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        if temperature is not None:
            body["temperature"] = temperature
        if req.top_p is not None:
            body["top_p"] = req.top_p
        if req.stop is not None:
            body["stop"] = req.stop
        if req.tool_choice is not None:
            body["tool_choice"] = req.tool_choice
        effort = _reasoning_effort(req)
        if effort:
            body["reasoning_effort"] = effort
        return merge_extra_params(
            body, profile.extra_params, req.extra_params, reserved=self.reserved_body_keys
        )

    def parse_response(self, data: dict[str, Any], profile: AdapterProfile) -> LLMCallResult:
        choices = data.get("choices") or []
        first = choices[0] if choices and isinstance(choices[0], dict) else {}
        message = first.get("message") or {}
        calls: list[ToolInvocation] = []
        for idx, raw_tc in enumerate(message.get("tool_calls") or []):
            fn = raw_tc.get("function") or {}
            args, raw_str, parse_err = parse_args(fn.get("arguments", "{}"))
            calls.append(
                ToolInvocation(
                    id=str(raw_tc.get("id") or f"call_{idx}"),
                    name=str(fn.get("name") or ""),
                    arguments=args,
                    raw_arguments=raw_str,
                    parse_error=parse_err,
                )
            )
        tin, tout, cached, cost = openai_usage(data)
        visible, inline_reasoning = split_think_tags(text_content(message.get("content")))
        rc = message.get("reasoning_content")
        parts = [str(p) for p in (str(rc) if rc else "", inline_reasoning or "") if p]
        return LLMCallResult(
            content=visible,
            tool_calls=calls,
            input_tokens=tin,
            output_tokens=tout,
            cache_read_tokens=cached,
            cost_usd=cost,
            model=str(data.get("model") or profile.model),
            profile_id=profile.profile_id,
            finish_reason=str(first.get("finish_reason") or "stop"),
            reasoning="\n".join(parts) if parts else None,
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
        reasoning_pieces: list[str] = []
        acc: dict[int, dict[str, str]] = {}
        usage_data: dict = {}
        finish_reason = ""
        model = profile.model
        async for chunk in aiter_sse_events(resp, cancel_event):
            if chunk.get("error"):
                import json

                raise_http_error(500, json.dumps(chunk["error"]).encode(), profile.api_key)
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
            delta = choice.get("delta") or {}
            rpiece = delta.get("reasoning_content")
            if isinstance(rpiece, str) and rpiece:
                reasoning_pieces.append(rpiece)
            content_piece = text_content(delta.get("content"))
            if content_piece:
                pieces.append(content_piece)
                await emit_delta(on_delta, content_piece)
            for entry in delta.get("tool_calls") or []:
                if not isinstance(entry, dict):
                    continue
                index = int(entry.get("index", 0) or 0)
                slot = acc.setdefault(index, {"id": "", "name": "", "arguments": ""})
                incoming_id = entry.get("id")
                if incoming_id:
                    incoming_id = str(incoming_id)
                    if not slot["id"]:
                        slot["id"] = incoming_id
                    elif incoming_id != slot["id"] and incoming_id not in slot["id"]:
                        slot["id"] += incoming_id
                fn = entry.get("function") or {}
                name_part = fn.get("name")
                if name_part:
                    name_part = str(name_part)
                    if not slot["name"]:
                        slot["name"] = name_part
                    elif slot["name"] != name_part and not slot["name"].endswith(name_part):
                        slot["name"] += name_part
                arg_part = fn.get("arguments")
                if isinstance(arg_part, str) and arg_part:
                    slot["arguments"] += arg_part

        calls: list[ToolInvocation] = []
        for index in sorted(acc):
            entry = acc[index]
            args, raw_str, parse_err = parse_args(entry.get("arguments") or "{}")
            calls.append(
                ToolInvocation(
                    id=entry.get("id") or f"call_{index}",
                    name=entry.get("name") or "",
                    arguments=args,
                    raw_arguments=raw_str,
                    parse_error=parse_err,
                )
            )
        tin, tout, cached, cost = openai_usage(usage_data)
        visible, inline_reasoning = split_think_tags("".join(pieces))
        rparts = reasoning_pieces + ([inline_reasoning] if inline_reasoning else [])
        return LLMCallResult(
            content=visible,
            tool_calls=calls,
            input_tokens=tin,
            output_tokens=tout,
            cache_read_tokens=cached,
            cost_usd=cost,
            model=model,
            profile_id=profile.profile_id,
            finish_reason=finish_reason or ("tool_calls" if calls else "stop"),
            reasoning="\n".join(p for p in rparts if p) or None,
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
        check_cancel(cancel_event)
        self.validate_config(profile)
        self.validate_request(req)
        try:
            if not stream:
                body = self.serialize_request(profile, req, stream=False)
                return await self._post_nonstream(client, profile, body, cancel_event=cancel_event)

            async def _stream_attempt(with_stream_options: bool) -> LLMCallResult:
                body = self.serialize_request(profile, req, stream=True)
                if with_stream_options:
                    body["stream_options"] = {"include_usage": True}
                return await self._post_stream(
                    client, profile, body, on_delta=on_delta, cancel_event=cancel_event
                )

            try:
                return await _stream_attempt(True)
            except HTTPFailure as exc:
                if exc.status == 400 and b"stream_options" in exc.body.lower():
                    try:
                        return await _stream_attempt(False)
                    except HTTPFailure as exc2:
                        if exc2.status not in (400, 404, 405, 501):
                            raise_http_error(exc2.status, exc2.body, profile.api_key)
                        body = self.serialize_request(profile, req, stream=False)
                        return await self._post_nonstream(
                            client, profile, body, cancel_event=cancel_event
                        )
                if exc.status in (400, 404, 405, 501):
                    body = self.serialize_request(profile, req, stream=False)
                    return await self._post_nonstream(
                        client, profile, body, cancel_event=cancel_event
                    )
                raise_http_error(exc.status, exc.body, profile.api_key)
        except HTTPFailure as exc:
            raise_http_error(exc.status, exc.body, profile.api_key)
        except LLMError:
            raise
        except Exception as exc:
            raise transport_exception(exc, self.label, profile.api_key) from exc

    async def list_models(
        self, client: httpx.AsyncClient, profile: AdapterProfile, *, timeout_s: float = 30.0
    ) -> list[ModelInfo]:
        url = validate_llm_url(self.discovery_url(profile.base_url))
        headers = self.build_headers(profile, for_models=True)
        headers["Cache-Control"] = "no-cache"
        out: dict[str, ModelInfo] = {}
        cursor: str | None = None
        visited: set[str] = set()
        for _ in range(20):
            page_url = url + (f"?{urlencode({'after': cursor})}" if cursor else "")
            data = await self._get_json(client, page_url, headers, profile, timeout_s)
            items = data.get("data") or []
            last_id: str | None = None
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, str) and item:
                        out[item] = ModelInfo(id=item)
                        last_id = item
                    elif isinstance(item, dict) and item.get("id"):
                        mid = str(item["id"])
                        ctx = item.get("context_window") or item.get("max_context_length")
                        label = item.get("display_name") or item.get("name") or None
                        out[mid] = ModelInfo(
                            id=mid,
                            label=str(label) if label and label != mid else None,
                            context_window=int(ctx) if isinstance(ctx, (int, float)) and ctx > 0 else None,
                        )
                        last_id = mid
            if not data.get("has_more") or not last_id or last_id in visited:
                break
            visited.add(last_id)
            cursor = last_id
        return list(out.values())
