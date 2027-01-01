"""M2 proxy addon unit tests plus REAL loopback HTTP and HTTPS MITM tests.

The real loopback tests start mitmproxy's actual DumpMaster bound to concrete
127.0.0.1 ports (not mocks) and drive real httpx clients through them.
"""

from __future__ import annotations

import asyncio
import http.server
import socket
import ssl
import threading
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from datetime import datetime, timedelta, timezone

from mendicant.proxy.service import (
    MendicantMitmAddon,
    ProxyRuntime,
    ProxyServiceError,
    create_control_app,
    create_health_app,
)
from mendicant.proxy.spool import SpoolBuffer

pytestmark = [
    pytest.mark.filterwarnings("ignore:tagMap is deprecated:DeprecationWarning", "ignore:typeMap is deprecated:DeprecationWarning"),
]

INTERNAL_TOKEN = "proxy-internal-token-unit-tests-999"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class FakeSpool:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []
        self.stats_dict = {"dropped_flows": 0, "spool_files": 0}

    def prepare_item(self, item: dict[str, Any], req_raw: bytes, res_raw: bytes) -> dict[str, Any]:
        out = dict(item)
        out["req_body"] = req_raw.decode("utf-8", errors="replace")
        out["res_body"] = res_raw.decode("utf-8", errors="replace")
        return out

    def record_prepared(self, item: dict[str, Any]) -> None:
        self.items.append(item)

    def stats(self) -> dict[str, Any]:
        return dict(self.stats_dict)


class FakeFlow:
    def __init__(self, *, local_port: int, bind_ip: str = "127.0.0.1", method: str = "GET", host: str = "10.1.2.3", port: int = 80, scheme: str = "http", path: str = "/x", headers: dict | None = None, body: bytes = b"") -> None:
        self.client_conn = SimpleNamespace(sockname=(bind_ip, local_port), peername=("10.0.0.9", 44444))
        self.request = SimpleNamespace(
            method=method,
            host=host,
            port=port,
            scheme=scheme,
            path=path,
            pretty_host=host,
            pretty_url=f"{scheme}://{host}:{port}{path}",
            headers=headers or {},
            content=body,
            timestamp_start=100.0,
        )
        self.response = None
        self.metadata: dict[str, Any] = {}


def _scope_for(port: int) -> dict:
    return {"allowed_networks": ["127.0.0.1/32"], "allowed_domains": [], "allowed_ports": [port]}


