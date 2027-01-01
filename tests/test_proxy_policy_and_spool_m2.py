"""M2 proxy scope ACL parity, mandatory denials, and spool body/batch tests."""

from __future__ import annotations

import base64

import pytest

from mendicant.agents.scope import EngagementScope
from mendicant.proxy.policy import ProxyUpstreamACL, ScopeRules
from mendicant.proxy.spool import BodyCapturePolicy, SpoolBuffer


def test_scope_rules_parity_with_engagement_scope():
    scope_cases = [
        {"allowed_networks": ["10.0.0.0/8"], "allowed_ports": [80, 443]},
        {"allowed_networks": ["192.168.1.0/24", "10.0.0.0/8"], "allowed_ports": None},
        {"allowed_domains": ["example.com"], "allowed_ports": [443, 8443]},
        {"allowed_domains": ["sub.example.org"], "denied_targets": ["bad.sub.example.org"]},
        {"allowed_networks": ["10.0.0.0/8"], "denied_targets": ["10.5.0.0/16", "evil.example.com"], "allowed_domains": ["example.com"]},
        {"allowed_networks": ["2001:db8::/32"], "allowed_ports": [443]},
        {"allowed_networks": ["127.0.0.1/32"], "allowed_ports": [18080, 18443]},
    ]
    hosts_ports = []
    for h in (
        "10.1.2.3", "10.5.1.2", "172.16.0.1", "192.168.1.55", "192.168.2.1",
        "2001:db8::1", "2001:db9::1", "example.com", "sub.example.com",
        "notexample.com", "evil.example.com", "bad.sub.example.org",
        "deep.bad.sub.example.org", "sub.example.org", "127.0.0.1", "::1", "", "bad host",
    ):
        for p in (80, 443, 8080, 8443, 18080, None):
            hosts_ports.append((h, p))

    checked = 0
    for sc in scope_cases:
        ours = ScopeRules.from_dict(sc)
        ref = EngagementScope.from_dict(sc)
        for h, p in hosts_ports:
            assert ours.allows_host(h, p) == ref.allows(h, port=p), (sc, h, p)
            checked += 1
    assert checked == 7 * 18 * 6


def test_proxy_mandatory_denials_override_scope():
    # Even a scope explicitly including link-local CIDR cannot reach cloud metadata.
    scope = ScopeRules.from_dict(
        {
            "allowed_networks": ["169.254.0.0/16", "10.0.0.0/8"],
            "allowed_domains": ["metadata.google.internal", "app", "internal.example"],
            "allowed_ports": [80, 443],
        }
    )
    acl = ProxyUpstreamACL(scope, control_cidrs=["172.16.0.0/12"], resolve_dns=False)
    for ip in ("169.254.169.254", "169.254.170.2", "169.254.5.5"):
        d = acl.check(ip, 80)
        assert d.allowed is False
    assert acl.check("metadata.google.internal", 80).allowed is False
    for svc in ("app", "sandbox-manager", "proxy", "host.docker.internal"):
        assert acl.check(svc, 80).allowed is False
    assert acl.check("10.1.2.3", 80).allowed is True
    assert acl.check("10.1.2.3", 8080).code == "port_out_of_scope"


def test_dns_rebinding_and_loopback_rules():
    scope = ScopeRules.from_dict({"allowed_domains": ["inscope.example.com"], "allowed_networks": ["127.0.0.1/32"], "allowed_ports": [80, 8080]})
    acl_meta = ProxyUpstreamACL(scope, resolver=lambda h, p: ["169.254.169.254"])
    assert acl_meta.check("inscope.example.com", 80).code == "metadata_forbidden"

    acl_loop = ProxyUpstreamACL(scope, resolver=lambda h, p: ["127.0.0.1"])
    assert acl_loop.check("inscope.example.com", 80).code == "loopback_forbidden"

    acl_ok = ProxyUpstreamACL(scope, resolver=lambda h, p: ["93.184.216.34"])
    assert acl_ok.check("inscope.example.com", 80).allowed is True

    # Explicit literal loopback only when in CIDR, and never on proxy control ports.
    acl_lit = ProxyUpstreamACL(scope, resolve_dns=False)
    assert acl_lit.check("127.0.0.1", 8080).allowed is True
    assert acl_lit.check("127.0.0.1", 8791).allowed is False
    assert acl_lit.check("127.0.0.1", 80).allowed is True


def test_proxy_deny_target_precedence_and_port():
    scope = ScopeRules.from_dict(
        {"allowed_networks": ["10.0.0.0/8"], "allowed_ports": [80, 443], "denied_targets": ["10.9.9.0/24"]}
    )
    acl = ProxyUpstreamACL(scope, resolve_dns=False)
    assert acl.check("10.2.3.4", 80).allowed is True
    assert acl.check("10.9.9.5", 80).code == "out_of_scope"
    assert acl.check("172.20.1.1", 80).code == "out_of_scope"


def test_control_net_cidrs_denied():
    scope = ScopeRules.from_dict({"allowed_networks": ["10.0.0.0/8"], "allowed_ports": [80]})
    acl = ProxyUpstreamACL(scope, control_cidrs=["10.200.0.0/16"], resolve_dns=False)
    assert acl.check("10.1.1.1", 80).allowed is True
    assert acl.check("10.200.1.2", 80).code == "control_net_forbidden"


