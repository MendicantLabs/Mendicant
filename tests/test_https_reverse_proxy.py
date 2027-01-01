from __future__ import annotations

import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import shutil
import subprocess

import yaml

REPO = Path(__file__).resolve().parents[1]
CADDY_IMAGE = "caddy:2.10.2@sha256:c3d7ee5d2b11f9dc54f947f68a734c84e9c9666c92c88a7f30b9cba5da182adb"


def _render_module():
    spec = importlib.util.spec_from_file_location("prepare_https", REPO / "scripts/prepare_https.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_render(tmp_path: Path, *extra: str) -> dict[str, object]:
    proc = subprocess.run(
        ["python3", "scripts/prepare_https.py", "--output-dir", str(tmp_path / "rendered"), *extra],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _load_https_override() -> dict[str, object]:
    class ComposeLoader(yaml.SafeLoader):
        pass

    ComposeLoader.add_constructor("!reset", lambda loader, node: loader.construct_sequence(node))
    return yaml.load((REPO / "docker-compose.https.yml").read_text(), Loader=ComposeLoader)


def test_https_override_removes_app_publish_and_uses_pinned_caddy() -> None:
    cfg = _load_https_override()
    app = cfg["services"]["app"]
    caddy = cfg["services"]["caddy"]
    assert app["ports"] == []
    assert app["environment"]["MENDICANT_SECURE_COOKIES"] == "true"
    assert caddy["image"] == CADDY_IMAGE
    assert caddy["ports"] == [
        "${MENDICANT_HTTPS_BIND_HOST:-0.0.0.0}:${MENDICANT_HTTPS_PORT:-443}:${MENDICANT_HTTPS_PORT:-443}",
        "${MENDICANT_HTTPS_BIND_HOST:-0.0.0.0}:${MENDICANT_HTTP_PORT:-80}:80",
    ]


def test_ip_render_uses_internal_ca_and_matching_container_port(tmp_path: Path) -> None:
    summary = _run_render(
        tmp_path,
        "--domain",
        "192.168.40.20",
        "--bind-host",
        "0.0.0.0",
        "--https-port",
        "8443",
        "--http-port",
        "8080",
    )
    assert summary["mode"] == "internal"
    assert summary["public_origin"] == "https://192.168.40.20:8443"
    caddyfile = Path(str(summary["caddyfile_path"])).read_text()
    assert "https://192.168.40.20:8443 {" in caddyfile
    assert "tls internal" in caddyfile and "reverse_proxy http://app:8787" in caddyfile
    env_text = Path(str(summary["env_path"])).read_text()
    assert "MENDICANT_HTTPS_PORT=8443" in env_text
    assert "TOKEN" not in env_text and "SECRET_KEY" not in env_text

    cfg = _load_https_override()
    rendered_https_port = cfg["services"]["caddy"]["ports"][0]
    target = rendered_https_port.replace("${MENDICANT_HTTPS_BIND_HOST:-0.0.0.0}", "0.0.0.0")
    target = target.replace("${MENDICANT_HTTPS_PORT:-443}", "8443")
    assert target == "0.0.0.0:8443:8443", target


def test_invalid_ports_domains_and_route_overlap_are_rejected(tmp_path: Path) -> None:
    for args in (
        ("--domain", "mendicant.lan", "--mode", "public"),
        ("--domain", "mendicant.example.com", "--mode", "public", "--https-port", "8443"),
        ("--domain", "bad domain.example", "--mode", "internal"),
        ("--domain", "2001:db8::10", "--mode", "internal"),
        ("--domain", "192.168.1.10", "--bind-host", "not-ip"),
        ("--domain", "192.168.1.10", "--https-port", "8443", "--http-port", "8443"),
        ("--domain", "192.168.1.10", "--edge-subnet", "192.168.250.0/31"),
    ):
        proc = subprocess.run(
            ["python3", "scripts/prepare_https.py", "--output-dir", str(tmp_path / "invalid"), *args],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode != 0, (args, proc.stdout)

    ph = _render_module()
    dest = int.from_bytes(ipaddress.IPv4Address("192.168.250.0").packed, "little")
    mask = int.from_bytes(ipaddress.IPv4Address("255.255.255.0").packed, "little")
    route_text = f"Iface Destination Gateway Flags RefCnt Use Metric Mask MTU Window IRTT\neth0 {dest:08X} 00000000 0003 0 0 100 {mask:08X} 0 0 0\n"
    try:
        ph._validate_host_routes(ipaddress.IPv4Network("192.168.250.0/24"), route_text)
    except ValueError:
        pass
    else:
        raise AssertionError("expected overlapping LAN route to be rejected")

    bridge_route = route_text.replace("eth0", "br-1234567890ab")
    # The HTTPS deployment's own existing Docker bridge route must not block re-runs.
    ph._validate_host_routes(ipaddress.IPv4Network("192.168.250.0/24"), bridge_route)


def test_public_domain_auto_uses_acme_without_internal_ca(tmp_path: Path) -> None:
    summary = _run_render(tmp_path, "--domain", "Mendicant.Example.com", "--mode", "auto")
    assert summary["mode"] == "public"
    assert summary["public_origin"] == "https://mendicant.example.com"
    assert "tls internal" not in Path(str(summary["caddyfile_path"])).read_text()


def _fake_docker_tree(tmp_path: Path) -> tuple[Path, dict[str, str], Path]:
    work = tmp_path / "tree"
    (work / "scripts").mkdir(parents=True)
    for rel in ("install-https.sh", "scripts/prepare_https.py", "docker-compose.yml", "docker-compose.https.yml"):
        dest = work / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, dest)
    (work / ".env").write_text("MENDICANT_SECRET_KEY=fixture-only\nCOMPOSE_PROJECT_NAME=httpsfixture\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "docker-calls.log"
    docker = fake_bin / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{log}"\n'
        'if [[ "$*" == *"version --short"* ]]; then echo "v2.32.0"; fi\n'
        "exit 0\n"
    )
    docker.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_bin}:/usr/bin:/bin"}
    return work, env, log


def test_stop_refuses_uninstalled_or_render_only_state(tmp_path: Path) -> None:
    work, env, log = _fake_docker_tree(tmp_path)
    stopped = subprocess.run(["bash", "install-https.sh", "--stop"], cwd=work, env=env, capture_output=True, text=True)
    assert stopped.returncode != 0
    assert not log.exists() or not any("down" in line for line in log.read_text().splitlines())

    rendered = subprocess.run(
        ["bash", "install-https.sh", "--render-only", "--domain", "192.168.10.30"],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert rendered.returncode == 0
    caddy_before = (work / ".mendicant-https/Caddyfile").read_text()
    env_before = (work / ".mendicant-https/https.env").read_text()
    refused = subprocess.run(["bash", "install-https.sh", "--stop"], cwd=work, env=env, capture_output=True, text=True)
    assert refused.returncode != 0
    assert not (log.exists() and any("down" in line for line in log.read_text().splitlines()))
    assert (work / ".mendicant-https/Caddyfile").read_text() == caddy_before
    assert (work / ".mendicant-https/https.env").read_text() == env_before


def test_stop_uses_saved_project_and_does_not_rewrite_saved_settings(tmp_path: Path) -> None:
    work, env, log = _fake_docker_tree(tmp_path)
    rendered = subprocess.run(
        ["bash", "install-https.sh", "--render-only", "--domain", "192.168.10.30", "--https-port", "8443"],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert rendered.returncode == 0
    https_dir = work / ".mendicant-https"
    (https_dir / "installed.json").write_text('{"project_name": "customsavedproj"}')
    caddy_before = (https_dir / "Caddyfile").read_text()
    env_before = (https_dir / "https.env").read_text()

    env["COMPOSE_PROJECT_NAME"] = "different-shell-project"
    stopped = subprocess.run(["bash", "install-https.sh", "--stop"], cwd=work, env=env, capture_output=True, text=True)
    assert stopped.returncode == 0, stopped.stderr
    calls = log.read_text().splitlines()
    down_calls = [line for line in calls if "down --remove-orphans" in line]
    assert len(down_calls) == 1 and "--project-name customsavedproj" in down_calls[0], calls
    assert not (https_dir / "installed.json").exists()
    assert (https_dir / "Caddyfile").read_text() == caddy_before
    assert (https_dir / "https.env").read_text() == env_before
