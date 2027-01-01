"""Ollama native inference API adapter (/api/chat and /api/tags)."""

from __future__ import annotations

from typing import Any

import httpx

from mendicant.llm.types import LLMCallResult, LLMError, ToolInvocation
from mendicant.inference.adapters.base import ProtocolAdapter
from mendicant.inference.http_common import (
    aiter_ndjson_events,
    clean_secret_key,
    emit_delta,
    merge_extra_params,
    normalize_openai_tools,
    parse_args,
    parse_tool_choice,
    split_think_tags,
    text_content,
    validate_llm_url,
)
from mendicant.inference.types import AdapterProfile, InferenceRequest, ModelInfo


def ollama_root(base_url: str) -> str:
    base = (base_url or "").rstrip("/")
    for suffix in ("/api/chat", "/api/generate", "/api/tags"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    return base


def ollama_chat_url(base_url: str) -> str:
    return ollama_root(base_url) + "/api/chat"


def ollama_tags_url(base_url: str) -> str:
    return ollama_root(base_url) + "/api/tags"


def _ollama_messages(messages: list[dict[str, Any]], system_prompt: str | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if system_prompt and (not messages or messages[0].get("role") != "system"):
        out.append({"role": "system", "content": system_prompt})
    for msg in messages:
        role = msg.get("role", "user")
        item: dict[str, Any] = {
            "role": role,
            "content": text_content(msg.get("content")),
        }
        if msg.get("tool_calls"):
            tcs: list[dict[str, Any]] = []
            for tc in msg["tool_calls"]:
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                name = tc.get("name") or fn.get("name") or ""
                args = tc.get("arguments", fn.get("arguments", {}))
                args_dict, _, _ = parse_args(args)
                tcs.append({"function": {"name": str(name), "arguments": args_dict}})
            item["tool_calls"] = tcs
        out.append(item)
    return out


def _ollama_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    return normalize_openai_tools(tools)


def _parse_ollama_tool_calls(raw_calls: Any) -> list[ToolInvocation]:
    out: list[ToolInvocation] = []
    if not isinstance(raw_calls, list):
        return out
    for idx, rc in enumerate(raw_calls):
        if not isinstance(rc, dict):
            continue
        fn = rc.get("function") if isinstance(rc.get("function"), dict) else {}
        name = str(fn.get("name") or rc.get("name") or "")
        raw_args = fn.get("arguments", rc.get("arguments", {}))
        args, raw_str, perr = parse_args(raw_args)
        out.append(
            ToolInvocation(
                id=str(rc.get("id") or f"ollama_call_{idx}"),
                name=name,
                arguments=args,
                raw_arguments=raw_str,
                parse_error=perr,
            )
        )
    return out


class OllamaNativeAdapter(ProtocolAdapter):
    name = "ollama_native"
    label = "Ollama Native"
    reserved_body_keys = frozenset({"model", "messages", "stream"})

    @property
    def capabilities(self) -> dict[str, Any]:
        return {
            "native_tools": True,
            "prompt_tools": True,
            "forced_tool_choice": False,
            "named_tool_choice": False,
            "tool_choice_none": True,
            "reasoning_effort": False,
            "reasoning_budget": False,
            "thinking_replay": False,
            "streaming": True,
            "ollama_think_bool": True,
        }

    def inference_url(self, base_url: str) -> str:
        return ollama_chat_url(base_url)

    def discovery_url(self, base_url: str) -> str:
        return ollama_tags_url(base_url)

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
                "ollama_native does not support tool_choice required or named tool selection; omit tool_choice or use auto",
                kind="bad_request",
            )

    def serialize_request(
        self, profile: AdapterProfile, req: InferenceRequest, *, stream: bool
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": profile.model,
            "messages": _ollama_messages(req.messages, req.system_prompt),
            "stream": bool(stream),
        }
        mode, _ = parse_tool_choice(req.tool_choice)
        if mode != "none":
            o_tools = _ollama_tools(req.tools)
            if o_tools:
                body["tools"] = o_tools
        options: dict[str, Any] = {}
        mt = req.max_tokens if req.max_tokens is not None else profile.max_tokens
        temp = req.temperature if req.temperature is not None else profile.temperature
        if mt is not None:
            options["num_predict"] = int(mt)
        if temp is not None:
            options["temperature"] = float(temp)
        if req.top_p is not None:
            options["top_p"] = float(req.top_p)
        if profile.context_window_k is not None:
            options["num_ctx"] = int(profile.context_window_k) * 1024
        if options:
            body["options"] = options
        if req.reasoning and not req.reasoning.is_empty():
            body["think"] = True
        return merge_extra_params(
            body, profile.extra_params, req.extra_params, reserved=self.reserved_body_keys
        )

    def parse_response(self, data: dict[str, Any], profile: AdapterProfile) -> LLMCallResult:
        msg = data.get("message") or {}
        if not isinstance(msg, dict):
            msg = {}
        content, inline_think = split_think_tags(str(msg.get("content") or ""))
        native_think = str(msg.get("thinking") or "")
        reasoning = "\n".join(p for p in (native_think, inline_think or "") if p) or None
        calls = _parse_ollama_tool_calls(msg.get("tool_calls"))
        return LLMCallResult(
            content=content,
            tool_calls=calls,
            input_tokens=int(data.get("prompt_eval_count") or 0),
            output_tokens=int(data.get("eval_count") or 0),
            cache_read_tokens=0,
            cost_usd=None,
            model=str(data.get("model") or profile.model),
            profile_id=profile.profile_id,
            finish_reason=str(data.get("done_reason") or ("tool_calls" if calls else "stop")),
            reasoning=reasoning,
        )

    async def parse_stream(
        self,
        resp: httpx.Response,
        profile: AdapterProfile,
        *,
        on_delta: Any = None,
        cancel_event: Any = None,
    ) -> LLMCallResult:
        content_parts: list[str] = []
        thinking_parts: list[str] = []
        tool_chunks: list[Any] = []
        final: dict[str, Any] = {}
        async for ev in aiter_ndjson_events(resp, cancel_event):
            if ev.get("error"):
                raise LLMError(f"Ollama stream error: {str(ev['error'])[:400]}", kind="bad_request")
            msg = ev.get("message") or {}
            if isinstance(msg, dict):
                piece = str(msg.get("content") or "")
                if piece:
                    content_parts.append(piece)
                    await emit_delta(on_delta, piece)
                think = str(msg.get("thinking") or "")
                if think:
                    thinking_parts.append(think)
                if msg.get("tool_calls"):
                    tool_chunks.extend(msg["tool_calls"])
            if ev.get("done"):
                final = ev
                break

        visible, inline_think = split_think_tags("".join(content_parts))
        rparts = [t for t in thinking_parts if t] + ([inline_think] if inline_think else [])
        merged_final = {**final, "message": {"content": visible, "tool_calls": tool_chunks}}
        result = self.parse_response(merged_final, profile)
        result.reasoning = "\n".join(p for p in rparts if p) or None
        if not result.content:
            result.content = visible
        return result

    async def list_models(
        self, client: httpx.AsyncClient, profile: AdapterProfile, *, timeout_s: float = 30.0
    ) -> list[ModelInfo]:
        url = validate_llm_url(self.discovery_url(profile.base_url))
        headers = self.build_headers(profile, for_models=True)
        data = await self._get_json(client, url, headers, profile, timeout_s)
        out: dict[str, ModelInfo] = {}
        for item in data.get("models") or []:
            if isinstance(item, dict):
                mid = str(item.get("model") or item.get("name") or "")
                if mid:
                    out[mid] = ModelInfo(id=mid, label=mid)
            elif isinstance(item, str) and item:
                out[item] = ModelInfo(id=item, label=item)
        return list(out.values())