def test_body_capture_policy_skip_and_truncate():
    pol = BodyCapturePolicy()
    b, tr, sk, size, sha = pol.process(b"x" * 5000, {"Content-Type": "image/png"}, "/logo.png")
    assert b == b"" and tr is False and sk is True and size == 5000 and len(sha) == 64

    big = b"a" * (2 * 1024 * 1024 + 50)
    b2, tr2, sk2, size2, _ = pol.process(big, {"Content-Type": "text/plain"}, "/big.txt")
    assert len(b2) == 2 * 1024 * 1024 and tr2 is True and sk2 is False and size2 == len(big)


@pytest.mark.asyncio
async def test_spool_batches_capped_at_200_flows(tmp_path):
    sent: list[list[dict]] = []
    spool = SpoolBuffer(
        tmp_path / "spool",
        "http://app:8787/internal/traffic/ingest",
        "tok",
        sender=lambda batch: sent.append(batch) or 200,
    )
    for i in range(450):
        spool.record({"id": i, "method": "GET", "host": "h", "port": 80, "path": f"/{i}"})
    await spool.flush_once(force_all=True)
    assert [len(b) for b in sent] == [200, 200, 50]
    assert spool.stats()["pending_files"] == 0
    assert spool.stats()["sent_flows"] == 450


@pytest.mark.asyncio
async def test_spool_disk_persistence_retry_and_restart(tmp_path):
    spool_dir = tmp_path / "spool"
    spool1 = SpoolBuffer(spool_dir, "http://ingest", "tok", sender=lambda batch: 503)
    spool1.record({"id": 1, "method": "GET", "host": "example.test", "port": 80, "path": "/persisted"})
    await spool1.flush_once()
    assert len(spool1._spool_files()) == 1
    assert spool1.stats()["sent_flows"] == 0

    received = []
    spool2 = SpoolBuffer(spool_dir, "http://ingest", "tok", sender=lambda batch: received.extend(batch) or 200)
    await spool2.flush_once(force_all=True)
    assert len(received) == 1 and received[0]["path"] == "/persisted"
    assert spool2._spool_files() == []


@pytest.mark.asyncio
async def test_spool_oldest_drop_and_dropped_flow_counter_persisted(tmp_path):
    spool_dir = tmp_path / "spool"
    spool = SpoolBuffer(
        spool_dir,
        "http://ingest",
        "tok",
        max_spool_bytes=1024 * 1024,  # 1 MiB floor
        sender=lambda batch: 500,
        batch_max_flows=50,
    )
    pad = "x" * 30000
    for i in range(80):
        spool.record({"id": i, "pad": pad, "host": "h", "path": "/p"})
    await spool.flush_once(force_all=False, max_files_per_tick=0)
    assert spool.dropped_flows > 0
    st = spool.stats()
    assert st["spool_bytes"] <= 1024 * 1024 + 50000

    spool2 = SpoolBuffer(spool_dir, "http://ingest", "tok", sender=lambda b: 200)
    assert spool2.dropped_flows == spool.dropped_flows


@pytest.mark.asyncio
async def test_spool_prepare_item_binary_and_skipped_bodies(tmp_path):
    sent = []
    spool = SpoolBuffer(tmp_path / "s", "http://ingest", "tok", sender=lambda b: sent.extend(b) or 200)
    item_png = {
        "method": "GET", "host": "h", "port": 80, "path": "/a.png",
        "req_headers": {}, "res_headers": {"Content-Type": "image/png"},
    }
    prep_png = spool.prepare_item(item_png, b"", b"\x89PNG\r\n\x1a\n" + b"0" * 2000)
    assert prep_png["res_body"] == "" and prep_png["proxy_meta"]["body_skipped"] is True

    item_bin = {
        "method": "POST", "host": "h", "port": 80, "path": "/bin",
        "req_headers": {"Content-Type": "application/octet-stream"},
        "res_headers": {"Content-Type": "application/json"},
    }
    payload = b"\x00\x01\x02\xff\x00rawbinary"
    prep_bin = spool.prepare_item(item_bin, payload, b'{"ok":1}')
    assert base64.b64decode(prep_bin["req_body_b64"]) == payload
    assert prep_bin["res_body"] == '{"ok":1}'

    spool.record_prepared(prep_bin)
    await spool.flush_once(force_all=True)
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_spool_background_loop_flushes(tmp_path):
    import asyncio

    sent = []
    spool = SpoolBuffer(
        tmp_path / "s",
        "http://ingest",
        "tok",
        flush_interval_s=0.1,
        sender=lambda b: sent.extend(b) or 200,
    )
    await spool.start()
    try:
        spool.record({"method": "GET", "host": "h", "port": 80, "path": "/live"})
        for _ in range(30):
            if sent:
                break
            await asyncio.sleep(0.05)
        assert len(sent) == 1
    finally:
        await spool.stop()


@pytest.mark.asyncio
async def test_poison_batch_deadlettered_not_blocking(tmp_path):
    calls = []

    def sender(batch):
        calls.append(batch)
        return 400 if batch[0]["id"] == "poison" else 200

    spool = SpoolBuffer(tmp_path / "s", "http://ingest", "tok", sender=sender, batch_max_flows=1)
    spool.record({"id": "poison", "path": "/p"})
    spool.record({"id": "good", "path": "/g"})
    await spool.flush_once(force_all=True)
    assert spool.deadlettered_flows == 1
    assert spool.sent_flows == 1
    assert len(calls) == 2
