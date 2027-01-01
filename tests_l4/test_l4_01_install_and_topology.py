"""L4-01: image builds, Compose topology isolation, CA handling, and install.sh E2E."""

from __future__ import annotations

from uuid import uuid4

import json
import shutil
import subprocess
import time

from l4_harness import L4Context, free_port


def _net_key_ending(inspect_obj: dict, suffix: str) -> str:
    names = list((inspect_obj["NetworkSettings"]["Networks"] or {}).keys())
    match = [n for n in names if n.endswith(suffix)]
    assert match, f"no network ending {suffix} in {names}"
    return match[0]


def test_01_stack_ready_and_network_topology(l4: L4Context) -> None:
    r = l4.api("GET", "/api/ready")
    assert r.status_code == 200 and r.json().get("ready", True) is True

    app = l4.inspect_container(l4.service_container_id("app"))
    proxy = l4.inspect_container(l4.service_container_id("proxy"))
    sbm = l4.inspect_container(l4.service_container_id("sandbox-manager"))

    # Non-root runtime user, read-only rootfs, no privileged containers
    for name, c in (("app", app), ("proxy", proxy), ("sandbox-manager", sbm)):
        assert c["Config"]["User"] in ("10001:10001", "10001"), (name, c["Config"]["User"])
        assert c["HostConfig"].get("ReadonlyRootfs") is True, name
        assert c["HostConfig"].get("Privileged") is False, name
        assert "no-new-privileges:true" in (c["HostConfig"].get("SecurityOpt") or []), name

    # Port publishing: app loopback-only, proxy/sidecar none
    app_bindings = app["HostConfig"].get("PortBindings") or {}
    for proto_key, binds in app_bindings.items():
        for b in binds or []:
            assert b.get("HostIp") == "127.0.0.1", (proto_key, b)
    assert not proxy["HostConfig"].get("PortBindings")
    assert not sbm["HostConfig"].get("PortBindings")

    # Mounts: app never mounts docker.sock or proxy-data; sidecar only docker.sock
    app_mounts = app.get("Mounts") or []
    assert not any("docker.sock" in (m.get("Source") or "") or "proxy-data" in (m.get("Name") or "") for m in app_mounts)

    proxy_mounts = proxy.get("Mounts") or []
    assert any((m.get("Destination") == "/data/proxy" and "proxy-data" in (m.get("Name") or "")) for m in proxy_mounts)
    assert not any("docker.sock" in (m.get("Source") or "") for m in proxy_mounts)

    sbm_mounts = sbm.get("Mounts") or []
    assert len(sbm_mounts) == 1 and sbm_mounts[0]["Source"] == "/var/run/docker.sock"

    # Networks: sidecar ONLY on control-net; proxy NOT on control-net
    sbm_nets = list(sbm["NetworkSettings"]["Networks"].keys())
    assert len(sbm_nets) == 1 and sbm_nets[0].endswith("control-net")
    assert not any(n.endswith("control-net") for n in proxy["NetworkSettings"]["Networks"].keys())

    ctrl_net_name = _net_key_ending(app, "control-net")
    net_in = json.loads(l4.docker("network", "inspect", ctrl_net_name).stdout)[0]
    assert net_in["Internal"] is True


