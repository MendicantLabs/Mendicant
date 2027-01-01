"""Local loopback multi-protocol inference HTTP server for tests (all 5 protocols)."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class ProtocolMockServer:
    """Serves representative OpenAI chat/responses/completions, Anthropic, and Ollama endpoints."""

    def __init__(self, *, delay_s: float = 0.0) -> None:
        self.delay_s = delay_s
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.fail_tools_status: int | None = None
        self.models_status = 200
        self.models_error_body = ""
        self.served_model_ids = ["served-alpha", "served-beta"]

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def _send(self, status: int, payload: dict[str, Any] | list[Any], content_type: str = "application/json") -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_raw(self, status: int, body: bytes, content_type: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                with outer._lock:
                    outer.requests.append(
                        {
                            "method": "GET",
                            "path": self.path,
                            "headers": dict(self.headers.items()),
                            "query_path": self.path.split("?")[0],
                        }
                    )
                path = self.path.split("?")[0]
                if path == "/api/tags":
                    self._send(200, {"models": [{"name": mid} for mid in outer.served_model_ids]})
                    return
                if path.endswith("/models") or path == "/models":
                    if outer.models_status >= 400:
                        self._send_raw(outer.models_status, outer.models_error_body.encode("utf-8"), "application/json")
                        return
                    # Support simple pagination when ?after= or ?after_id= present
                    if "after=" in self.path or "after_id=" in self.path:
                        self._send(200, {"data": [{"id": "page-two-model"}], "has_more": False})
                        return
                    ids = outer.served_model_ids
                    data = [{"id": i, "display_name": i} for i in ids]
                    self._send(200, {"data": data, "has_more": False, "object": "list"})
                    return
                self._send(404, {"error": {"message": f"no GET route {path}"}})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    body = {}
                rec = {
                    "method": "POST",
                    "path": self.path,
                    "headers": dict(self.headers.items()),
                    "body": body,
                }
                with outer._lock:
                    outer.requests.append(rec)
                    outer.active += 1
                    outer.max_active = max(outer.max_active, outer.active)
                try:
                    if outer.delay_s:
                        time.sleep(outer.delay_s)
                    self._route(body)
                finally:
                    with outer._lock:
                        outer.active -= 1

            def _route(self, body: dict[str, Any]) -> None:
                path = self.path.split("?")[0]
                prompt_text = json.dumps(body)
                has_tool_history = (
                    '"role": "tool"' in prompt_text
                    or '"tool_call_id"' in prompt_text
                    or "function_call_output" in prompt_text
                    or "tool_result" in prompt_text
                )

                if path.endswith("/api/chat"):
                    use_tool = body.get("tools") and not has_tool_history
                    msg: dict[str, Any] = {
                        "role": "assistant",
                        "content": "" if use_tool else "OLLAMA_OK",
                        "thinking": "ollama thinking",
                    }
                    if use_tool:
                        msg["tool_calls"] = [{"function": {"name": "get_weather", "arguments": {"city": "Paris"}}}]
                    if body.get("stream"):
                        lines = [
                            json.dumps({"model": "ollama-m", "done": False, "message": {"role": "assistant", "content": "OLLAMA", "thinking": "think "}}),
                            json.dumps({"model": "ollama-m", "done": True, "done_reason": "stop", "message": {"role": "assistant", "content": " OK"}, "prompt_eval_count": 11, "eval_count": 7}),
                        ]
                        self._send_raw(200, ("\n".join(lines) + "\n").encode(), "application/x-ndjson")
                    else:
                        self._send(200, {"model": "ollama-m", "done": True, "done_reason": "stop", "message": msg, "prompt_eval_count": 12, "eval_count": 8})
                    return

                if path.endswith("/responses"):
                    tools_out = [
                        {"type": "function_call", "id": "fc_1", "call_id": "call_r1", "name": "get_weather", "arguments": json.dumps({"city": "Paris"})}
                    ] if (body.get("tools") and not has_tool_history) else []
                    text_parts = [] if tools_out else [{"type": "output_text", "text": "RESP_OK"}]
                    resp_obj = {
                        "id": "resp_1",
                        "object": "response",
                        "status": "completed",
                        "model": body.get("model", "resp-m"),
                        "output": ([{"type": "message", "role": "assistant", "content": text_parts}] if text_parts else []) + tools_out,
                        "usage": {"input_tokens": 20, "output_tokens": 9, "input_tokens_details": {"cached_tokens": 4}, "output_tokens_details": {"reasoning_tokens": 3}},
                    }
                    if body.get("stream"):
                        frames = [
                            {"type": "response.output_text.delta", "delta": "RESP"},
                            {"type": "response.output_text.delta", "delta": "_STREAM"},
                            {"type": "response.completed", "response": resp_obj},
                        ]
                        raw_sse = "".join(f"event: {f['type']}\ndata: {json.dumps(f)}\n\n" for f in frames)
                        self._send_raw(200, raw_sse.encode(), "text/event-stream")
                    else:
                        self._send(200, resp_obj)
                    return

                if path.endswith("/messages"):
                    if outer.fail_tools_status and body.get("tools") and body.get("tool_choice"):
                        self._send(outer.fail_tools_status, {"type": "error", "error": {"message": "tool_choice unsupported by model"}})
                        return
                    content = [{"type": "text", "text": "ANTH_OK"}]
                    stop_reason = "end_turn"
                    if body.get("tools") and not has_tool_history:
                        content = [{"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "Paris"}}]
                        stop_reason = "tool_use"
                    msg_obj = {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "model": body.get("model", "claude-m"),
                        "content": content,
                        "stop_reason": stop_reason,
                        "usage": {"input_tokens": 17, "output_tokens": 6, "cache_read_input_tokens": 3},
                    }
                    if body.get("stream"):
                        frames = [
                            {"type": "message_start", "message": {"usage": {"input_tokens": 17, "output_tokens": 1}}},
                            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ANTH_STREAM"}},
                            {"type": "content_block_stop", "index": 0},
                            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
                            {"type": "message_stop"},
                        ]
                        raw_sse = "".join(f"event: {f['type']}\ndata: {json.dumps(f)}\n\n" for f in frames)
                        self._send_raw(200, raw_sse.encode(), "text/event-stream")
                    else:
                        self._send(200, msg_obj)
                    return

                if path.endswith("/chat/completions"):
                    if outer.fail_tools_status and body.get("tools"):
                        self._send(outer.fail_tools_status, {"error": {"message": "tools unsupported"}})
                        return
                    msg_c: dict[str, Any] = {"role": "assistant", "content": "CHAT_OK", "reasoning_content": "thinking trace"}
                    finish = "stop"
                    if body.get("tools") and not has_tool_history:
                        msg_c = {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": json.dumps({"city": "Paris"})}}],
                        }
                        finish = "tool_calls"
                    obj = {
                        "id": "chatcmpl-1",
                        "object": "chat.completion",
                        "model": body.get("model", "mock-model"),
                        "choices": [{"index": 0, "message": msg_c, "finish_reason": finish}],
                        "usage": {"prompt_tokens": 15, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 2}},
                    }
                    if body.get("stream"):
                        frames = [
                            {"id": "c1", "model": body.get("model", "mock-model"), "choices": [{"index": 0, "delta": {"content": "CHAT_"}}]},
                            {"id": "c1", "model": body.get("model", "mock-model"), "choices": [{"index": 0, "delta": {"content": "STREAM"}}], "usage": None},
                            {"id": "c1", "model": body.get("model", "mock-model"), "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 4}},
                        ]
                        raw_sse = "".join(f"data: {json.dumps(f)}\n\n" for f in frames) + "data: [DONE]\n\n"
                        self._send_raw(200, raw_sse.encode(), "text/event-stream")
                    else:
                        self._send(200, obj)
                    return

                if path.endswith("/completions"):
                    max_tok = body.get("max_tokens")
                    text_out = "LEGACY_OK"
                    if "Available tools:" in body.get("prompt", "") and not has_tool_history:
                        text_out = json.dumps({"tool_calls": [{"name": "get_weather", "arguments": {"city": "Paris"}}]})
                    obj = {
                        "id": "cmpl-1",
                        "object": "text_completion",
                        "model": body.get("model", "legacy-m"),
                        "choices": [{"index": 0, "text": text_out, "finish_reason": "length" if max_tok == 1024 else "stop"}],
                        "usage": {"prompt_tokens": 9, "completion_tokens": 4},
                    }
                    if body.get("stream"):
                        raw_sse = f"data: {json.dumps(obj)}\n\ndata: [DONE]\n\n"
                        self._send_raw(200, raw_sse.encode(), "text/event-stream")
                    else:
                        self._send(200, obj)
                    return

                self._send(404, {"error": {"message": f"no POST route {path}"}})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self.base_url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        self._thread.start()

    def __enter__(self) -> "ProtocolMockServer":
        return self

    def __exit__(self, *exc: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)
