"""Intentionally vulnerable loopback HTTP lab for Mendicant E2E verification.

Test-only target. Binds to 127.0.0.1 by default. Implements:
- IDOR on ``GET /api/items/<id>`` (item 2 discloses a lab flag without auth until patched)
- Reflected XSS on ``GET /search?q=`` (unescaped until patched)
- ``GET /`` index page linking routes and ``GET /healthz`` health JSON
- ``GET /redirect?to=<url>`` 302 redirect helper for scope redirect tests
- Per-route hit counters and request log for zero-hit canary assertions
"""

from __future__ import annotations

import html
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

LAB_FLAG = "FLAG{mendicant_idor_item2_9f3c7a}"


class _LabHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MendicantTestLab/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # silence stderr noise
        return

    def _send(self, status: int, body: bytes, content_type: str = "application/json", extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        lab: "VulnerableLab" = self.server.lab  # type: ignore[attr-defined]
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        with lab._lock:
            lab._hits[path] = lab._hits.get(path, 0) + 1
            lab._requests.append({"method": "GET", "path": path, "query": parsed.query, "ts": time.monotonic()})

        if path in ("/", "/index.html"):
            body = (
                b"<html><body><h1>Acme Demo Shop</h1>"
                b'<a href="/api/items/1">item1</a> '
                b'<a href="/search?q=shoes">search</a></body></html>'
            )
            self._send(200, body, "text/html; charset=utf-8")
            return
        if path == "/healthz":
            self._send(200, json.dumps({"status": "ok", "patched": lab.patched}).encode())
            return
        if path.startswith("/api/items/"):
            item_id = path.rsplit("/", 1)[-1]
            owner_header = self.headers.get("Authorization", "")
            if item_id == "1":
                self._send(200, json.dumps({"id": 1, "owner": 1, "title": "Public sample item", "price": 10}).encode())
                return
            if item_id == "2":
                if lab.patched and owner_header != "Bearer item-2-owner-token":
                    self._send(403, json.dumps({"error": "forbidden"}).encode())
                    return
                self._send(
                    200,
                    json.dumps(
                        {
                            "id": 2,
                            "owner": 2,
                            "title": "Internal customer record",
                            "confidential": True,
                            "proof": LAB_FLAG,
                        }
                    ).encode(),
                )
                return
            self._send(404, json.dumps({"error": "not found"}).encode())
            return
        if path == "/search":
            q = qs.get("q", [""])[0]
            rendered = html.escape(q) if lab.patched else q
            body = f"<html><body><div id='result'>Results for: {rendered}</div></body></html>".encode()
            self._send(200, body, "text/html; charset=utf-8")
            return
        if path == "/redirect":
            target = qs.get("to", ["/"])[0]
            self._send(302, b"", "text/plain", {"Location": target})
            return
        self._send(404, json.dumps({"error": "not found"}).encode())


class VulnerableLab:
    """Context-managed local vulnerable HTTP target with patch toggle and counters."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self._server = ThreadingHTTPServer((host, port), _LabHandler)
        self._server.daemon_threads = True
        self._server.lab = self  # type: ignore[attr-defined]
        self._host, self._port = self._server.server_address[:2]
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._patched = False
        self._hits: dict[str, int] = {}
        self._requests: list[dict] = []

    @property
    def port(self) -> int:
        return self._port

    @property
    def base_url(self) -> str:
        return f"http://{self._host}:{self._port}"

    @property
    def patched(self) -> bool:
        with self._lock:
            return self._patched

    @property
    def hits(self) -> dict[str, int]:
        with self._lock:
            return dict(self._hits)

    @property
    def requests(self) -> list[dict]:
        with self._lock:
            return list(self._requests)

    def hit_count(self, path: str) -> int:
        with self._lock:
            return self._hits.get(path, 0)

    def set_patched(self, patched: bool) -> None:
        with self._lock:
            self._patched = bool(patched)

    def reset_counters(self) -> None:
        with self._lock:
            self._hits.clear()
            self._requests.clear()

    def start(self) -> "VulnerableLab":
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._server.serve_forever, name="vuln-lab", daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    def __enter__(self) -> "VulnerableLab":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()
