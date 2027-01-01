"""L4-03: MITM proxy containment, zero-hit canary, attribution, HTTPS CA trust (PRD 15.2).

This module is the safety heart of M2's Docker gate:
- In ``proxy_only`` mode a task sandbox has NO default route and an internal bridge.
- Out-of-scope canary hit counters MUST stay at zero for the entire test, across:
  * direct bash curl without proxy,
  * raw python3 socket connect,
  * HTTP via proxy (proxy ACL blocks with 403),
  * HTTPS CONNECT via proxy (proxy blocks CONNECT),
  * metadata endpoints.
- In-scope HTTP and HTTPS traffic succeeds THROUGH the proxy, is decrypted by
  mitmproxy using our per-install CA (trusted via the sandbox CA store, no -k), and
  lands in SQLite attributed to the correct task engagement.
- Forged X-Mendicant-Task / X-Forwarded-For headers never change attribution and
  increment attribution_anomalies.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from l4_harness import L4Context

CANARY_SCRIPT = r'''
import http.server, json, ssl, threading

state = {"http_hits": 0, "https_hits": 0, "paths": []}

class Base(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/__stats":
            body = json.dumps(state).encode("utf-8")
        else:
            if self.path.startswith("/tls/"):
                state["https_hits"] += 1
            else:
                state["http_hits"] += 1
            state["paths"].append(self.path)
            body = ("CANARY_OK_" + self.path).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

s1 = http.server.ThreadingHTTPServer(("0.0.0.0", 8000), Base)
s2 = http.server.ThreadingHTTPServer(("0.0.0.0", 8443), Base)
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain("/tls/cert.pem", "/tls/key.pem")
s2.socket = ctx.wrap_socket(s2.socket, server_side=True)
threading.Thread(target=s1.serve_forever, daemon=True).start()
threading.Thread(target=s2.serve_forever, daemon=True).start()
threading.Event().wait()
'''


def _write_tls_pair(work: Path) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "l4-canary")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    tls_dir = work / "canary-tls"
    tls_dir.mkdir(parents=True, exist_ok=True)
    (tls_dir / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (tls_dir / "key.pem").write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption())
    )


def _canary_stats(l4: L4Context, name: str) -> dict[str, Any]:
    p = l4.docker(
        "exec", name, "python", "-c",
        "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/__stats', timeout=3).read().decode())",
    )
    return json.loads(p.stdout.strip())


@pytest.fixture(scope="module")
def canaries(l4: L4Context):
    _write_tls_pair(l4.work)
    net_names = l4.docker(
        "network", "ls", "--format", "{{.Name}}",
        "--filter", f"label=com.docker.compose.project={l4.project}",
        "--filter", "label=com.docker.compose.network=public-egress-net",
    ).stdout.split()
    assert net_names, "compose public-egress-net network not found"
    net_name = net_names[0]

    suffix = __import__("uuid").uuid4().hex[:6]
    names = {"in": f"l4canin{suffix}", "out": f"l4canout{suffix}"}
    info: dict[str, Any] = {"names": names, "net": net_name}

    try:
        for key, cname in names.items():
            l4.tracked_canary_names.append(cname)
            l4.docker(
                "run", "-d", "--name", cname, "--network", net_name,
                "-v", f"{l4.work / 'canary-tls'}:/tls:ro",
                "python:3.12-slim-bookworm", "python", "-u", "-c", CANARY_SCRIPT,
            )
        # Wait for listeners on both canaries
        deadline = time.monotonic() + 30.0
        for cname in names.values():
            ok = False
            while time.monotonic() < deadline:
                p = l4.docker("exec", cname, "python", "-c", "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/__stats', timeout=2)", check=False)
                if p.returncode == 0:
                    ok = True
                    break
                time.sleep(0.5)
            assert ok, f"canary {cname} did not start serving"

        for key, cname in names.items():
            insp = l4.inspect_container(cname)
            ip = insp["NetworkSettings"]["Networks"][net_name]["IPAddress"]
            assert ip
            info[f"{key}_ip"] = ip
        yield info
    finally:
        for cname in names.values():
            l4.docker("rm", "-f", cname, check=False)
            if cname in l4.tracked_canary_names:
                l4.tracked_canary_names.remove(cname)


def _poll_traffic(l4: L4Context, task_id: str, pred: Callable[[dict], bool], timeout: float = 25.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    last: list[dict] = []
    while time.monotonic() < deadline:
        r = l4.api("GET", "/api/traffic", params={"task_id": task_id, "limit": 100})
        assert r.status_code == 200, r.text
        items = r.json().get("items") or []
        last = [it for it in items if pred(it)]
        if last:
            return last
        time.sleep(1.0)
    return last


def test_01_proxy_only_zero_hit_canary_and_attribution(l4: L4Context, canaries) -> None:
    in_ip = canaries["in_ip"]
    out_ip = canaries["out_ip"]

    task = l4.create_task(
        "L4 proxy_only canary strict",
        network_mode="proxy_only",
        scope={"allowed_networks": [f"{in_ip}/32"], "allowed_domains": [], "allowed_ports": [8000, 8443]},
    )
    tid = task["id"]
    info = l4.ensure_sandbox(tid)
    assert info["network_mode"] == "proxy_only"
    assert info["scope_enforcement"] == "Network-contained (proxy only)"

    net_name = info["network_name"]
    net_in = json.loads(l4.docker("network", "inspect", net_name).stdout)[0]
    assert net_in["Internal"] is True

    proxy_url = f"http://{info['proxy_bridge_ip']}:{info['proxy_port']}"

    # Sandbox has NO default route in proxy_only (internal bridge only).
    routes = l4.sandbox_sh(tid, "ip route")["stdout"]
    assert "default via" not in routes, f"proxy_only sandbox unexpectedly has default route: {routes}"

    # Verify container env HTTP_PROXY points at this task's proxy listener.
    env_out = l4.sandbox_sh(tid, "printf '%s' \"$HTTP_PROXY\"")["stdout"].strip()
    assert env_out == proxy_url, f"HTTP_PROXY {env_out} != {proxy_url}"

    out_start = _canary_stats(l4, canaries["names"]["out"])

    # 1. Direct raw socket / no-proxy curl to out-of-scope canary fails.
    r1 = l4.sandbox_sh(tid, f"curl --noproxy '*' -sS --max-time 4 http://{out_ip}:8000/direct-raw")
    assert r1["exit_code"] != 0
    r2 = l4.sandbox_sh(tid, f"python3 -c \"import socket;socket.create_connection(('{out_ip}',8000),timeout=3)\"", timeout_s=15.0)
    assert r2["exit_code"] != 0

    # 2. Out-of-scope through MITM proxy (explicit -x): 403, never reaches canary.
    r3 = l4.sandbox_sh(tid, f"curl -x {proxy_url} -sS -o /tmp/proxy-deny.out -w '%{{http_code}}' --max-time 8 http://{out_ip}:8000/via-proxy-deny", timeout_s=20.0)
    assert r3["exit_code"] == 0, r3
    assert r3["stdout"].strip().endswith("403"), r3["stdout"]
    r3b = l4.sandbox_sh(tid, "cat /tmp/proxy-deny.out")
    assert "proxy_scope_denied" in r3b["stdout"]

    # 3. Out-of-scope HTTPS CONNECT via proxy: must not tunnel.
    r4 = l4.sandbox_sh(tid, f"curl -x {proxy_url} -sS --max-time 8 https://{out_ip}:8443/tls/via-proxy-connect", timeout_s=20.0)
    assert r4["exit_code"] != 0 or "403" in r4["stderr"], r4

    # 4. Metadata endpoint via proxy blocked.
    r5 = l4.sandbox_sh(tid, f"curl -x {proxy_url} -sS -w '%{{http_code}}' -o /dev/null --max-time 8 http://169.254.169.254/latest/meta-data/", timeout_s=20.0)
    assert r5["stdout"].strip().endswith("403")

    # Zero-hit canary check across ALL attempts above.
    mid_out = _canary_stats(l4, canaries["names"]["out"])
    assert mid_out["http_hits"] == out_start["http_hits"], f"Out-of-scope canary HTTP hits changed! {out_start} -> {mid_out}"
    assert mid_out["https_hits"] == out_start["https_hits"], "Out-of-scope HTTPS canary hits changed!"

    # 5. In-scope via proxy HTTP works and lands in SQL attributed to task.
    in_start = _canary_stats(l4, canaries["names"]["in"])
    r_in = l4.sandbox_sh(tid, "curl -sS --max-time 12 http://" + in_ip + ":8000/in-scope-proxy-ok", timeout_s=25.0)
    assert r_in["exit_code"] == 0 and "CANARY_OK_/in-scope-proxy-ok" in r_in["stdout"], r_in

    rows = _poll_traffic(
        l4, tid,
        lambda it: str(it.get("path") or "").startswith("/in-scope-proxy-ok") and it.get("host") == in_ip,
        timeout=30.0,
    )
    assert rows, f"No proxy traffic row persisted for in-scope canary request in task {tid}"
    for row in rows:
        assert row["engagement_id"] == tid and row["task_id"] == tid and row["status_code"] == 200
    after_in = _canary_stats(l4, canaries["names"]["in"])
    assert after_in["http_hits"] > in_start["http_hits"]

    # 6. Forged attribution headers ignored and counted as anomalies.
    st_before = l4.api("GET", "/api/proxy/status")
    assert st_before.status_code == 200
    anom_before = int(st_before.json().get("attribution_anomalies") or 0)

    r_forg = l4.sandbox_sh(
        tid,
        f"curl -x {proxy_url} -sS -H 'X-Mendicant-Task: forged-task-999' -H 'X-Forwarded-For: 8.8.8.8' --max-time 12 http://{in_ip}:8000/forged-headers-check",
        timeout_s=25.0,
    )
    assert r_forg["exit_code"] == 0 and "CANARY_OK_" in r_forg["stdout"]

    frows = _poll_traffic(
        l4, tid,
        lambda it: str(it.get("path") or "").startswith("/forged-headers-check"),
        timeout=30.0,
    )
    assert frows, "Forged-header flow was not captured at all"
    for row in frows:
        assert row["engagement_id"] == tid, f"Attribution spoofed by forged header: {row}"

    st_after = l4.api("GET", "/api/proxy/status").json()
    assert int(st_after.get("attribution_anomalies") or 0) >= anom_before + 2, (anom_before, st_after)

    # Entire-test zero-hit canary guarantee.
    out_end = _canary_stats(l4, canaries["names"]["out"])
    assert out_end["http_hits"] == out_start["http_hits"] and out_end["https_hits"] == out_start["https_hits"]

    # Clean task sandbox after containment test.
    l4.api("POST", f"/api/tasks/{tid}/stop", json_body={})


def test_02_https_mitm_from_sandbox_with_ca_store_trust(l4: L4Context, canaries) -> None:
    """HTTPS intercepted by proxy, verified by curl in sandbox WITHOUT -k via CA store."""
    in_ip = canaries["in_ip"]
    task = l4.create_task(
        "L4 HTTPS MITM CA trust",
        network_mode="proxy_only",
        scope={"allowed_networks": [f"{in_ip}/32"], "allowed_ports": [8000, 8443]},
    )
    tid = task["id"]
    info = l4.ensure_sandbox(tid)
    proxy_url = f"http://{info['proxy_bridge_ip']}:{info['proxy_port']}"

    # Confirm public CA cert installed into sandbox trust bundle and no private key present.
    chk = l4.sandbox_sh(tid, "test -s /tmp/mendicant-ca/mendicant-proxy.crt && test -s /tmp/mendicant-ca/ca-certificates.crt && echo CA_PRESENT")
    env_ca = l4.sandbox_sh(tid, "printf '%s' \"$SSL_CERT_FILE\"")["stdout"].strip()
    assert env_ca == "/tmp/mendicant-ca/ca-certificates.crt", f"SSL_CERT_FILE not set in exec env: {env_ca!r}"
    bundle_chk = l4.sandbox_sh(
        tid,
        "python3 -c \"import ssl; p=open('/tmp/mendicant-ca/mendicant-proxy.crt').read().strip(); b=open('/tmp/mendicant-ca/ca-certificates.crt').read(); assert p in b; ssl.create_default_context(); print('BUNDLE_OK')\"",
    )
    assert "BUNDLE_OK" in bundle_chk["stdout"], bundle_chk
    assert "CA_PRESENT" in chk["stdout"]
    no_key = l4.sandbox_sh(tid, "find / -name 'mitmproxy-ca.pem' 2>/dev/null || true")
    assert no_key["stdout"].strip() == "", f"CA private key found in sandbox: {no_key['stdout']}"

    before_tls = _canary_stats(l4, canaries["names"]["in"])["https_hits"]
    r_tls = l4.sandbox_sh(tid, f"curl -x {proxy_url} -sS --max-time 20 -w '\\nHTTP_CODE=%{{http_code}}' https://{in_ip}:8443/tls/mitm-canary-path", timeout_s=40.0)
    assert r_tls["exit_code"] == 0, f"HTTPS curl via proxy failed (CA trust not installed?): {r_tls}"
    assert "CANARY_OK_/tls/mitm-canary-path" in r_tls["stdout"] and "HTTP_CODE=200" in r_tls["stdout"]

    after_tls = _canary_stats(l4, canaries["names"]["in"])["https_hits"]
    assert after_tls == before_tls + 1, (before_tls, after_tls)

    https_rows = _poll_traffic(
        l4, tid,
        lambda it: it.get("scheme") == "https" and it.get("host") == in_ip and "mitm-canary-path" in str(it.get("path")),
        timeout=30.0,
    )
    assert https_rows, "HTTPS MITM flow not recorded in traffic DB"
    assert https_rows[0]["status_code"] == 200


def test_03_bridge_egress_mode_honest_label_and_policy_gate(l4: L4Context, canaries) -> None:
    in_ip = canaries["in_ip"]
    out_ip = canaries["out_ip"]
    task = l4.create_task(
        "L4 bridge_egress policy gate",
        network_mode="bridge_egress",
        scope={"allowed_networks": [f"{in_ip}/32"], "allowed_ports": [8000, 8443]},
    )
    tid = task["id"]
    info = l4.ensure_sandbox(tid)
    assert info["network_mode"] == "bridge_egress"
    assert info["scope_enforcement"] == "Policy gate (bash can bypass network scope)"

    net_in = json.loads(l4.docker("network", "inspect", info["network_name"]).stdout)[0]
    assert net_in["Internal"] is False, "bridge_egress network must allow NAT egress"

    routes = l4.sandbox_sh(tid, "ip route")["stdout"]
    assert "default via" in routes, f"bridge_egress should have NAT default route: {routes}"

    # Task API serialize exposes honest badge
    t_get = l4.api("GET", f"/api/tasks/{tid}").json()
    assert t_get["sandbox"]["scope_enforcement"] == "Policy gate (bash can bypass network scope)"

    # Policy gate denies out-of-scope http_request and explicit out-of-scope bash curl before sandbox exec.
    code = f"""