@pytest.mark.asyncio
async def test_unit_attribution_by_socket_and_per_task_isolation(tmp_path):
    spool = FakeSpool()
    rt = ProxyRuntime(ca_dir=tmp_path / "ca", spool=spool, internal_token=INTERNAL_TOKEN, start_masters=False, port_range=(18700, 18999))
    # Unit tests use explicit CIDR 10.0.0.0/8 for clean non-loopback IP assertions.
    await rt.register_listener({
        "task_id": "taskA", "engagement_id": "engA", "port": 18701, "bind_ip": "127.0.0.1",
        "bridge_name": "mend-sb-taskA", "scope_snapshot_version": 1, "network_mode": "bridge_egress",
        "scope": {"allowed_networks": ["10.0.0.0/8"], "allowed_ports": [80]},
    })
    await rt.register_listener({
        "task_id": "taskB", "engagement_id": "engB", "port": 18702, "bind_ip": "127.0.0.1",
        "bridge_name": "mend-sb-taskB", "scope_snapshot_version": 1, "network_mode": "proxy_only",
        "scope": {"allowed_networks": ["172.16.0.0/16"], "allowed_ports": [80]},
    })
    addon = MendicantMitmAddon(rt)

    # Same target on A's listener allowed, on B's listener blocked -> attribution comes from socket.
    fA = FakeFlow(local_port=18701, host="10.1.2.3", port=80)
    addon.requestheaders(fA)
    assert fA.response is None and fA.metadata["mendicant_task_id"] == "taskA"

    fB = FakeFlow(local_port=18702, host="10.1.2.3", port=80)
    addon.requestheaders(fB)
    assert fB.response is not None and fB.response.status_code == 403
    assert fB.metadata["mendicant_blocked"] is True
    assert rt.listeners["taskB"].stats["blocked"] == 1

    # Target B allows is allowed on B
    fB2 = FakeFlow(local_port=18702, host="172.16.5.5", port=80)
    addon.requestheaders(fB2)
    assert fB2.response is None and fB2.metadata["mendicant_task_id"] == "taskB"

    # Forged attribution header ignored and logged as anomaly
    fForged = FakeFlow(local_port=18701, host="10.1.2.3", port=80, headers={"X-Mendicant-Task": "taskB", "X-Forwarded-For": "1.2.3.4"})
    addon.requestheaders(fForged)
    assert fForged.metadata["mendicant_task_id"] == "taskA"
    assert rt.attribution_anomalies == 2  # one per forged header

    # Blocked synthetic responses never spool as evidence; real responses spool with task attribution.
    addon.response(fB)
    assert len(spool.items) == 0

    fA.response = SimpleNamespace(
        status_code=200, headers={"Content-Type": "text/plain"}, content=b"ok", timestamp_end=100.05
    )
    addon.response(fA)
    assert len(spool.items) == 1
    assert spool.items[0]["engagement_id"] == "engA" and spool.items[0]["task_tag"] == "taskA"
    assert spool.items[0]["res_body"] == "ok"

    # CONNECT out-of-scope blocked in http_connect hook before tunnel
    fc = FakeFlow(local_port=18702, method="CONNECT", host="10.1.2.3", port=443)
    addon.http_connect(fc)
    assert fc.response is not None and fc.response.status_code == 403

    # Socket IP mismatch with bind_ip fails closed as unrecognized listener.
    fWrong = FakeFlow(local_port=18701, bind_ip="10.99.99.99", host="10.1.2.3", port=80)
    addon.requestheaders(fWrong)
    assert fWrong.response is not None and fWrong.response.status_code == 403
    assert rt.unrecognized_blocks == 1


@pytest.mark.asyncio
async def test_control_api_auth_validation_and_ca_cert(tmp_path):
    spool = FakeSpool()
    rt = ProxyRuntime(ca_dir=tmp_path / "ca", spool=spool, internal_token=INTERNAL_TOKEN, start_masters=False, port_range=(18700, 18999))
    ctrl = create_control_app(rt, spool, token=INTERNAL_TOKEN)
    health = create_health_app(rt, spool)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ctrl), base_url="http://proxy", timeout=10) as c:
        h = {"Authorization": f"Bearer {INTERNAL_TOKEN}"}
        assert (await c.get("/v1/status")).status_code == 401
        # Wildcard bind rejected even with valid auth
        r_wild = await c.post("/v1/listeners", json={
            "task_id": "t1", "port": 18750, "bind_ip": "0.0.0.0", "scope": {"allowed_networks": ["10.0.0.0/8"]},
        }, headers=h)
        assert r_wild.status_code == 403 and r_wild.json()["code"] == "wildcard_bind_forbidden"

        ok = await c.post("/v1/listeners", json={
            "task_id": "t1", "engagement_id": "e1", "port": 18750, "bind_ip": "127.0.0.1",
            "bridge_name": "mend-sb-t1", "scope": {"allowed_networks": ["10.0.0.0/8"]},
        }, headers=h)
        assert ok.status_code == 200 and ok.json()["running"] is False  # start_masters False -> master_task None

        # Port conflict with another task -> 409
        conflict = await c.post("/v1/listeners", json={
            "task_id": "t2", "port": 18750, "bind_ip": "127.0.0.1", "scope": {"allowed_networks": ["10.0.0.0/8"]},
        }, headers=h)
        assert conflict.status_code == 409

        # Same task hot scope update (no restart) updates version
        upd = await c.put("/v1/listeners/t1", json={
            "port": 18750, "bind_ip": "127.0.0.1", "scope_snapshot_version": 5,
            "scope": {"allowed_networks": ["10.0.0.0/8"], "allowed_ports": [443]},
        }, headers=h)
        assert upd.status_code == 200 and upd.json()["scope_snapshot_version"] == 5

        ca = await c.get("/v1/ca-cert", headers=h)
        assert ca.status_code == 200
        assert "BEGIN CERTIFICATE" in ca.text and "PRIVATE KEY" not in ca.text

        d = await c.delete("/v1/listeners/t1", headers=h)
        assert d.json()["removed"] is True

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=health), base_url="http://proxy", timeout=10) as hc:
        hr = await hc.get("/healthz")
        assert hr.status_code == 200 and hr.json()["ok"] is True


