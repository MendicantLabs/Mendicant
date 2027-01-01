"""M2 sandbox-manager guardrail policy tests (pure stdlib, no Docker needed)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from mendicant.sandbox.policy import (
    CA_BUNDLE_PATH,
    CONTAINER_USER,
    MAX_MEM_BYTES,
    MAX_STREAM_BYTES,
    MIN_MEM_BYTES,
    SCOPE_BADGES,
    SandboxPolicyError,
    build_container_spec,
    names_for_task,
    parse_mem_bytes,
    task_prefix,
    validate_create_request,
    validate_exec_request,
)

REPO = Path(__file__).resolve().parents[1]
IMAGES = ["mendicant/sandbox:0.2.0a1"]
GOOD_PEM = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"


def _create_body(**overrides):
    base = {
        "task_id": "task1234",
        "engagement_id": "task1234",
        "instance_id": "inst123",
        "image": "mendicant/sandbox:0.2.0a1",
        "network_mode": "bridge_egress",
        "ca_cert_pem": GOOD_PEM,
    }
    base.update(overrides)
    return base


def test_names_and_prefix_are_deterministic():
    n1 = names_for_task("task1234")
    n2 = names_for_task("task1234")
    assert n1 == n2
    net, cont, vol = n1
    assert net == f"mend-sb-{task_prefix('task1234')}"
    assert cont.startswith("mendicant-sbx-")
    assert vol.startswith("mendicant-ws-task1234")
    with pytest.raises(SandboxPolicyError):
        names_for_task("../evil")


@pytest.mark.parametrize(
    "field,value",
    [
        ("privileged", True),
        ("cap_add", ["NET_ADMIN"]),
        ("cap_drop", []),
        ("volumes", {"/etc": "/host_etc"}),
        ("binds", ["/:/host"]),
        ("mounts", [{"type": "bind", "source": "/", "target": "/h"}]),
        ("security_opt", []),
        ("network", "host"),
        ("pid_mode", "host"),
        ("devices", ["/dev/sda"]),
        ("user", "root"),
        ("entrypoint", ["/bin/sh"]),
        ("command", ["evil"]),
        ("read_only", False),
    ],
)
def test_caller_cannot_override_downward(field, value):
    with pytest.raises(SandboxPolicyError) as ei:
        validate_create_request(_create_body(**{field: value}), IMAGES)
    assert ei.value.status_code == 403
    assert ei.value.code == "guardrail_override_forbidden"


def test_image_allowlist_and_network_modes():
    with pytest.raises(SandboxPolicyError) as ei:
        validate_create_request(_create_body(image="alpine:latest"), IMAGES)
    assert ei.value.status_code == 403
    assert ei.value.code == "image_not_allowed"

    with pytest.raises(SandboxPolicyError):
        validate_create_request(_create_body(), [])
    with pytest.raises(SandboxPolicyError) as ei2:
        validate_create_request(_create_body(network_mode="host"), IMAGES)
    assert ei2.value.code == "invalid_network_mode"

    strict = validate_create_request(_create_body(network_mode="proxy_only"), IMAGES)
    assert strict["network_mode"] == "proxy_only"
    default = validate_create_request({k: v for k, v in _create_body().items() if k != "network_mode"}, IMAGES)
    assert default["network_mode"] == "bridge_egress"
    assert SCOPE_BADGES["bridge_egress"] == "Policy gate (bash can bypass network scope)"
    assert SCOPE_BADGES["proxy_only"] == "Network-contained (proxy only)"


def test_ca_pem_rejects_private_keys():
    with pytest.raises(SandboxPolicyError) as ei:
        validate_create_request(
            _create_body(ca_cert_pem="-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----"),
            IMAGES,
        )
    assert ei.value.code == "private_key_forbidden"


def test_resource_clamps_cannot_be_lowered():
    assert parse_mem_bytes("64m") == MIN_MEM_BYTES
    assert parse_mem_bytes("999g") == MAX_MEM_BYTES
    assert parse_mem_bytes(None) == 2 * 1024**3
    spec = validate_create_request(
        _create_body(mem_limit="1m", nano_cpus=0.001), IMAGES
    )
    assert spec["mem_limit_bytes"] == MIN_MEM_BYTES
    assert spec["nano_cpus"] >= 0.25 * 1_000_000_000
    assert spec["pids_limit"] == 512


def test_build_container_spec_modes_and_labels():
    strict = validate_create_request(_create_body(network_mode="proxy_only"), IMAGES)
    cs_strict = build_container_spec(
        strict, network_name="mend-sb-t1", volume_name="mendicant-ws-t1", proxy_bridge_ip="172.30.10.9"
    )
    assert cs_strict["cap_add"] == []
    assert cs_strict["cap_drop"] == ["ALL"]
    assert cs_strict["security_opt"] == ["no-new-privileges:true"]
    assert cs_strict["read_only"] is True
    assert cs_strict["pids_limit"] == 512
    assert cs_strict["tmpfs"]["/tmp"].startswith("rw,size=512m")
    assert "volumes" not in cs_strict, "volumes dict pre-creates root-owned volumes; use mounts"
    assert cs_strict["user"] == "10001:10001"
    assert cs_strict["use_config_proxy"] is False
    vol_mounts = [m for m in cs_strict["mounts"] if m["Target"] == "/workspace"]
    assert len(vol_mounts) == 1
    assert vol_mounts[0]["Type"] == "volume" and vol_mounts[0]["Source"] == "mendicant-ws-t1"
    assert vol_mounts[0]["VolumeOptions"]["Labels"]["mendicant.managed"] == "true"
    assert cs_strict["environment"]["SSL_CERT_FILE"] == CA_BUNDLE_PATH
    assert cs_strict["environment"]["CURL_CA_BUNDLE"] == CA_BUNDLE_PATH
    assert cs_strict["environment"]["NO_PROXY"] == ""
    assert "HTTP_PROXY" not in cs_strict["environment"]
    # With proxy_port supplied:
    strict_p = validate_create_request(_create_body(network_mode="proxy_only", proxy_port=18750), IMAGES)
    cs_p = build_container_spec(strict_p, network_name="mend-sb-t1", volume_name="mendicant-ws-t1", proxy_bridge_ip="172.30.10.9")
    assert cs_p["environment"]["HTTP_PROXY"] == "http://172.30.10.9:18750"
    assert cs_p["environment"]["NO_PROXY"] == ""
    assert cs_p["environment"]["MENDICANT_CA_CERT_PEM"] == GOOD_PEM

    bridge = validate_create_request(_create_body(), IMAGES)
    cs_b = build_container_spec(bridge, network_name="mend-sb-t2", volume_name="mendicant-ws-t2", proxy_bridge_ip=None)
    assert cs_b["cap_add"] == ["NET_RAW"]


def test_exec_validation():
    with pytest.raises(SandboxPolicyError) as e1:
        validate_exec_request({"argv": "rm -rf /"})
    assert e1.value.code == "argv_must_be_list"
    with pytest.raises(SandboxPolicyError):
        validate_exec_request({"argv": []})
    with pytest.raises(SandboxPolicyError):
        validate_exec_request({"argv": ["echo", "a\x00b"]})
    with pytest.raises(SandboxPolicyError) as e2:
        validate_exec_request({"argv": ["ls"], "cwd": "/etc"})
    assert e2.value.status_code == 403
    with pytest.raises(SandboxPolicyError):
        validate_exec_request({"argv": ["ls"], "cwd": "/workspace/../../etc"})
    ok = validate_exec_request(
        {"argv": ["curl", "http://x/"], "cwd": "out/sub", "timeout_s": 99999, "max_output_bytes": 999999999}
    )
    assert ok["cwd"] == "/workspace/out/sub"
    assert ok["timeout_s"] == 1800.0
    assert ok["max_output_bytes"] == MAX_STREAM_BYTES


def test_entrypoint_ca_bundle_trusts_proxy_ca_for_real_tls_client(tmp_path):
    import http.server
    import threading
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    from datetime import datetime, timedelta, timezone

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Proxy CA")])
    ca_cert = (
        x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name)
        .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True,
                crl_sign=True, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    ca_pem = ca_cert.public_bytes(serialization.Encoding.PEM).decode()

    srv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    srv_cert = (
        x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
        .issuer_name(ca_name).public_key(srv_key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(__import__("ipaddress").IPv4Address("127.0.0.1"))]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(srv_key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    tls_dir = tmp_path / "tls"
    tls_dir.mkdir()
    (tls_dir / "cert.pem").write_bytes(srv_cert.public_bytes(serialization.Encoding.PEM))
    (tls_dir / "key.pem").write_bytes(srv_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"TLS_OK")
        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    import ssl as _ssl
    sctx = _ssl.SSLContext(_ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(str(tls_dir / "cert.pem"), str(tls_dir / "key.pem"))
    srv.socket = sctx.wrap_socket(srv.socket, server_side=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    script = REPO / "docker" / "entrypoint.sandbox.sh"
    # Entrypoint defaults to the real host/container system CA bundle plus our proxy CA.
    env = {
        "PATH": "/usr/bin:/bin",
        "MENDICANT_CA_BUNDLE_DIR": str(tmp_path / "bundle"),
        "MENDICANT_CA_CERT_PEM": ca_pem,
        "NO_PROXY": "",
    }
    child_py = (
        "import os, ssl, urllib.request; "
        "opener = urllib.request.build_opener(urllib.request.ProxyHandler({})); "
        f"r = opener.open('https://127.0.0.1:{port}/verify', timeout=5); "
        "import json; print(json.dumps({'body': r.read().decode(), 'ssl': os.environ['SSL_CERT_FILE']}))"
    )
    try:
        r = subprocess.run(["sh", str(script), "python3", "-c", child_py], capture_output=True, text=True, env=env, cwd=str(tmp_path), timeout=30)
        assert r.returncode == 0, r.stderr
        out = json.loads(r.stdout.strip().splitlines()[-1])
        assert out["body"] == "TLS_OK"
        assert out["ssl"] == str(tmp_path / "bundle" / "ca-certificates.crt")
    finally:
        srv.shutdown()
    assert (tmp_path / "bundle" / ".ready").is_file()

    env_bad = dict(env, MENDICANT_CA_CERT_PEM="-----BEGIN PRIVATE KEY-----\nxyz\n-----END PRIVATE KEY-----")
    r2 = subprocess.run(["sh", str(script), "/bin/true"], capture_output=True, text=True, env=env_bad)
    assert r2.returncode == 70


def test_entrypoint_refuses_uid0_via_fake_id(tmp_path):
    script = REPO / "docker" / "entrypoint.sandbox.sh"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    id_sh = fake_bin / "id"
    id_sh.write_text('#!/bin/sh\nif [ "${1:-}" = "-u" ]; then echo 0; else exit 0; fi\n')
    id_sh.chmod(0o755)
    env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "MENDICANT_CA_BUNDLE_DIR": str(tmp_path / "b"),
    }
    r = subprocess.run(["sh", str(script), "/usr/bin/touch", str(tmp_path / "should_not_exist")], capture_output=True, text=True, env=env)
    assert r.returncode == 70
    assert "refusing to run as root" in r.stderr
    assert not (tmp_path / "should_not_exist").exists()


def test_exec_user_constant_matches_10001():
    assert CONTAINER_USER == "10001:10001"


def test_pids_limit_caller_value_ignored():
    spec = validate_create_request(_create_body(pids_limit=99999), IMAGES)
    assert spec["pids_limit"] == 512
    cs = build_container_spec(spec, network_name="n", volume_name="mendicant-ws-t", proxy_bridge_ip=None)
    assert cs["pids_limit"] == 512