def test_02_ca_key_secrecy_and_proxy_control_binding(l4: L4Context) -> None:
    # CA private key exists in proxy at 0600; public cert exists.
    code_ca = (
        "import os, stat, json; "
        "p='/data/proxy/mitmproxy-ca.pem'; q='/data/proxy/mitmproxy-ca-cert.pem'; "
        "print(json.dumps({'key_exists': os.path.isfile(p), 'key_mode': oct(stat.S_IMODE(os.stat(p).st_mode)), 'pub_exists': os.path.isfile(q)}))"
    )
    out = l4.exec_service("proxy", ["python", "-c", code_ca]).stdout.strip()
    info = json.loads(out.splitlines()[-1])
    assert info == {"key_exists": True, "key_mode": "0o600", "pub_exists": True}

    # App container filesystem has NO CA private key and no /data/proxy mount.
    code_find = (
        "import os\n"
        "hits=[]\n"
        "for base in ('/data', '/etc', '/opt', '/tmp'):\n"
        "    for root, dirs, files in os.walk(base):\n"
        "        for f in files:\n"
        "            if f in ('mitmproxy-ca.pem',) or 'ca-key' in f:\n"
        "                hits.append(os.path.join(root, f))\n"
        "print('HITS=' + repr(hits))"
    )
    out_app = l4.exec_service("app", ["python", "-c", code_find]).stdout
    assert "HITS=[]" in out_app, out_app

    # Public cert download via authenticated app route works and never leaks private key.
    r_cert = l4.api("GET", "/api/proxy/ca.crt")
    assert r_cert.status_code == 200, r_cert.text
    assert b"BEGIN CERTIFICATE" in r_cert.content and b"PRIVATE KEY" not in r_cert.content

    # Proxy control API binds ONLY to proxy's ingest-net IP, not its public-egress-net IP.
    proxy_ins = l4.inspect_container(l4.service_container_id("proxy"))
    pub_net = _net_key_ending(proxy_ins, "public-egress-net")
    proxy_pub_ip = proxy_ins["NetworkSettings"]["Networks"][pub_net]["IPAddress"]
    assert proxy_pub_ip

    code_bind = f"""
import httpx
results = {{}}
for name, base in (("ingest_alias", "http://proxy-ingest:8791"), ("public_ip", "http://{proxy_pub_ip}:8791")):
    try:
        r = httpx.get(base + "/v1/status", timeout=3.0)
        results[name] = f"http_{{r.status_code}}"
    except Exception:
        results[name] = "unreachable"
import os
r_auth = httpx.get("http://proxy-ingest:8791/v1/status", headers={{"Authorization": "Bearer " + os.environ["MENDICANT_INTERNAL_TOKEN"]}}, timeout=3.0)
results["authed"] = r_auth.status_code
print("RESULTS=" + __import__("json").dumps(results))
"""
    out_bind = l4.exec_service("app", ["python", "-c", code_bind]).stdout
    line = [ln for ln in out_bind.splitlines() if ln.startswith("RESULTS=")][-1]
    res = json.loads(line[len("RESULTS=") :])
    assert res["ingest_alias"] == "http_401", res  # listener up on ingest-net, auth enforced
    assert res["authed"] == 200, res
    assert res["public_ip"] == "unreachable", f"Proxy control port reachable on public-egress IP! {res}"


def test_03_install_sh_clean_checkout_under_10_minutes(l4: L4Context) -> None:
    """Run install.sh from a clean copied checkout with isolated project + port."""
    proj = f"m2l4inst{uuid4().hex[:5]}"
    l4.extra_compose_projects.append(proj)
    install_root = l4.work / f"install-{proj}"
    ignore = shutil.ignore_patterns(
        ".git", ".env", "web/node_modules", "web/dist", "node_modules",
        "backups", "__pycache__", ".pytest_cache", ".ruff_cache", "dist", "build",
    )
    shutil.copytree(l4.repo, install_root, ignore=ignore)

    port2 = free_port()
    env = {**l4.merged_env(), "COMPOSE_PROJECT_NAME": proj, "MENDICANT_PORT": str(port2)}

    t0 = time.monotonic()
    try:
        p = subprocess.run(
            ["bash", "install.sh"],
            cwd=str(install_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=600,
        )
        elapsed = time.monotonic() - t0
        assert p.returncode == 0, f"install.sh failed:\nSTDOUT:\n{p.stdout[-4000:]}\nSTDERR:\n{p.stderr[-4000:]}"
        assert elapsed < 600.0, f"install.sh took {elapsed:.1f}s (> 600s gate)"

        r = subprocess.run(
            ["curl", "-fsS", f"http://127.0.0.1:{port2}/api/ready"],
            capture_output=True, text=True, timeout=10,
        )
        assert r.returncode == 0 and "true" in r.stdout.lower(), r.stdout

        # Verify setup token was printed to terminal and admin setup file existed
        assert "setup token" in p.stdout.lower() or "admin account may already" in p.stdout.lower()

        # .env inside install_root is mode 0600 and secrets are non-empty distinct values
        env_text = (install_root / ".env").read_text()
        lines = dict(ln.split("=", 1) for ln in env_text.splitlines() if "=" in ln)
        assert len(lines["MENDICANT_INTERNAL_TOKEN"]) >= 32
        assert lines["MENDICANT_INTERNAL_TOKEN"] != lines["MENDICANT_SANDBOX_TOKEN"]
        mode = (install_root / ".env").stat().st_mode & 0o777
        assert mode == 0o600, oct(mode)
    finally:
        subprocess.run(
            ["docker", "compose", "-p", proj, "down", "-v", "--remove-orphans"],
            cwd=str(install_root), env=env, capture_output=True, timeout=180,
        )
        if proj in l4.extra_compose_projects:
            l4.extra_compose_projects.remove(proj)
