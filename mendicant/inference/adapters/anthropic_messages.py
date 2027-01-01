"""Anthropic Messages protocol adapter."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlencode

import httpx

from mendicant.llm.types import LLMCallResult, LLMError, ToolInvocation
from mendicant.inference.adapters.base import ProtocolAdapter
from mendicant.inference.http_common import (
    HTTPFailure,
    aiter_sse_events,
    clean_secret_key,
    emit_delta,
    merge_extra_params,
    parse_args,
    parse_tool_choice,
    raise_http_error,
    split_think_tags,
    text_content,
    transport_exception,
    validate_llm_url,
)
from mendicant.inference.types import (
    ANTHROPIC_FALLBACK_MAX_TOKENS,
    AdapterProfile,
    InferenceRequest,
    ModelInfo,
)
from mendicant.inference.registry import ANTHROPIC_MESSAGES


def anthropic_url(base_url: str) -> str:
    base = (base_url or "").rstrip("/")
    if base.endswith("/messages"):
        return base
    if base.endswith("/v1"):
        return base + "/messages"
    return base + "/v1/messages"


def anthropic_models_url(base_url: str) -> str:
    base = (base_url or "").rstrip("/")
    if base.endswith("/messages"):
        return base[: -len("/messages")] + "/models"
    if base.endswith("/v1"):
        return base + "/models"
    return base + "/v1/models"


def _blocks_for_content(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, list):
        blocks: list[dict] = []
        for block in content:
            if isinstance(block, str):
                if block:
                    blocks.append({"type": "text", "text": block})
            elif isinstance(block, dict):
                if block.get("type") == "text" and block.get("text"):
                    blocks.append({"type": "text", "text": str(block["text"])})
                elif block.get("type") in ("image", "document"):
                    blocks.append(dict(block))
        return blocks or [{"type": "text", "text": ""}]
    return [{"type": "text", "text": text_content(content)}]


def anthropic_messages_body(
    messages: list[dict[str, Any]], system_prompt: str | None
) -> tuple[str | None, list[dict[str, Any]]]:
    system_parts: list[str] = []
    if system_prompt:
        system_parts.append(system_prompt)
    out: list[dict[str, Any]] = []

    def _push(role: str, blocks: list[dict]) -> None:
        if not blocks:
            return
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": list(blocks)})

    idx = 0
    while idx < len(messages):
        msg = messages[idx]
        role = msg.get("role", "user")
        if role == "system":
            text = text_content(msg.get("content"))
            if text:
                system_parts.append(text)
            idx += 1
            continue
        if role == "assistant":
            blocks: list[dict] = []
            for rb in msg.get("reasoning_blocks") or []:
                if isinstance(rb, dict) and rb.get("type") in ("thinking", "redacted_thinking"):
                    blocks.append(dict(rb))
            text = text_content(msg.get("content"))
            if text:
                blocks.append({"type": "text", "text": text})
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                name = tc.get("name") or fn.get("name") or ""
                raw_args = tc.get("arguments", fn.get("arguments", {}))
                if isinstance(raw_args, str):
                    try:
                        parsed_args = json.loads(raw_args or "{}")
                    except json.JSONDecodeError:
                        parsed_args = {}
                else:
                    parsed_args = raw_args or {}
                if not isinstance(parsed_args, dict):
                    parsed_args = {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(tc.get("id") or ""),
                        "name": str(name),
                        "input": parsed_args,
                    }
                )
            _push("assistant", blocks)
            idx += 1
            continue
        if role == "tool":
            results: list[dict] = []
            while idx < len(messages) and messages[idx].get("role") == "tool":
                tm = messages[idx]
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": str(tm.get("tool_call_id") or tm.get("tool_use_id") or ""),
                        "content": text_content(tm.get("content")),
                    }
                )
                idx += 1
            _push("user", results)
            continue
        blocks = _blocks_for_content(msg.get("content"))
        if blocks == [{"type": "text", "text": ""}] and out and out[-1]["role"] == "user":
            blocks = []
        _push("user", blocks)
        idx += 1
    system = "\n\n".join(system_parts) if system_parts else None
    return system, out


def _anthropic_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    if not tools:
        return None
    out: list[dict] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
            fn = tool["function"]
            out.append(
                {
                    "name": fn.get("name") or "",
                    "description": fn.get("description") or "",
                    "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
                }
            )
        elif "name" in tool:
            out.append(
                {
                    "name": tool.get("name") or "",
                    "description": tool.get("description") or "",
                    "input_schema": tool.get("input_schema")
                    or tool.get("parameters")
                    or {"type": "object", "properties": {}},
                }
            )
    return out or None


def _anthropic_choice(tool_choice: Any) -> dict[str, Any] | None:
    mode, name = parse_tool_choice(tool_choice)
    if mode is None:
        return None
    if mode == "auto":
        return {"type": "auto"}
    if mode == "required":
        return {"type": "any"}
    if mode == "none":
        return {"type": "none"}
    if mode == "named":
        return {"type": "tool", "name": name}
    return None


class AnthropicMessagesAdapter(ProtocolAdapter):
    name = ANTHROPIC_MESSAGES
    label = "Anthropic Messages"
    reserved_body_keys = frozenset({"model", "messages", "max_tokens", "stream"})

    @property
    def capabilities(self) -> dict[str, Any]:
        return {
            "native_tools": True,
            "prompt_tools": True,
            "forced_tool_choice": True,
            "named_tool_choice": True,
            "tool_choice_none": True,
            "reasoning_effort": False,
            "reasoning_budget": True,
            "thinking_replay": True,
            "streaming": True,
        }

    def inference_url(self, base_url: str) -> str:
        return anthropic_url(base_url)

    def discovery_url(self, base_url: str) -> str:
        return anthropic_models_url(base_url)

    def build_headers(self, profile: AdapterProfile, *, for_models: bool = False) -> dict[str, str]:
        headers = {"content-type": "application/json", "anthropic-version": "2023-06-01"}
        key = clean_secret_key(profile.api_key)
        if key:
            headers["x-api-key"] = key
        return headers

    def validate_request(self, req: InferenceRequest) -> None:
        super().validate_request(req)
        try:
            _anthropic_choice(req.tool_choice)
        except ValueError as exc:
            raise LLMError(str(exc), kind="bad_request") from exc

    def _validate_thinking(
        self, profile: AdapterProfile, req: InferenceRequest, max_tokens: int, temperature: float | None
    ) -> dict[str, Any] | None:
        if not req.reasoning or req.reasoning.is_empty():
            return None
        budget = req.reasoning.budget_tokens
        if budget is None:
            raise LLMError(
                "anthropic_messages requires reasoning_budget_tokens when reasoning is configured (effort levels are not a Messages API budget)",
                kind="bad_request",
            )
        if max_tokens <= budget:
            raise LLMError(
                f"max_tokens ({max_tokens}) must be greater than reasoning_budget_tokens ({budget})",
                kind="bad_request",
            )
        if temperature is not None and float(temperature) != 1.0:
            raise LLMError(
                "Anthropic extended thinking requires temperature=1 or blank (provider default); omit temperature",
                kind="bad_request",
            )
        return {"type": "enabled", "budget_tokens": int(budget)}

    def serialize_request(
        self, profile: AdapterProfile, req: InferenceRequest, *, stream: bool
    ) -> dict[str, Any]:
        system, converted = anthropic_messages_body(req.messages, req.system_prompt)
        mt = req.max_tokens if req.max_tokens is not None else profile.max_tokens
        eff_max = int(mt) if mt is not None else ANTHROPIC_FALLBACK_MAX_TOKENS
        temperature = req.temperature if req.temperature is not None else profile.temperature
        thinking = self._validate_thinking(profile, req, eff_max, temperature)
        body: dict[str, Any] = {
            "model": profile.model,
            "messages": converted,
            "max_tokens": eff_max,
            "stream": bool(stream),
        }
        if system:
            body["system"] = system
        a_tools = _anthropic_tools(req.tools)
        if a_tools:
            body["tools"] = a_tools
        if thinking is not None:
            body["thinking"] = thinking
        elif temperature is not None:
            body["temperature"] = temperature
        a_choice = _anthropic_choice(req.tool_choice)
        if a_choice is not None:
            body["tool_choice"] = a_choice
        return merge_extra_params(
            body, profile.extra_params, req.extra_params, reserved=self.reserved_body_keys
        )

    def parse_response(self, data: dict[str, Any], profile: AdapterProfile) -> LLMCallResult:
        text_parts: list[str] = []
        thinking_parts: list[str] = []
        reasoning_blocks: list[dict[str, Any]] = []
        calls: list[ToolInvocation] = []
        for block in data.get("content") or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text_parts.append(str(block.get("text") or ""))
            elif btype == "thinking":
                thinking_parts.append(str(block.get("thinking") or ""))
                reasoning_blocks.append(dict(block))
            elif btype == "redacted_thinking":
                reasoning_blocks.append(dict(block))
            elif btype == "tool_use":
                raw_input = block.get("input")
                args = raw_input if isinstance(raw_input, dict) else {}
                calls.append(
                    ToolInvocation(
                        id=str(block.get("id") or f"toolu_{len(calls)}"),
                        name=str(block.get("name") or ""),
                        arguments=args,
                        raw_arguments=json.dumps(args),
                    )
                )
        visible, inline_reasoning = split_think_tags("".join(text_parts))
        if inline_reasoning:
            thinking_parts.append(inline_reasoning)
        usage = data.get("usage") or {}
        cost = data.get("cost") if isinstance(data.get("cost"), (int, float)) else None
        return LLMCallResult(
            content=visible,
            tool_calls=calls,
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
            cost_usd=float(cost) if cost is not None else None,
            model=str(data.get("model") or profile.model),
            profile_id=profile.profile_id,
            finish_reason=str(data.get("stop_reason") or "end_turn"),
            reasoning="\n".join(p for p in thinking_parts if p) or None,
            reasoning_blocks=reasoning_blocks or None,
        )

    async def parse_stream(
        self,
        resp: httpx.Response,
        profile: AdapterProfile,
        *,
        on_delta: Any = None,
        cancel_event: Any = None,
    ) -> LLMCallResult:
        text_parts: list[str] = []
        tool_blocks: dict[int, dict[str, Any]] = {}
        think_blocks: dict[int, dict[str, Any]] = {}
        input_tokens = 0
        output_tokens = 0
        cache_read = 0
        stop_reason = ""
        async for ev in aiter_sse_events(resp, cancel_event):
            etype = ev.get("type")
            if etype == "message_start":
                usage = (ev.get("message") or {}).get("usage") or {}
                input_tokens = int(usage.get("input_tokens") or input_tokens)
                cache_read = int(usage.get("cache_read_input_tokens") or cache_read)
                output_tokens = int(usage.get("output_tokens") or output_tokens)
            elif etype == "content_block_start":
                index = int(ev.get("index", 0) or 0)
                block = ev.get("content_block") or {}
                btype = block.get("type")
                if btype == "tool_use":
                    initial_input = block.get("input")
                    has_initial = isinstance(initial_input, dict) and bool(initial_input)
                    tool_blocks[index] = {
                        "id": str(block.get("id") or f"toolu_{index}"),
                        "name": str(block.get("name") or ""),
                        "args_str": json.dumps(initial_input) if has_initial else "",
                        "partial": "",
                    }
                elif btype == "thinking":
                    think_blocks[index] = {
                        "type": "thinking",
                        "thinking": str(block.get("thinking") or ""),
                        "signature": "",
                    }
                elif btype == "redacted_thinking":
                    think_blocks[index] = dict(block)
                elif btype == "text" and block.get("text"):
                    piece = str(block["text"])
                    text_parts.append(piece)
                    await emit_delta(on_delta, piece)
            elif etype == "content_block_delta":
                index = int(ev.get("index", 0) or 0)
                delta = ev.get("delta") or {}
                if delta.get("type") == "thinking_delta" or (
                    "thinking" in delta and "partial_json" not in delta
                ):
                    slot = think_blocks.setdefault(
                        index, {"type": "thinking", "thinking": "", "signature": ""}
                    )
                    slot["thinking"] = str(slot.get("thinking") or "") + str(delta.get("thinking") or "")
                elif "signature" in delta:
                    slot = think_blocks.setdefault(
                        index, {"type": "thinking", "thinking": "", "signature": ""}
                    )
                    slot["signature"] = str(delta.get("signature") or "")
                elif delta.get("type") == "text_delta" or (
                    "text" in delta and "partial_json" not in delta
                ):
                    piece = str(delta.get("text") or "")
                    if piece:
                        text_parts.append(piece)
                        await emit_delta(on_delta, piece)
                elif delta.get("type") == "input_json_delta" or "partial_json" in delta:
                    slot = tool_blocks.setdefault(
                        index, {"id": f"toolu_{index}", "name": "", "args_str": "", "partial": ""}
                    )
                    slot["partial"] += str(delta.get("partial_json") or "")
                    slot["args_str"] = slot["partial"]

        calls: list[ToolInvocation] = []
        for index in sorted(tool_blocks):
            slot = tool_blocks[index]
            raw_str = slot.get("args_str") or "{}"
            args, raw_used, parse_err = parse_args(raw_str)
            calls.append(
                ToolInvocation(
                    id=slot["id"],
                    name=slot["name"],
                    arguments=args,
                    raw_arguments=raw_used,
                    parse_error=parse_err,
                )
            )
        ordered_thinks = [think_blocks[i] for i in sorted(think_blocks)]
        thinking_texts = [str(b.get("thinking")) for b in ordered_thinks if b.get("thinking")]
        visible, inline_reasoning = split_think_tags("".join(text_parts))
        if inline_reasoning:
            thinking_texts.append(inline_reasoning)
        return LLMCallResult(
            content=visible,
            tool_calls=calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read,
            cost_usd=None,
            model=profile.model,
            profile_id=profile.profile_id,
            finish_reason=stop_reason or ("tool_use" if calls else "end_turn"),
            reasoning="\n".join(t for t in thinking_texts if t) or None,
            reasoning_blocks=ordered_thinks or None,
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
        # Validate thinking constraints before network I/O.
        self.serialize_request(profile, req, stream=False)
        try:
            if not stream:
                body = self.serialize_request(profile, req, stream=False)
                return await self._post_nonstream(client, profile, body, cancel_event=cancel_event)
            try:
                body = self.serialize_request(profile, req, stream=True)
                return await self._post_stream(
                    client, profile, body, on_delta=on_delta, cancel_event=cancel_event
                )
            except HTTPFailure as exc:
                if exc.status == 400:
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
            page_url = url + (f"?{urlencode({'after_id': cursor})}" if cursor else "")
            data = await self._get_json(client, page_url, headers, profile, timeout_s)
            items = data.get("data") or []
            last_id: str | None = None
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and item.get("id"):
                        mid = str(item["id"])
                        label = item.get("display_name")
                        out[mid] = ModelInfo(id=mid, label=str(label) if label else None)
                        last_id = mid
            if not data.get("has_more") or not last_id or last_id in visited:
                break
            visited.add(last_id)
            cursor = data.get("last_id") or last_id
        return list(out.values())