@pytest.mark.asyncio
async def test_real_loopback_http_proxy_intercepts_and_blocks_canary(tmp_path):
    """Real mitmproxy process-level listener on 127.0.0.1; no mocks in data path."""
    # In-scope HTTP origin and out-of-scope canary server on loopback.
    class OriginHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"origin":"IN_SCOPE_BODY"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    class CanaryHandler(http.server.BaseHTTPRequestHandler):
        hits = 0

        def do_GET(self):
            CanaryHandler.hits += 1
            body = b"CANARY_SHOULD_NOT_BE_REACHED"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_CONNECT(self):
            CanaryHandler.hits += 1

        def log_message(self, *args):
            pass

    in_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OriginHandler)
    out_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), CanaryHandler)
    in_port, out_port = in_srv.server_address[1], out_srv.server_address[1]
    threading.Thread(target=in_srv.serve_forever, daemon=True).start()
    threading.Thread(target=out_srv.serve_forever, daemon=True).start()

    sent: list[dict] = []
    spool = SpoolBuffer(
        tmp_path / "spool",
        "http://app/internal/traffic/ingest",
        INTERNAL_TOKEN,
        flush_interval_s=0.2,
        sender=lambda batch: sent.extend(batch) or 200,
    )
    rt = ProxyRuntime(
        ca_dir=tmp_path / "ca",
        spool=spool,
        internal_token=INTERNAL_TOKEN,
        port_range=(10000, 65000),
        start_masters=True,
    )
    pub_pem, priv_pem = rt.ensure_ca()

    assert (priv_pem.stat().st_mode & 0o777) == 0o600

    await spool.start()
    try:
        # Listener port allocated in range; retry if free-port race
        bound_port = None
        for _ in range(10):
            candidate = free_port()
            if not (10000 <= candidate <= 65000):
                continue
            try:
                await rt.register_listener({
                    "task_id": "realTaskA",
                    "engagement_id": "realEngA",
                    "port": candidate,
                    "bind_ip": "127.0.0.1",
                    "bridge_name": "mend-sb-realTaskA",
                    "scope_snapshot_version": 1,
                    "network_mode": "bridge_egress",
                    "scope": {"allowed_networks": ["127.0.0.1/32"], "allowed_ports": [in_port]},
                })
                bound_port = candidate
                break
            except ProxyServiceError:
                continue
        assert bound_port is not None, "Could not bind a loopback MITM listener"

        proxy_url = f"http://127.0.0.1:{bound_port}"

        def do_requests():
            with httpx.Client(proxy=proxy_url, trust_env=False, timeout=5.0) as c:
                r_ok = c.get(f"http://127.0.0.1:{in_port}/flag")
                r_blocked = c.get(f"http://127.0.0.1:{out_port}/canary-probe")
                try:
                    r_connect = c.get(f"https://127.0.0.1:{out_port}/connect-probe")
                    connect_out = (r_connect.status_code, r_connect.text)
                except httpx.HTTPError as exc:
                    connect_out = ("error", type(exc).__name__)
                r_forged = c.get(f"http://127.0.0.1:{in_port}/forged", headers={"X-Mendicant-Task": "someone-else"})
                return r_ok.status_code, r_ok.text, r_blocked.status_code, connect_out, r_forged.status_code

        s_ok, body_ok, s_block, connect_out, s_forged = await asyncio.wait_for(asyncio.to_thread(do_requests), timeout=20.0)
        assert s_ok == 200 and "IN_SCOPE_BODY" in body_ok
        assert s_block == 403
        # CONNECT to out-of-scope must never tunnel (403 at proxy or client proxy error)
        assert connect_out == ("error", "ProxyError") or (isinstance(connect_out[0], int) and connect_out[0] == 403)
        assert s_forged == 200
        assert CanaryHandler.hits == 0, f"Out-of-scope canary received {CanaryHandler.hits} hits!"

        # Flush spool to fake ingest and assert task attribution and captured body
        for _ in range(30):
            await spool.flush_once(force_all=True)
            if len(sent) >= 2:
                break
            await asyncio.sleep(0.05)

        paths = {it["path"]: it for it in sent}
        assert "/flag" in paths, f"Expected /flag in ingested proxy items, got {list(paths)}"
        assert paths["/flag"]["task_tag"] == "realTaskA"
        assert paths["/flag"]["engagement_id"] == "realEngA"
        assert "IN_SCOPE_BODY" in paths["/flag"]["res_body"]
        assert all(it["task_tag"] != "someone-else" for it in sent)
        assert rt.attribution_anomalies >= 1
        assert rt.listeners["realTaskA"].stats["blocked"] >= 1
    finally:
        await rt.shutdown()
        await spool.stop()
        in_srv.shutdown()
        out_srv.shutdown()


