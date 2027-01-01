"""Shared URL, SSE/NDJSON streaming, cancellation, error, and argument helpers."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import socket
import ssl
import inspect
import json
from typing import Any, AsyncIterator, Callable

import httpx

from mendicant.llm.types import LLMError
from mendicant.security.redaction import redact_text, register_secret_value
from mendicant.security.ssrf import validate_outbound_url


class HTTPFailure(Exception):
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body
        super().__init__(f"HTTP {status}")


def validate_llm_url(url: str) -> str:
    try:
        return validate_outbound_url(
            url, allow_private=True, allow_loopback=True, resolve_dns=False
        )
    except ValueError as exc:
        raise LLMError(str(exc), kind="bad_request") from exc


def clean_secret_key(profile_api_key: str | None) -> str:
    key = str(profile_api_key or "")
    if key:
        register_secret_value(key)
    return key


def safe_err_text(body: bytes, api_key: str | None) -> str:
    text = body.decode("utf-8", errors="replace")[:800]
    if api_key:
        text = text.replace(api_key, "<redacted>")
    return redact_text(text)


def http_error_kind(status: int, body: bytes) -> str:
    low = body.lower()
    if status in (400, 413) and any(
        marker in low
        for marker in (
            b"context length",
            b"context_length",
            b"context window",
            b"max context",
            b"maximum context",
            b"prompt too long",
            b"too many tokens",
        )
    ):
        return "context_overflow"
    if status == 429:
        return "rate_limit"
    if status in (401, 403):
        return "auth"
    if status >= 500 or status == 529:
        return "server"
    return "bad_request"


def raise_http_error(status: int, body: bytes, api_key: str | None) -> None:
    kind = http_error_kind(status, body)
    detail = safe_err_text(body, api_key)
    raise LLMError(
        f"LLM HTTP {status}: {detail}" if detail else f"LLM HTTP {status}",
        kind=kind,
        status_code=status,
    )


def timeout_for(profile: Any, default: float = 300.0) -> float:
    raw = profile.get("timeout_s") if isinstance(profile, dict) else getattr(profile, "timeout_s", default)
    try:
        val = float(raw if raw is not None else default)
    except (TypeError, ValueError):
        val = default
    return max(1.0, val)


async def emit_delta(on_delta: Callable | None, piece: str) -> None:
    if on_delta is None or not piece:
        return
    result = on_delta(piece)
    if inspect.isawaitable(result):
        await result


def check_cancel(cancel_event: Any) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise LLMError("LLM request cancelled", kind="cancelled")


async def with_cancel(awaitable: Any, cancel_event: Any) -> Any:
    """Await coroutine while aborting promptly if cancel_event is set."""
    if cancel_event is None:
        return await awaitable
    if cancel_event.is_set():
        if asyncio.iscoroutine(awaitable):
            awaitable.close()
        raise LLMError("LLM request cancelled", kind="cancelled")
    work_task = asyncio.ensure_future(awaitable)
    cancel_task = asyncio.create_task(cancel_event.wait())
    try:
        done, _ = await asyncio.wait(
            {work_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if work_task in done:
            return work_task.result()
        work_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await work_task
        raise LLMError("LLM request cancelled", kind="cancelled")
    finally:
        if not cancel_task.done():
            cancel_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await cancel_task


async def next_line_with_cancel(
    aiter: AsyncIterator[str], cancel_event: Any
) -> str | None:
    """Pull next line from an async line iterator with cancellation race."""
    task = asyncio.create_task(aiter.__anext__())
    if cancel_event is None:
        try:
            return await task
        except StopAsyncIteration:
            return None
    cancel_task = asyncio.create_task(cancel_event.wait())
    try:
        done, _ = await asyncio.wait(
            {task, cancel_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if task in done:
            try:
                return task.result()
            except StopAsyncIteration:
                return None
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception, StopAsyncIteration):
            await task
        raise LLMError("LLM request cancelled", kind="cancelled")
    finally:
        if not cancel_task.done():
            cancel_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await cancel_task


async def aiter_sse_events(
    resp: httpx.Response, cancel_event: Any
) -> AsyncIterator[dict[str, Any]]:
    """Yield parsed JSON objects from SSE data lines with cancellation mid-read."""
    line_iter = resp.aiter_lines().__aiter__()
    while True:
        line = await next_line_with_cancel(line_iter, cancel_event)
        if line is None:
            break
        stripped = line.strip()
        if not stripped or stripped.startswith(":") or not stripped.startswith("data:"):
            continue
        payload = stripped[5:].strip()
        if payload == "[DONE]":
            break
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            yield parsed


async def aiter_ndjson_events(
    resp: httpx.Response, cancel_event: Any
) -> AsyncIterator[dict[str, Any]]:
    """Yield JSON objects from newline-delimited JSON stream (Ollama native)."""
    line_iter = resp.aiter_lines().__aiter__()
    while True:
        line = await next_line_with_cancel(line_iter, cancel_event)
        if line is None:
            break
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise LLMError("invalid NDJSON from Ollama endpoint", kind="bad_request") from exc
        if isinstance(parsed, dict):
            yield parsed


def parse_args(raw: Any) -> tuple[dict[str, Any], str | None, str | None]:
    if isinstance(raw, dict):
        return raw, json.dumps(raw), None
    text = "" if raw is None else str(raw)
    try:
        parsed = json.loads(text or "{}")
        if isinstance(parsed, dict):
            return parsed, text, None
        return {}, text, f"tool arguments JSON is {type(parsed).__name__}, expected object"
    except json.JSONDecodeError as exc:
        return {}, text, str(exc)


def text_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") in (None, "text", "input_text", "output_text"):
                value = block.get("text")
                if isinstance(value, str):
                    parts.append(value)
        return "".join(parts)
    return "" if content is None else str(content)


def split_think_tags(text: str) -> tuple[str, str | None]:
    """Separate inline <think>...</think> blocks from visible assistant content."""
    if "<think" not in text.lower():
        return text, None
    reasoning_parts: list[str] = []
    visible: list[str] = []
    lower = text.lower()
    pos = 0
    while pos < len(text):
        open_idx = lower.find("<think>", pos)
        close_idx = lower.find("</think>", pos)
        if open_idx < 0 and close_idx < 0:
            visible.append(text[pos:])
            break
        if open_idx >= 0 and (close_idx < 0 or open_idx < close_idx):
            visible.append(text[pos:open_idx])
            end_idx = lower.find("</think>", open_idx + 7)
            if end_idx < 0:
                reasoning_parts.append(text[open_idx + 7 :])
                break
            reasoning_parts.append(text[open_idx + 7 : end_idx])
            pos = end_idx + 8
        else:
            # Stray closing tag without opener: drop just the tag.
            visible.append(text[pos:close_idx])
            pos = close_idx + 8
    return "".join(visible).strip(), ("\n".join(p for p in reasoning_parts if p.strip()) or None)


def parse_tool_choice(tool_choice: Any) -> tuple[str | None, str | None]:
    """Normalize tool_choice into (mode, name). mode in None/auto/required/none/named."""
    if tool_choice is None:
        return None, None
    if isinstance(tool_choice, str):
        val = tool_choice.strip().lower()
        if val in ("auto", "none"):
            return val, None
        if val in ("any", "required", "tool"):
            return "required", None
        raise ValueError(f"Unsupported tool_choice string {tool_choice!r}")
    if isinstance(tool_choice, dict):
        t = str(tool_choice.get("type") or "").lower()
        if t in ("auto", "none"):
            return t, None
        if t in ("any", "required"):
            return "required", None
        if t == "function" and isinstance(tool_choice.get("function"), dict):
            name = tool_choice["function"].get("name")
            if name:
                return "named", str(name)
        if t == "tool" and tool_choice.get("name"):
            return "named", str(tool_choice["name"])
        if tool_choice.get("name"):
            return "named", str(tool_choice["name"])
    raise ValueError(f"Unsupported tool_choice value {tool_choice!r}")


def normalize_openai_tools(tools: list[dict] | None) -> list[dict] | None:
    if not tools:
        return None
    out: list[dict] = []
    for tool in tools:
        if isinstance(tool, dict) and tool.get("type") == "function" and isinstance(tool.get("function"), dict):
            out.append(tool)
        elif isinstance(tool, dict) and "name" in tool:
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool.get("name"),
                        "description": tool.get("description") or "",
                        "parameters": tool.get("input_schema")
                        or tool.get("parameters")
                        or {"type": "object", "properties": {}},
                    },
                }
            )
        else:
            out.append(tool)
    return out or None


def openai_messages(messages: list[dict], system_prompt: str | None) -> list[dict]:
    out: list[dict] = []
    if system_prompt and (not messages or messages[0].get("role") != "system"):
        out.append({"role": "system", "content": system_prompt})
    for msg in messages:
        role = msg.get("role", "user")
        if role == "system" and system_prompt and out and out[0].get("role") == "system":
            # Fold extra system messages into content as normal messages list.
            pass
        item: dict[str, Any] = {"role": role}
        if role == "tool":
            item["tool_call_id"] = msg.get("tool_call_id") or msg.get("tool_use_id") or ""
            item["content"] = text_content(msg.get("content"))
        else:
            item["content"] = msg.get("content") if msg.get("content") is not None else ""
        if msg.get("tool_calls"):
            wire_calls = []
            for tc in msg["tool_calls"]:
                if isinstance(tc, dict) and "function" in tc and isinstance(tc["function"], dict):
                    fn = tc["function"]
                    name = fn.get("name") or ""
                    args = fn.get("arguments", "{}")
                else:
                    name = tc.get("name") or ""
                    args = tc.get("arguments", {})
                if isinstance(args, dict):
                    args = json.dumps(args)
                wire_calls.append(
                    {
                        "id": tc.get("id") or "",
                        "type": "function",
                        "function": {"name": name, "arguments": str(args)},
                    }
                )
            item["tool_calls"] = wire_calls
        out.append(item)
    return out


def merge_extra_params(
    body: dict[str, Any], *extras: dict[str, Any] | None, reserved: set[str]
) -> dict[str, Any]:
    merged = dict(body)
    for extra in extras:
        if not extra:
            continue
        if not isinstance(extra, dict):
            raise LLMError("extra_params must be a JSON object", kind="bad_request")
        bad = sorted(set(extra.keys()) & reserved)
        if bad:
            raise LLMError(
                f"extra_params cannot override reserved protocol keys: {', '.join(bad)}",
                kind="bad_request",
            )
        for k, v in extra.items():
            if isinstance(v, dict) and isinstance(merged.get(k), dict) and k == "options":
                merged[k] = {**merged[k], **v}
            else:
                merged[k] = v
    return merged


def transport_exception(exc: Exception, label: str, api_key: str | None) -> LLMError:
    if isinstance(exc, LLMError):
        return exc
    if isinstance(exc, httpx.TimeoutException):
        return LLMError(f"{label} request timed out: {type(exc).__name__}", kind="timeout")
    if isinstance(exc, (httpx.ConnectError, httpx.ProxyError)):
        # Never put raw exception text, credentials or request URLs into diagnostics.
        reason = "Proxy connection failed" if isinstance(exc, httpx.ProxyError) else "Connection failed"
        cause: BaseException | None = exc
        for _ in range(8):
            if cause is None:
                break
            if isinstance(cause, socket.gaierror):
                reason = "Hostname lookup failed"
                break
            if isinstance(cause, ssl.SSLError):
                reason = "TLS negotiation or certificate verification failed"
                break
            if isinstance(cause, ConnectionRefusedError):
                reason = "Connection refused"
                break
            if isinstance(cause, OSError) and cause.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH):
                reason = "Host or network unreachable"
                break
            cause = cause.__cause__ or cause.__context__
        return LLMError(
            f"{label} transport error: {reason}. No HTTP response. Check the service address, "
            "listener and proxy settings from the app server or container. Authentication is unverified.",
            kind="transport",
        )
    if isinstance(exc, httpx.TransportError):
        detail = redact_text(str(exc)) or type(exc).__name__
        if api_key:
            detail = detail.replace(api_key, "<redacted>")
        return LLMError(f"{label} transport error: {detail}", kind="transport")
    return LLMError(f"{label} request failed: {type(exc).__name__}", kind="transport")
