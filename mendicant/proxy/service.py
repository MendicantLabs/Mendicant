"""Embedded mitmproxy service with per-task listener attribution (PRD 11.2).

- CA generated once per install in ``proxy-data`` (``mitmproxy-ca.pem`` key 0600;
  public ``mitmproxy-ca-cert.pem``). Sandboxes only ever receive the public cert.
- One regular-mode listener per active task, bound to ``proxy``'s IP on that
  task's bridge (never 0.0.0.0), ports in ``18700..18999``.
- Attribution comes from the local destination socket that accepted the
  connection (``client_conn.sockname``), never from request headers.
- Control API binds ONLY to ``proxy``'s IP on ``ingest-net`` port 8791 and
  requires ``Authorization: Bearer <MENDICANT_INTERNAL_TOKEN>``. Health server
  binds ONLY to ``127.0.0.1:8792`` inside the proxy container.

Run with: ``python -m mendicant.proxy.service``
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import os
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, Request
from fastapi.responses import JSONResponse, Response

from mendicant.proxy.policy import ProxyUpstreamACL, ScopeRules
from mendicant.proxy.spool import MAX_SPOOL_BYTES_DEFAULT, SpoolBuffer
from mendicant.sandbox.policy import PROXY_PORT_MAX, PROXY_PORT_MIN

logger = logging.getLogger(__name__)

DEFAULT_CONTROL_PORT = 8791
DEFAULT_HEALTH_PORT = 8792


class ProxyServiceError(RuntimeError):
    def __init__(self, status_code: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail


def _canonical_ip(ip_text: str) -> Any | None:
    try:
        addr = ipaddress.ip_address(str(ip_text).split("%")[0])
        return getattr(addr, "ipv4_mapped", None) or addr
    except ValueError:
        return None


def ensure_ca_files(ca_dir: Path | str) -> tuple[Path, Path]:
    """Create or load the per-install mitmproxy CA. Return (public_pem, private_pem)."""
    ca_dir = Path(ca_dir)
    ca_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(ca_dir, 0o700)
    from mitmproxy import certs

    certs.CertStore.from_store(str(ca_dir), "mitmproxy", 2048)
    public_pem = ca_dir / "mitmproxy-ca-cert.pem"
    private_pem = ca_dir / "mitmproxy-ca.pem"
    if not public_pem.is_file() or not private_pem.is_file():
        raise ProxyServiceError(500, "ca_generation_failed", "mitmproxy CA files were not created")
    os.chmod(private_pem, 0o600)
    os.chmod(public_pem, 0o644)
    return public_pem, private_pem


@dataclass
class ListenerRuntime:
    task_id: str
    engagement_id: str | None
    port: int
    bind_ip: str
    bridge_name: str
    scope_snapshot_version: int
    network_mode: str
    scope_dict: dict[str, Any]
    scope_rules: ScopeRules
    acl: ProxyUpstreamACL
    stats: dict[str, int] = field(default_factory=lambda: {"allowed": 0, "blocked": 0, "captured": 0, "errors": 0})
    last_block: dict[str, Any] | None = None
    master: Any | None = None
    master_task: asyncio.Task | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "engagement_id": self.engagement_id,
            "port": self.port,
            "bind_ip": self.bind_ip,
            "bridge_name": self.bridge_name,
            "scope_snapshot_version": self.scope_snapshot_version,
            "network_mode": self.network_mode,
            "running": self.master_task is not None and not self.master_task.done(),
            "stats": dict(self.stats),
            "last_block": self.last_block,
        }


def _make_response(status: int, body: bytes, headers: dict[str, str]) -> Any:
    from mitmproxy.http import Response as MitmResponse

    return MitmResponse.make(status, body, headers)


class MendicantMitmAddon:
    """mitmproxy addon: scope enforcement on CONNECT/HTTP and evidence capture."""

    def __init__(self, runtime: "ProxyRuntime") -> None:
        self.runtime = runtime

    # mitmproxy lifecycle hooks (kept minimal so one instance per master is clean)
    def load(self, loader) -> None:  # pragma: no cover - mitmproxy lifecycle call
        return None

    def _sockname(self, flow: Any) -> tuple[Any, int] | None:
        sc = getattr(getattr(flow, "client_conn", None), "sockname", None)
        if isinstance(sc, (tuple, list)) and len(sc) >= 2:
            return sc[0], int(sc[1])
        return None

    def _note_anomalies(self, flow: Any, lr: ListenerRuntime) -> None:
        headers = getattr(flow.request, "headers", {}) or {}
        names = {str(k).lower() for k in headers.keys()}
        for suspicious in ("x-mendicant-task", "x-forwarded-for"):
            if suspicious in names:
                self.runtime.attribution_anomalies += 1
                lr.stats["anomalies"] = lr.stats.get("anomalies", 0) + 1
                logger.warning(
                    "proxy attribution header anomaly task_id=%s header=%s (ignored for attribution)",
                    lr.task_id,
                    suspicious,
                )

    def _block(self, flow: Any, lr: ListenerRuntime, code: str, reason: str) -> None:
        lr.stats["blocked"] += 1
        lr.last_block = {
            "code": code,
            "reason": reason,
            "host": str(getattr(flow.request, "host", ""))[:255],
            "port": int(getattr(flow.request, "port", 0) or 0),
            "at_unix": round(time.time(), 3),
        }
        flow.metadata["mendicant_blocked"] = True
        payload = json.dumps({"error": "proxy_scope_denied", "code": code, "detail": reason}).encode("utf-8")
        flow.response = _make_response(
            403,
            payload,
            {
                "Content-Type": "application/json",
                "Content-Length": str(len(payload)),
                "X-Mendicant-Proxy-Blocked": code[:64],
                "Connection": "close",
            },
        )

    def _authorize(self, flow: Any, host: str, port: int) -> ListenerRuntime | None:
        sock = self._sockname(flow)
        lr = self.runtime.listener_for_sockname(sock)
        if lr is None:
            self.runtime.unrecognized_blocks += 1
            flow.metadata["mendicant_blocked"] = True
            payload = json.dumps({"error": "proxy_listener_unrecognized"}).encode("utf-8")
            flow.response = _make_response(403, payload, {"Content-Type": "application/json", "Connection": "close"})
            return None
        self._note_anomalies(flow, lr)
        decision = lr.acl.check(host, port)
        if not decision.allowed:
            self._block(flow, lr, decision.code, decision.reason)
            return None
        lr.stats["allowed"] += 1
        flow.metadata["mendicant_task_id"] = lr.task_id
        return lr

    def http_connect(self, flow: Any) -> None:
        req = flow.request
        host = str(getattr(req, "host", "") or "")
        try:
            port = int(getattr(req, "port", 0) or 443)
        except (TypeError, ValueError):
            port = 443
        self._authorize(flow, host, port)

    def requestheaders(self, flow: Any) -> None:
        req = flow.request
        if str(getattr(req, "method", "")).upper() == "CONNECT":
            # Handled by http_connect hook in mitmproxy 12.
            return
        pretty_host = getattr(req, "pretty_host", None)
        host = str(pretty_host or getattr(req, "host", "") or "")
        try:
            port = int(getattr(req, "port", 0) or (443 if getattr(req, "scheme", "http") == "https" else 80))
        except (TypeError, ValueError):
            port = 80
        self._authorize(flow, host, port)

    def response(self, flow: Any) -> None:
        meta = getattr(flow, "metadata", {}) or {}
        if meta.get("mendicant_blocked"):
            return
        resp = getattr(flow, "response", None)
        if resp is not None:
            # This header is reserved for synthetic proxy denials. An origin must
            # not spoof a denial or suppress evidence capture by reflecting it.
            try:
                for header_name in list(resp.headers.keys()):
                    if str(header_name).lower() == "x-mendicant-proxy-blocked":
                        del resp.headers[header_name]
            except Exception:
                pass
        try:
            rheaders = {str(k): str(v) for k, v in resp.headers.items()} if resp is not None else {}
        except Exception:
            rheaders = {}
        sock = self._sockname(flow)
        lr = self.runtime.listener_for_sockname(sock)
        if lr is None:
            return
        req = flow.request
        req_headers = {str(k): str(v) for k, v in (getattr(req, "headers", {}) or {}).items()}
        try:
            req_raw = bytes(getattr(req, "content", b"") or b"")
        except Exception:
            req_raw = b""
        if resp is not None:
            try:
                res_raw = bytes(getattr(resp, "content", b"") or b"")
            except Exception:
                res_raw = b""
        else:
            res_raw = b""
        duration_ms = None
        try:
            t0 = float(getattr(req, "timestamp_start", 0) or 0)
            t1 = float(getattr(resp, "timestamp_end", 0) or 0) if resp is not None else 0
            if t0 and t1 and t1 >= t0:
                duration_ms = round((t1 - t0) * 1000.0, 2)
        except Exception:
            duration_ms = None

        item = {
            "method": str(getattr(req, "method", "GET") or "GET")[:16],
            "scheme": str(getattr(req, "scheme", "http") or "http"),
            "host": str(getattr(req, "host", "") or "")[:255],
            "port": int(getattr(req, "port", 80) or 80),
            "path": str(getattr(req, "path", "/") or "/")[:8192],
            "url": str(getattr(req, "pretty_url", "") or "")[:8192],
            "status_code": int(getattr(resp, "status_code", 200)) if resp is not None else None,
            "req_headers": req_headers,
            "res_headers": rheaders,
            "duration_ms": duration_ms,
            "task_tag": lr.task_id,
            "engagement_id": lr.engagement_id or lr.task_id,
        }
        prepared = self.runtime.spool.prepare_item(item, req_raw, res_raw)
        self.runtime.spool.record_prepared(prepared)
        lr.stats["captured"] += 1

    def error(self, flow: Any) -> None:
        meta = getattr(flow, "metadata", {}) or {}
        if meta.get("mendicant_blocked"):
            return
        lr = self.runtime.listener_for_sockname(self._sockname(flow))
        if lr is not None:
            lr.stats["errors"] += 1


class ProxyRuntime:
    def __init__(
        self,
        *,
        ca_dir: Path | str,
        spool: SpoolBuffer,
        internal_token: str,
        control_cidrs: list[str] | None = None,
        extra_loopback_deny_ports: set[int] | None = None,
        ssl_insecure: bool = False,
        port_range: tuple[int, int] = (PROXY_PORT_MIN, PROXY_PORT_MAX),
        start_masters: bool = True,
    ) -> None:
        self.ca_dir = Path(ca_dir)
        self.spool = spool
        self.internal_token = internal_token
        self.control_cidrs = list(control_cidrs or [])
        self.extra_loopback_deny_ports = set(extra_loopback_deny_ports or ())
        self.ssl_insecure = bool(ssl_insecure)
        self.port_range = port_range
        self.start_masters = bool(start_masters)
        self.public_cert_path: Path | None = None
        self.private_key_path: Path | None = None
        self.listeners: dict[str, ListenerRuntime] = {}
        self.port_index: dict[int, str] = {}
        self.attribution_anomalies = 0
        self.unrecognized_blocks = 0
        self._lock = asyncio.Lock()
        self._stopping = False

    def ensure_ca(self) -> tuple[Path, Path]:
        if self.public_cert_path is None or not self.public_cert_path.is_file():
            self.public_cert_path, self.private_key_path = ensure_ca_files(self.ca_dir)
        return self.public_cert_path, self.private_key_path

    def listener_for_sockname(self, sockname: tuple[Any, int] | None) -> ListenerRuntime | None:
        if sockname is None:
            return None
        local_ip_raw, local_port = sockname
        task_id = self.port_index.get(int(local_port))
        if task_id is None:
            return None
        lr = self.listeners.get(task_id)
        if lr is None:
            return None
        local_ip = _canonical_ip(local_ip_raw)
        bind_ip = _canonical_ip(lr.bind_ip)
        if local_ip is None or bind_ip is None or local_ip != bind_ip:
            return None
        return lr

    def _validate_spec(self, body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ProxyServiceError(400, "invalid_body", "Listener body must be a JSON object")
        task_id = body.get("task_id")
        if not isinstance(task_id, str) or not (1 <= len(task_id) <= 64) or not all(c.isalnum() or c in "-_" for c in task_id):
            raise ProxyServiceError(400, "invalid_task_id", "task_id must be 1..64 [A-Za-z0-9_-]")
        bind_ip = body.get("bind_ip")
        if not isinstance(bind_ip, str) or _canonical_ip(bind_ip) is None:
            raise ProxyServiceError(400, "invalid_bind_ip", "bind_ip must be a concrete IP address of the proxy on the task bridge")
        if str(bind_ip) in ("0.0.0.0", "::"):
            raise ProxyServiceError(403, "wildcard_bind_forbidden", "Task listeners must never bind to 0.0.0.0 or ::")
        try:
            port = int(body.get("port"))
        except (TypeError, ValueError):
            raise ProxyServiceError(400, "invalid_port", "port must be an integer")
        if not (self.port_range[0] <= port <= self.port_range[1]) or not (1 <= port <= 65535):
            raise ProxyServiceError(400, "port_outside_pool", f"port must be inside {self.port_range[0]}..{self.port_range[1]}")
        scope_dict = body.get("scope")
        if scope_dict is not None and not isinstance(scope_dict, dict):
            raise ProxyServiceError(400, "invalid_scope", "scope must be a JSON object")
        scope_dict = scope_dict or {}
        try:
            scope_rules = ScopeRules.from_dict(scope_dict)
        except Exception as exc:
            raise ProxyServiceError(400, "invalid_scope", f"Invalid scope: {exc}") from exc
        network_mode = body.get("network_mode") or "bridge_egress"
        if network_mode not in ("bridge_egress", "proxy_only"):
            raise ProxyServiceError(400, "invalid_network_mode", "network_mode must be bridge_egress or proxy_only")
        version = body.get("scope_snapshot_version", 1)
        if isinstance(version, bool) or not isinstance(version, int) or version < 0:
            raise ProxyServiceError(400, "invalid_scope_version", "scope_snapshot_version must be a non-negative integer")
        eng_id = body.get("engagement_id")
        return {
            "task_id": task_id,
            "engagement_id": str(eng_id) if eng_id else task_id,
            "port": port,
            "bind_ip": str(bind_ip),
            "bridge_name": str(body.get("bridge_name") or f"mend-sb-{task_id[:12]}")[:80],
            "scope_snapshot_version": version,
            "network_mode": network_mode,
            "scope_dict": scope_dict,
            "scope_rules": scope_rules,
        }

    def _acl_for(self, spec: dict[str, Any]) -> ProxyUpstreamACL:
        return ProxyUpstreamACL(
            spec["scope_rules"],
            control_cidrs=self.control_cidrs,
            extra_loopback_deny_ports=self.extra_loopback_deny_ports,
            resolve_dns=True,
        )

    async def _start_master(self, lr: ListenerRuntime) -> None:
        from mitmproxy import options
        from mitmproxy.tools.dump import DumpMaster

        self.ensure_ca()
        loop = asyncio.get_running_loop()
        opts = options.Options(
            listen_host=lr.bind_ip,
            listen_port=lr.port,
            confdir=str(self.ca_dir),
            mode=["regular"],
            ssl_insecure=self.ssl_insecure,
        )
        try:
            master = DumpMaster(opts, loop=loop, with_termlog=False, with_dumper=False)
        except Exception as exc:
            raise ProxyServiceError(500, "master_create_failed", f"DumpMaster create failed: {type(exc).__name__}") from exc
        master.addons.add(MendicantMitmAddon(self))
        lr.master = master
        lr.master_task = loop.create_task(master.run(), name=f"mendicant-mitm-{lr.task_id[:8]}")
        self.ensure_ca()

        # Probe readiness with a bare TCP connect to the bound listener socket.
        deadline = time.monotonic() + 6.0
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if lr.master_task.done():
                exc = lr.master_task.exception()
                raise ProxyServiceError(502, "listener_bind_failed", f"Listener task exited: {type(exc).__name__ if exc else 'stopped'}") from exc
            try:
                reader, writer = await asyncio.wait_for(asyncio.open_connection(lr.bind_ip, lr.port), timeout=0.5)
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
                return
            except Exception as exc:
                last_err = exc
                await asyncio.sleep(0.1)
        master.shutdown()
        try:
            await asyncio.wait_for(lr.master_task, timeout=3.0)
        except Exception:
            pass
        raise ProxyServiceError(502, "listener_not_ready", f"Listener {lr.bind_ip}:{lr.port} did not become ready: {last_err}")

    async def _stop_master(self, lr: ListenerRuntime) -> None:
        master, task = lr.master, lr.master_task
        lr.master = None
        lr.master_task = None
        if master is not None:
            try:
                master.shutdown()
            except Exception:
                pass
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except Exception:
                task.cancel()
                try:
                    await task
                except Exception:
                    pass

    async def execute_http(self, task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Execute one HTTP hop through the server-selected task listener.

        Redirect policy remains app-side. Request secrets cross only the
        authenticated control channel and are never logged or spooled here.
        """
        import httpx

        lr = self.listeners.get(task_id)
        if lr is None:
            raise ProxyServiceError(404, "listener_not_found", "Task listener is not registered")
        url = str(body.get("url") or "").strip()
        method = str(body.get("method") or "GET").upper()
        if not url or len(url) > 8192 or not url.startswith(("http://", "https://")):
            raise ProxyServiceError(400, "invalid_http_url", "A bounded HTTP(S) URL is required")
        if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}:
            raise ProxyServiceError(400, "invalid_http_method", "Unsupported HTTP method")
        raw_headers = body.get("headers") or {}
        if not isinstance(raw_headers, dict) or len(raw_headers) > 100:
            raise ProxyServiceError(400, "invalid_http_headers", "At most 100 request headers are allowed")
        headers: dict[str, str] = {}
        for key, value in raw_headers.items():
            name, val = str(key), str(value)
            if len(name) > 256 or len(val) > 16384 or "\r" in name + val or "\n" in name + val:
                raise ProxyServiceError(400, "invalid_http_headers", "Invalid or oversized request header")
            if name.lower() in {"host", "content-length", "connection", "transfer-encoding"}:
                continue
            headers[name] = val
        try:
            request_body = base64.b64decode(body.get("body_b64") or "", validate=True)
        except (ValueError, TypeError) as exc:
            raise ProxyServiceError(400, "invalid_http_body", "Request body must be valid base64") from exc
        if len(request_body) > 2 * 1024 * 1024:
            raise ProxyServiceError(413, "http_body_too_large", "Request body exceeds 2 MiB")
        try:
            timeout_s = min(300.0, max(1.0, float(body.get("timeout_s") or 30.0)))
        except (TypeError, ValueError) as exc:
            raise ProxyServiceError(400, "invalid_http_timeout", "Invalid target timeout") from exc

        public_ca, _ = self.ensure_ca()
        started = time.monotonic()
        async def _perform_target_request() -> dict[str, Any]:
            async with httpx.AsyncClient(
                proxy=f"http://{lr.bind_ip}:{lr.port}",
                verify=str(public_ca),
                trust_env=False,
                follow_redirects=False,
                timeout=httpx.Timeout(timeout_s),
            ) as client:
                async with client.stream(
                    method,
                    url,
                    headers=headers,
                    content=request_body if method not in {"GET", "HEAD"} else None,
                ) as response:
                    chunks: list[bytes] = []
                    size = 0
                    truncated = False
                    async for chunk in response.aiter_bytes():
                        room = 2 * 1024 * 1024 - size
                        if room <= 0:
                            truncated = True
                            break
                        chunks.append(chunk[:room])
                        size += min(room, len(chunk))
                        if len(chunk) > room:
                            truncated = True
                            break
                    response_body = b"".join(chunks)
                    response_headers = {str(k): str(v) for k, v in response.headers.items()}
                    result: dict[str, Any] = {
                        "status_code": int(response.status_code),
                        "reason": str(response.reason_phrase or "")[:200],
                        "headers": response_headers,
                        "body_b64": base64.b64encode(response_body).decode("ascii"),
                        "truncated": truncated,
                        "duration_ms": (time.monotonic() - started) * 1000.0,
                        "listener": lr.summary(),
                    }
                    block_code = next(
                        (value for key, value in response_headers.items() if key.lower() == "x-mendicant-proxy-blocked"),
                        None,
                    )
                    if int(response.status_code) == 403 and block_code:
                        result["proxy_denial"] = {
                            "code": block_code[:64],
                            "reason": str((lr.last_block or {}).get("reason") or "proxy_scope_denied")[:500],
                            "host": str((lr.last_block or {}).get("host") or "")[:255],
                            "port": int((lr.last_block or {}).get("port") or 0),
                            "scope_snapshot_version": int(lr.scope_snapshot_version),
                        }
                    return result

        try:
            # Per-operation httpx timeouts do not bound a slow-drip response.
            # This deadline covers connection, headers, body streaming, and cleanup.
            return await asyncio.wait_for(_perform_target_request(), timeout=timeout_s)
        except (httpx.TimeoutException, asyncio.TimeoutError):
            return {
                "timed_out": True,
                "duration_ms": (time.monotonic() - started) * 1000.0,
                "listener": lr.summary(),
            }
        except httpx.HTTPError as exc:
            raise ProxyServiceError(502, "task_http_transport_failed", type(exc).__name__) from exc

    async def register_listener(self, body: dict[str, Any]) -> dict[str, Any]:
        spec = self._validate_spec(body)
        async with self._lock:
            task_id = spec["task_id"]
            existing = self.listeners.get(task_id)
            owner = self.port_index.get(spec["port"])
            if owner is not None and owner != task_id:
                raise ProxyServiceError(409, "proxy_port_in_use", f"Port {spec['port']} belongs to another task listener")

            if existing is not None:
                same_socket = existing.port == spec["port"] and existing.bind_ip == spec["bind_ip"]
                if same_socket:
                    # Hot-update scope snapshot on the running listener (no socket restart).
                    self.port_index.pop(existing.port, None)
                    existing.engagement_id = spec["engagement_id"]
                    existing.bridge_name = spec["bridge_name"]
                    existing.scope_snapshot_version = spec["scope_snapshot_version"]
                    existing.network_mode = spec["network_mode"]
                    existing.scope_dict = spec["scope_dict"]
                    existing.scope_rules = spec["scope_rules"]
                    existing.acl = self._acl_for(spec)
                    self.port_index[spec["port"]] = task_id
                    self.listeners[task_id] = existing
                    return {**existing.summary(), "updated": True, "restarted": False}

                self.port_index.pop(existing.port, None)
                self.listeners.pop(task_id, None)
                await self._stop_master(existing)

            lr = ListenerRuntime(
                task_id=spec["task_id"],
                engagement_id=spec["engagement_id"],
                port=spec["port"],
                bind_ip=spec["bind_ip"],
                bridge_name=spec["bridge_name"],
                scope_snapshot_version=spec["scope_snapshot_version"],
                network_mode=spec["network_mode"],
                scope_dict=spec["scope_dict"],
                scope_rules=spec["scope_rules"],
                acl=self._acl_for(spec),
            )
            self.listeners[task_id] = lr
            self.port_index[lr.port] = task_id
            try:
                if self.start_masters:
                    await self._start_master(lr)
            except Exception:
                self.listeners.pop(task_id, None)
                self.port_index.pop(lr.port, None)
                await self._stop_master(lr)
                raise
            return {**lr.summary(), "updated": False, "restarted": existing is not None}

    async def unregister_listener(self, task_id: str) -> bool:
        async with self._lock:
            lr = self.listeners.pop(task_id, None)
            if lr is None:
                return False
            self.port_index.pop(lr.port, None)
            await self._stop_master(lr)
            return True

    async def shutdown(self) -> None:
        self._stopping = True
        for task_id in list(self.listeners.keys()):
            await self.unregister_listener(task_id)