@pytest.mark.asyncio
async def test_real_https_mitm_decryption_and_ca_capture(tmp_path):
    """Real HTTPS target with self-signed cert; client trusts only Mendicant's CA."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(__import__("ipaddress").IPv4Address("127.0.0.1"))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    key_path = tmp_path / "origin.key"
    crt_path = tmp_path / "origin.crt"
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
    crt_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))

    class TLSHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"secret":"TLS_PLAINTEXT_CAPTURED"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    tls_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TLSHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(crt_path), str(key_path))
    tls_srv.socket = ctx.wrap_socket(tls_srv.socket, server_side=True)
    tls_port = tls_srv.server_address[1]
    threading.Thread(target=tls_srv.serve_forever, daemon=True).start()

    captured: list[dict] = []
    spool = SpoolBuffer(
        tmp_path / "spool",
        "http://app/internal/traffic/ingest",
        INTERNAL_TOKEN,
        sender=lambda batch: captured.extend(batch) or 200,
    )
    rt = ProxyRuntime(
        ca_dir=tmp_path / "ca",
        spool=spool,
        internal_token=INTERNAL_TOKEN,
        ssl_insecure=True,  # lab self-signed origin; clients still verify our MITM CA
        port_range=(10000, 65000),
        start_masters=True,
    )
    pub_pem, _ = rt.ensure_ca()

    try:
        bound_port = None
        for _ in range(10):
            candidate = free_port()
            if not (10000 <= candidate <= 65000):
                continue
            try:
                await rt.register_listener({
                    "task_id": "tlsTask",
                    "engagement_id": "tlsEng",
                    "port": candidate,
                    "bind_ip": "127.0.0.1",
                    "bridge_name": "mend-sb-tlsTask",
                    "scope_snapshot_version": 1,
                    "network_mode": "bridge_egress",
                    "scope": {"allowed_networks": ["127.0.0.1/32"], "allowed_ports": [tls_port]},
                })
                bound_port = candidate
                break
            except ProxyServiceError:
                continue
        assert bound_port is not None

        def fetch():
            with httpx.Client(proxy=f"http://127.0.0.1:{bound_port}", verify=ssl.create_default_context(cafile=str(pub_pem)), trust_env=False, timeout=8.0) as c:
                r = c.get(f"https://127.0.0.1:{tls_port}/tls-data")
                return r.status_code, r.text

        code, text = await asyncio.wait_for(asyncio.to_thread(fetch), timeout=25.0)
        assert code == 200 and "TLS_PLAINTEXT_CAPTURED" in text

        await spool.flush_once(force_all=True)
        assert len(captured) >= 1, f"No HTTPS flow captured in spool, stats={spool.stats()}"
        https_items = [it for it in captured if it["path"] == "/tls-data"]
        assert https_items, captured
        item = https_items[0]
        assert item["scheme"] == "https"
        assert item["status_code"] == 200
        assert item["task_tag"] == "tlsTask"
        assert "TLS_PLAINTEXT_CAPTURED" in item["res_body"]
    finally:
        await rt.shutdown()
        await spool.stop()
        tls_srv.shutdown()
