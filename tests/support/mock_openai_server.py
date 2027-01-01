"""Deterministic thread-safe mock OpenAI + Anthropic HTTP server for tests.

Track 4 import path from the repository root:
    from tests.support.mock_openai_server import MockLLMServer
(also importable as `from support.mock_openai_server import MockLLMServer` once
`tests/` is on sys.path, which `tests/support/__init__.py` arranges).

Public surface:
- ``MockLLMServer()`` context-manager capable; ``server.start()`` / ``server.stop()``
- ``server.base_url`` (``http://127.0.0.1:<port>/v1``), ``server.origin`` (origin URL)
- ``server.enqueue_openai(payload)`` and ``server.enqueue_anthropic(payload)``
- ``server.fail_next(status, message="...", protocol="openai")``
- ``server.scripts`` list (dicts or callables ``(protocol, body) -> dict | None``)
- ``server.responder`` optional callable ``(protocol, body) -> dict | None``
- ``server.requests`` list of recorded ``{"path", "body", "had_authorization", "protocol", "index"}``
- ``server.hits`` dict path -> hit count
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit


class _ThreadedServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class MockLLMServer:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.requests: list[dict[str, Any]] = []
        self.hits: dict[str, int] = {}
        self.scripts: list[Any] = []
        self.responder: Callable[[str, dict], dict | None] | None = None
        self.stream_delay_s: float = 0.0
        self.last_chunk_at: float = 0.0
        self.chunk_times: list[float] = []
        self._openai_q: deque = deque()
        self._anthropic_q: deque = deque()
        self._call_seq = 0
        self._server = _ThreadedServer(("127.0.0.1", 0), self._make_handler())
        self._thread = threading.Thread(target=self._server.serve_forever, name="mock-llm-http", daemon=True)
        self._started = False
        self.start()

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def base_url(self) -> str:
        return f"{self.origin}/v1"

    def start(self) -> "MockLLMServer":
        if not self._started:
            self._thread.start()
            self._started = True
        return self

    def stop(self) -> None:
        try:
            self._server.shutdown()
        except Exception:
            pass
        self._server.server_close()
        if self._started and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        self._started = False

    def __enter__(self) -> "MockLLMServer":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    def enqueue_openai(self, payload: Any) -> None:
        with self.lock:
            self._openai_q.append(payload)

    def enqueue_anthropic(self, payload: Any) -> None:
        with self.lock:
            self._anthropic_q.append(payload)

    def fail_next(self, status: int, message: str = "mock failure", protocol: str = "openai") -> None:
        item = {"__status": int(status), "__body": {"error": {"message": message, "type": "mock_error"}}}
        with self.lock:
            if protocol == "anthropic":
                self._anthropic_q.append(item)
            else:
                self._openai_q.append(item)

    def _next_queued(self, protocol: str, body: dict) -> Any:
        custom = self.responder(protocol, body) if self.resolver_or_responder() else None
        if custom is not None:
            return custom
        with self.lock:
            q = self._anthropic_q if protocol == "anthropic" else self._openai_q
            if q:
                item = q.popleft()
                return item(protocol, body) if callable(item) else item
            if self.scripts:
                item = self.scripts.pop(0)
                return item(protocol, body) if callable(item) else item
        return None

    def resolver_or_responder(self) -> bool:
        return self.responder is not None

    def _next_call_id(self) -> str:
        with self.lock:
            self._call_seq += 1
            return f"call_{self._call_seq}"

    @staticmethod
    def _last_user_text(body: dict) -> str:
        texts = []
        for msg in body.get("messages") or []:
            if msg.get("role") == "user":
                c = msg.get("content")
                if isinstance(c, str):
                    texts.append(c)
                elif isinstance(c, list):
                    for b in c:
                        if isinstance(b, dict) and b.get("type") == "text":
                            texts.append(str(b.get("text") or ""))
                        elif isinstance(b, dict) and "text" in b:
                            texts.append(str(b.get("text") or ""))
        return texts[-1] if texts else ""

    def _default_response(self, protocol: str, body: dict) -> dict:
        prompt = self._last_user_text(body)
        m = re.search(r"\[MOCK_TOOL:([^\]]+)\]\s*(\{.*?\})?", prompt, flags=re.DOTALL)
        if m:
            name = m.group(1).strip()
            args = json.loads(m.group(2) or "{}")
            if protocol == "anthropic":
                return {"content": [{"type": "tool_use", "id": self._next_call_id(), "name": name, "input": args}], "stop_reason": "tool_use"}
            return {"tool_calls": [{"id": self._next_call_id(), "name": name, "arguments": args}], "finish_reason": "tool_calls"}
        m2 = re.search(r"CALL_TOOL\s+(\S+)\s+(\{.*\})", prompt, flags=re.DOTALL)
        if m2:
            name = m2.group(1)
            args = json.loads(m2.group(2))
            if protocol == "anthropic":
                return {"content": [{"type": "tool_use", "id": self._next_call_id(), "name": name, "input": args}], "stop_reason": "tool_use"}
            return {"tool_calls": [{"id": self._next_call_id(), "name": name, "arguments": args}], "finish_reason": "tool_calls"}
        if body.get("tools") and "Reply with" not in prompt:
            tool = (body.get("tools") or [{}])[0]
            fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
            name = fn.get("name") or "get_weather"
            args = {"city": "Paris"} if name == "get_weather" else {}
            if protocol == "anthropic":
                return {
                    "content": [{"type": "tool_use", "id": self._next_call_id(), "name": name, "input": args}],
                    "stop_reason": "tool_use",
                }
            return {
                "tool_calls": [{"id": self._next_call_id(), "name": name, "arguments": args}],
                "finish_reason": "tool_calls",
            }
        if "Reply with" in prompt:
            text = "OK"
        else:
            text = prompt or "MOCK_OK"
        if protocol == "anthropic":
            return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}
        return {"content": text, "finish_reason": "stop"}

    def _norm_openai(self, spec: dict, model: str) -> dict:
        if "choices" in spec:
            return spec
        content = spec.get("content", "")
        tool_calls = []
        for idx, tc in enumerate(spec.get("tool_calls") or []):
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
            name = fn.get("name") or tc.get("name") or ""
            if "raw_arguments" in tc and tc["raw_arguments"] is not None:
                args_raw = tc["raw_arguments"]
            elif "arguments" in fn and isinstance(fn["arguments"], str):
                args_raw = fn["arguments"]
            else:
                args_raw = json.dumps(fn.get("arguments") if fn.get("arguments") is not None else tc.get("arguments", {}))
            tool_calls.append({"id": tc.get("id") or self._next_call_id(), "type": "function", "function": {"name": name, "arguments": args_raw}})
        msg: dict[str, Any] = {"role": "assistant", "content": content}
        if tool_calls:
            msg["tool_calls"] = tool_calls
        finish = spec.get("finish_reason") or ("tool_calls" if tool_calls else "stop")
        usage = spec.get("usage") or {"prompt_tokens": 14, "completion_tokens": 9, "prompt_tokens_details": {"cached_tokens": 0}}
        return {"id": "chatcmpl-mock", "object": "chat.completion", "created": int(time.time()), "model": model, "choices": [{"index": 0, "message": msg, "finish_reason": finish}], "usage": usage}

    def _norm_anthropic(self, spec: dict, model: str) -> dict:
        if isinstance(spec.get("content"), list) and spec.get("type") == "message":
            return spec
        blocks: list[dict] = []
        if spec.get("content"):
            blocks.append({"type": "text", "text": str(spec["content"])})
        if isinstance(spec.get("content"), list):
            blocks = []
            for b in spec["content"]:
                if isinstance(b, dict) and b.get("type") == "tool_use" and "input" not in b:
                    b = dict(b)
                    b["input"] = b.pop("arguments", {})
                blocks.append(b)
        for idx, tc in enumerate(spec.get("tool_calls") or []):
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
            args = fn.get("arguments", {})
            if isinstance(args, str):
                try:
                    args = json.loads(args or "{}")
                except json.JSONDecodeError:
                    args = {}
            blocks.append({"type": "tool_use", "id": tc.get("id") or self._next_call_id(), "name": fn.get("name") or "", "input": args})
        stop = spec.get("stop_reason") or ("tool_use" if spec.get("tool_calls") else "end_turn")
        usage = spec.get("usage") or {"input_tokens": 14, "output_tokens": 9}
        return {"id": "msg_mock", "type": "message", "role": "assistant", "model": model, "content": blocks, "stop_reason": stop, "stop_sequence": None, "usage": usage}

    def _openai_sse_bytes(self, data: dict, include_usage: bool, delay: float) -> bytes:
        model = data.get("model") or "mock-model"
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        base = {"id": data.get("id", "chatcmpl-mock"), "object": "chat.completion.chunk", "created": int(time.time()), "model": model}
        lines: list[str] = []

        def emit(obj: dict) -> None:
            lines.append("data: " + json.dumps(obj) + "\n\n")

        content = msg.get("content") or ""
        if content:
            # Five or more pieces for longer text so delta streaming is observable.
            step = max(1, len(content) // 5) if len(content) > 10 else 1
            for start in range(0, len(content), step):
                emit({**base, "choices": [{"index": 0, "delta": {"content": content[start : start + step]}, "finish_reason": None}]})
        for idx, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            args_str = str(fn.get("arguments") or "{}")
            n = len(args_str)
            # Ensure three distinct non-trivial fragments when length permits.
            if n >= 3:
                a = max(1, n // 3)
                b = max(a + 1, (2 * n) // 3)
                if b >= n:
                    b = n - 1
                pieces = [args_str[:a], args_str[a:b], args_str[b:]]
            else:
                pieces = [args_str]
            emit({**base, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": idx, "id": tc.get("id"), "type": "function", "function": {"name": fn.get("name") or ""}}]}, "finish_reason": None}]})
            for p in pieces:
                if p:
                    emit({**base, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": idx, "function": {"arguments": p}}]}, "finish_reason": None}]})
        emit({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": choice.get("finish_reason") or "stop"}]})
        if include_usage and data.get("usage"):
            emit({**base, "choices": [], "usage": data["usage"]})
        lines.append("data: [DONE]\n\n")
        if delay > 0:
            # Join with markers and write with sleeps in caller instead for accurate timing.
            return "\x00".join(lines).encode("utf-8")
        return "".join(lines).encode("utf-8")

    def _anthropic_sse_bytes(self, data: dict, delay: float) -> bytes:
        model = data.get("model") or "mock-anthropic"
        frames: list[tuple[str, dict]] = []
        usage = data.get("usage") or {}
        frames.append(("message_start", {"type": "message_start", "message": {"id": data.get("id", "msg_mock"), "type": "message", "role": "assistant", "model": model, "content": [], "usage": {"input_tokens": usage.get("input_tokens", 10), "output_tokens": 1, "cache_read_input_tokens": usage.get("cache_read_input_tokens", 0)}}}))
        for idx, block in enumerate(data.get("content") or []):
            btype = block.get("type")
            if btype == "text":
                frames.append(("content_block_start", {"type": "content_block_start", "index": idx, "content_block": {"type": "text", "text": ""}}))
                txt = str(block.get("text") or "")
                step = max(1, len(txt) // 4)
                for s in range(0, len(txt), step):
                    frames.append(("content_block_delta", {"type": "content_block_delta", "index": idx, "delta": {"type": "text_delta", "text": txt[s : s + step]}}))
                frames.append(("content_block_stop", {"type": "content_block_stop", "index": idx}))
            elif btype == "tool_use":
                frames.append(("content_block_start", {"type": "content_block_start", "index": idx, "content_block": {"type": "tool_use", "id": block.get("id"), "name": block.get("name"), "input": {}}}))
                js = json.dumps(block.get("input") or {})
                n = len(js)
                a = max(1, n // 3)
                b = max(a + 1, (2 * n) // 3) if n >= 3 else n
                if b >= n and n >= 3:
                    b = n - 1
                pieces = [js[:a], js[a:b], js[b:]] if n >= 3 else [js]
                for p in pieces:
                    if p:
                        frames.append(("content_block_delta", {"type": "content_block_delta", "index": idx, "delta": {"type": "input_json_delta", "partial_json": p}}))
                frames.append(("content_block_stop", {"type": "content_block_stop", "index": idx}))
        frames.append(("message_delta", {"type": "message_delta", "delta": {"stop_reason": data.get("stop_reason") or "end_turn"}, "usage": {"output_tokens": usage.get("output_tokens", 8)}}))
        frames.append(("message_stop", {"type": "message_stop"}))
        chunks = [f"event: {ev}\ndata: {json.dumps(payload)}\n\n" for ev, payload in frames]
        if delay > 0:
            return "\x00".join(chunks).encode("utf-8")
        return "".join(chunks).encode("utf-8")

    def _make_handler(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send(self, status: int, body: bytes, content_type: str = "application/json", extra: dict | None = None) -> None:
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    for k, v in (extra or {}).items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                except OSError:
                    pass
                finally:
                    self.close_connection = True

            def _send_sse(self, raw: bytes) -> None:
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    parts = raw.split(b"\x00")
                    for idx_p, p in enumerate(parts):
                        self.wfile.write(p)
                        self.wfile.flush()
                        with owner.lock:
                            now = time.time()
                            owner.last_chunk_at = now
                            owner.chunk_times.append(now)
                        req_delay = getattr(self, "_active_delay", 0.0)
                        if req_delay > 0 and idx_p < len(parts) - 1:
                            time.sleep(req_delay)
                except OSError:
                    pass
                finally:
                    self.close_connection = True

            def do_GET(self) -> None:
                path = urlsplit(self.path).path
                with owner.lock:
                    owner.hits[path] = owner.hits.get(path, 0) + 1
                if path in ("/v1/models", "/models"):
                    self._send(200, json.dumps({"object": "list", "data": [{"id": "mock-model-1", "object": "model"}, {"id": "mock-model-2", "object": "model"}]}).encode())
                    return
                if path.startswith("/api/items/"):
                    n = path.rsplit("/", 1)[-1]
                    self._send(200, json.dumps({"id": n, "data": f"item-{n}-payload-XYZ"}).encode())
                    return
                if path == "/redirect":
                    to = (parse_qs(urlsplit(self.path).query).get("to") or ["/ok"])[0]
                    self._send(302, b"", content_type="text/plain", extra={"Location": to})
                    return
                if path == "/canary":
                    self._send(200, b"CANARY_REACHED")
                    return
                if path in ("/ok", "/hello"):
                    self._send(200, b"in-scope-body-OK")
                    return
                self._send(200, json.dumps({"ok": True, "path": path}).encode())

            def do_POST(self) -> None:
                parsed = urlsplit(self.path)
                path = parsed.path
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except json.JSONDecodeError:
                    body = {}
                if path not in ("/v1/chat/completions", "/chat/completions", "/v1/messages"):
                    self._send(404, b'{"error":{"message":"not found"}}')
                    return
                protocol = "anthropic" if path.endswith("/messages") else "openai"
                with owner.lock:
                    owner.hits[path] = owner.hits.get(path, 0) + 1
                    owner.requests.append(
                        {
                            "path": path,
                            "body": body,
                            "protocol": protocol,
                            "had_authorization": bool(self.headers.get("Authorization")),
                            "had_api_key_header": bool(self.headers.get("x-api-key")),
                            "index": len(owner.requests),
                            "arrived_at": time.time(),
                        }
                    )
                spec = owner._next_queued(protocol, body)
                if spec is None:
                    spec = owner._default_response(protocol, body)
                if not isinstance(spec, dict):
                    spec = {"content": str(spec)}
                initial_delay = float(spec.get("__initial_delay_s") or spec.get("__pre_delay_s") or 0.0)
                if initial_delay > 0:
                    time.sleep(min(60.0, initial_delay))
                if "__status" in spec:
                    status = int(spec.get("__status") or 500)
                    payload = spec.get("__body", {"error": {"message": "error"}})
                    bdata = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
                    self._send(status, bdata)
                    return
                if protocol == "anthropic":
                    stream_wrap = spec.get("__anthropic_stream") or (spec.get("__stream") if spec.get("__stream") else None)
                    delay = float(spec.get("__delay_s") or owner.stream_delay_s)
                    if stream_wrap is not None:
                        data = stream_wrap if isinstance(stream_wrap, dict) else {"content": stream_wrap}
                    else:
                        data = owner._norm_anthropic(spec, str(body.get("model") or "mock-anthropic"))
                    if body.get("stream") or stream_wrap is not None:
                        sse = owner._anthropic_sse_bytes(data, 0.0)
                        self._active_delay = delay
                        self._send_sse(sse)
                    else:
                        self._send(200, json.dumps(data).encode("utf-8"))
                    return

                stream_wrap = spec.get("__stream")
                if stream_wrap is not None and isinstance(stream_wrap, dict) and ("content" in stream_wrap or "tool_calls" in stream_wrap):
                    data = owner._norm_openai(stream_wrap, str(body.get("model") or "mock-model"))
                    is_stream = True
                elif stream_wrap is not None and isinstance(stream_wrap, list):
                    # Raw OpenAI chunk dicts.
                    raw_parts = [b"data: " + json.dumps(c).encode() + b"\n\n" for c in stream_wrap] + [b"data: [DONE]\n\n"]
                    raw_chunks = b"\x00".join(raw_parts)
                    self._active_delay = float(spec.get("__delay_s") or owner.stream_delay_s)
                    self._send_sse(raw_chunks)
                    return
                else:
                    data = owner._norm_openai(spec, str(body.get("model") or "mock-model"))
                    is_stream = bool(body.get("stream"))
                if is_stream:
                    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
                    delay = float(spec.get("__delay_s") or owner.stream_delay_s)
                    sse = owner._openai_sse_bytes(data, include_usage, delay)
                    self._active_delay = delay
                    self._send_sse(sse)
                else:
                    self._send(200, json.dumps(data).encode("utf-8"))

        return Handler


__all__ = ["MockLLMServer"]