def create_control_app(
    runtime: ProxyRuntime,
    spool: SpoolBuffer,
    *,
    token: str | None = None,
) -> FastAPI:
    app = FastAPI(title="Mendicant proxy control", version="0.2.0a1", docs_url=None, redoc_url=None)
    expected_token = token if token is not None else runtime.internal_token

    @app.middleware("http")
    async def _auth(request: Request, call_next):
        if not expected_token:
            return JSONResponse(status_code=503, content={"code": "proxy_token_not_configured"})
        if request.headers.get("origin"):
            return JSONResponse(status_code=403, content={"code": "browser_origin_forbidden"})
        auth = request.headers.get("authorization") or ""
        supplied = auth[7:] if auth.lower().startswith("bearer ") else ""
        if not supplied or not __import__("hmac").compare_digest(supplied.encode(), expected_token.encode()):
            return JSONResponse(status_code=401, content={"code": "unauthorized"})
        return await call_next(request)

    @app.exception_handler(ProxyServiceError)
    async def _svc_err(_req: Request, exc: ProxyServiceError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"code": exc.code, "detail": exc.detail})

    @app.get("/v1/status")
    async def status() -> dict[str, Any]:
        pub_path, _ = runtime.ensure_ca()
        return {
            "ok": True,
            "listeners": len(runtime.listeners),
            "attribution_anomalies": runtime.attribution_anomalies,
            "spool": spool.stats(),
            "ca_public_cert_present": pub_path.is_file(),
        }

    @app.get("/v1/ca-cert")
    async def ca_cert() -> Response:
        pub_path, _ = runtime.ensure_ca()
        return Response(content=pub_path.read_bytes(), media_type="application/x-pem-file")

    @app.get("/v1/listeners")
    async def list_listeners() -> dict[str, Any]:
        items = [lr.summary() for lr in runtime.listeners.values()]
        return {"items": items, "total": len(items)}

    @app.post("/v1/listeners/{task_id}/http")
    async def post_listener_http(task_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return await runtime.execute_http(task_id, body)

    @app.get("/v1/listeners/{task_id}")
    async def get_listener(task_id: str) -> Any:
        lr = runtime.listeners.get(task_id)
        if lr is None:
            return JSONResponse(status_code=404, content={"code": "listener_not_found"})
        return lr.summary()

    @app.post("/v1/listeners")
    async def post_listener(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        return await runtime.register_listener(body)

    @app.put("/v1/listeners/{task_id}")
    async def put_listener(task_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        if "task_id" in body and body["task_id"] != task_id:
            raise ProxyServiceError(400, "task_id_mismatch", "Body task_id does not match path task_id")
        merged = dict(body, task_id=task_id)
        if task_id not in runtime.listeners and "port" not in merged:
            raise ProxyServiceError(404, "listener_not_found")
        return await runtime.register_listener(merged)

    @app.delete("/v1/listeners/{task_id}")
    async def delete_listener(task_id: str) -> dict[str, Any]:
        removed = await runtime.unregister_listener(task_id)
        return {"task_id": task_id, "removed": removed}

    return app


def create_health_app(runtime: ProxyRuntime, spool: SpoolBuffer) -> FastAPI:
    app = FastAPI(title="Mendicant proxy health", docs_url=None, redoc_url=None)

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {
            "ok": True,
            "listeners": len(runtime.listeners),
            "pending_spool_files": int(spool.stats().get("spool_files", 0)),
        }

    return app


def detect_ingest_ip(route_path: str = "/proc/net/route") -> str:
    """Pick proxy's IPv4 on the internal ``ingest-net`` interface.

    On Linux/Docker an ``internal: true`` bridge has no default gateway route,
    whereas ``public-egress-net`` carries the container's default route. Reading
    ``/proc/net/route`` needs no Docker socket and cannot confuse task bridges
    attached after startup.
    """
    override = os.environ.get("MENDICANT_PROXY_INGEST_IP")
    if override:
        if _canonical_ip(override) is None:
            raise ProxyServiceError(500, "invalid_ingest_ip_override", "MENDICANT_PROXY_INGEST_IP is not a valid IP")
        return override

    default_ifaces: set[str] = set()
    try:
        with open(route_path, encoding="utf-8") as fh:
            next(fh, None)
            for line in fh:
                parts = line.split()
                if len(parts) >= 4 and parts[1] == "00000000":
                    gw = int(parts[2], 16)
                    if gw != 0:
                        default_ifaces.add(parts[0])
    except OSError:
        pass

    import fcntl
    import socket
    import struct

    candidates: list[tuple[str, str]] = []
    for name in os.listdir("/sys/class/net") if os.path.isdir("/sys/class/net") else []:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            packed = struct.pack("256s", name[:15].encode("utf-8"))
            res = fcntl.ioctl(s.fileno(), 0x8915, packed)  # SIOCGIFADDR
            ip = socket.inet_ntoa(res[20:24])
            candidates.append((name, ip))
        except OSError:
            continue
        finally:
            s.close()

    no_default = [(name, ip) for name, ip in candidates if name != "lo" and name not in default_ifaces]
    if len(no_default) == 1:
        return no_default[0][1]
    if no_default:
        # Prefer an internal bridge address (Docker bridge subnet 172.x typically) deterministically.
        no_default.sort(key=lambda x: x[0])
        return no_default[0][1]
    raise ProxyServiceError(500, "ingest_ip_not_found", "Could not locate proxy IP on internal ingest-net interface")


def _ingest_subnet_cidr(ingest_ip: str) -> str | None:
    """Best-effort: the CIDR subnet of the interface holding ``ingest_ip``.

    H-02: seeds ``control_nets`` with the proxy's own ingest/management subnet
    so that network is never an upstream target, even when
    ``MENDICANT_CONTROL_NET_CIDRS`` is unset. Returns ``None`` whenever the
    subnet cannot be determined (no matching interface, missing sysfs, ioctl
    failure, non-IPv4); callers must then fall back to explicit configuration.
    Never raises.
    """
    import fcntl
    import socket
    import struct

    try:
        target = ipaddress.ip_address(ingest_ip)
    except ValueError:
        return None
    if target.version != 4:
        return None
    net_dir = "/sys/class/net"
    if not os.path.isdir(net_dir):
        return None
    for name in os.listdir(net_dir):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            packed = struct.pack("256s", name[:15].encode("utf-8"))
            ip_res = fcntl.ioctl(s.fileno(), 0x8915, packed)  # SIOCGIFADDR
            ip = socket.inet_ntoa(ip_res[20:24])
            if ip != ingest_ip:
                continue
            mask_res = fcntl.ioctl(s.fileno(), 0x891B, packed)  # SIOCGIFNETMASK
            mask = socket.inet_ntoa(mask_res[20:24])
            return str(ipaddress.ip_network(f"{ip}/{mask}", strict=False))
        except (OSError, ValueError):
            continue
        finally:
            s.close()
    return None


def parse_extra_loopback_deny_ports(raw: str | None) -> set[int]:
    """Parse comma-separated extra loopback deny ports (1..65535). Fails fast on invalid input."""
    out: set[int] = set()
    for part in (raw or "").split(","):
        tok = part.strip()
        if not tok:
            continue
        if not tok.isdigit() or not (1 <= int(tok) <= 65535):
            raise ValueError(
                f"invalid MENDICANT_PROXY_EXTRA_LOOPBACK_DENY_PORTS entry: {part!r}"
            )
        out.add(int(tok))
    return out


async def main_async() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    token = os.environ.get("MENDICANT_INTERNAL_TOKEN") or ""
    if not token:
        raise SystemExit("MENDICANT_INTERNAL_TOKEN is required for proxy service")

    ca_dir = Path(os.environ.get("MENDICANT_PROXY_CA_DIR") or "/data/proxy")
    ingest_url = os.environ.get("MENDICANT_APP_INGEST_URL") or "http://app:8787/internal/traffic/ingest"
    control_cidrs = [c.strip() for c in (os.environ.get("MENDICANT_CONTROL_NET_CIDRS") or "").split(",") if c.strip()]
    try:
        extra_loopback_deny_ports = parse_extra_loopback_deny_ports(
            os.environ.get("MENDICANT_PROXY_EXTRA_LOOPBACK_DENY_PORTS")
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    ssl_insecure = (os.environ.get("MENDICANT_PROXY_SSL_INSECURE") or "").strip().lower() in ("1", "true", "yes")
    if ssl_insecure:
        logger.warning("MENDICANT_PROXY_SSL_INSECURE enabled: upstream TLS verification disabled (lab-only setting)")
    spool_max = int(os.environ.get("MENDICANT_PROXY_SPOOL_MAX_BYTES") or MAX_SPOOL_BYTES_DEFAULT)

    ingest_ip = detect_ingest_ip()
    # H-02: seed control_nets with the proxy's own ingest subnet so the
    # management network is never an upstream target, even when
    # MENDICANT_CONTROL_NET_CIDRS is unset. Explicit CIDRs are preserved;
    # the helper returns None (no-op) when the subnet cannot be determined.
    ingest_subnet = _ingest_subnet_cidr(ingest_ip)
    if ingest_subnet and ingest_subnet not in control_cidrs:
        control_cidrs.append(ingest_subnet)
        logger.info("proxy control_nets seeded with ingest subnet %s", ingest_subnet)
    control_port = int(os.environ.get("MENDICANT_PROXY_CONTROL_PORT") or DEFAULT_CONTROL_PORT)
    health_port = int(os.environ.get("MENDICANT_PROXY_HEALTH_PORT") or DEFAULT_HEALTH_PORT)

    spool = SpoolBuffer(
        spool_dir=ca_dir / "spool",
        ingest_url=ingest_url,
        internal_token=token,
        max_spool_bytes=spool_max,
    )
    runtime = ProxyRuntime(
        ca_dir=ca_dir,
        spool=spool,
        internal_token=token,
        control_cidrs=control_cidrs,
        extra_loopback_deny_ports=extra_loopback_deny_ports,
        ssl_insecure=ssl_insecure,
        start_masters=True,
    )
    runtime.ensure_ca()
    await spool.start()

    control_app = create_control_app(runtime, spool, token=token)
    health_app = create_health_app(runtime, spool)

    import uvicorn

    control_cfg = uvicorn.Config(
        control_app,
        host=ingest_ip,
        port=control_port,
        workers=1,
        log_level="info",
        access_log=False,
        loop="asyncio",
        lifespan="off",
    )
    health_cfg = uvicorn.Config(
        health_app,
        host="127.0.0.1",
        port=health_port,
        workers=1,
        log_level="info",
        access_log=False,
        loop="asyncio",
        lifespan="off",
    )
    control_server = uvicorn.Server(control_cfg)
    health_server = uvicorn.Server(health_cfg)

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()

    def _on_signal() -> None:
        control_server.should_exit = True
        health_server.should_exit = True
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _on_signal)
        except NotImplementedError:
            pass

    logger.info("proxy control listening on %s:%s (ingest-net only); health on 127.0.0.1:%s", ingest_ip, control_port, health_port)
    try:
        await asyncio.gather(control_server.serve(), health_server.serve())
    finally:
        await runtime.shutdown()
        await spool.stop()


def main() -> None:
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