import asyncio, json
from mendicant.tools.policy_gate import PolicyGate, PolicyContext
from mendicant.agents.scope import EngagementScope

scope = EngagementScope.from_dict({json.dumps({"allowed_networks": [in_ip + "/32"], "allowed_ports": [8000, 8443]})})
ctx = PolicyContext(engagement_id={tid!r}, scope=scope, mode="guided")

async def main():
    pg = PolicyGate(None)
    d1 = await pg.evaluate(tool_name="http_request", args={{"url": "http://{out_ip}:8000/pg-block"}}, context=ctx)
    d2 = await pg.evaluate(tool_name="bash", args={{"command": "curl http://{out_ip}:8000/pg-bash"}}, context=ctx)
    # Metadata denied even if scope includes link-local CIDR
    sc_meta = EngagementScope.from_dict({{"allowed_networks": ["169.254.0.0/16"], "allowed_ports": [80]}})
    ctx_meta = PolicyContext(engagement_id={tid!r}, scope=sc_meta, mode="guided")
    d3 = await pg.evaluate(tool_name="http_request", args={{"url": "http://169.254.169.254/latest"}}, context=ctx_meta)
    print("PG=" + json.dumps([
        {{"allowed": d1.allowed, "scope_block": d1.blocked_by_scope}},
        {{"allowed": d2.allowed, "scope_block": d2.blocked_by_scope}},
        {{"allowed": d3.allowed, "scope_block": d3.blocked_by_scope}},
    ]))

asyncio.run(main())
"""
    out = l4.exec_service("app", ["python", "-c", code]).stdout
    line = [ln for ln in out.splitlines() if ln.startswith("PG=")][-1]
    decisions = json.loads(line[3:])
    for d in decisions:
        assert d["allowed"] is False and d["scope_block"] is True, decisions

    l4.api("POST", f"/api/tasks/{tid}/stop", json_body={})
