"""Pytest fixtures for L4 real-Docker E2E (zero skips)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from typing import Any

import httpx
import pytest

from l4_harness import L4Context, L4_PASSWORD, REPO


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="session")
def l4() -> Any:
    if not shutil.which("docker"):
        raise RuntimeError("L4 requires Docker CLI; refusing to skip")
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        raise RuntimeError("L4 requires a running Docker daemon; refusing to skip")
    if subprocess.run(["docker", "compose", "version"], capture_output=True).returncode != 0:
        raise RuntimeError("L4 requires Docker Compose v2; refusing to skip")

    work = Path(tempfile.mkdtemp(prefix="mendicant-l4-"))
    project = f"m2l4{uuid.uuid4().hex[:6]}"
    port = _free_port()
    sock = Path("/var/run/docker.sock")
    docker_gid = str(sock.stat().st_gid) if sock.exists() else "0"

    env = {
        "COMPOSE_PROJECT_NAME": project,
        "MENDICANT_TAG": "0.2.0a1",
        "MENDICANT_SANDBOX_IMAGE": "mendicant/sandbox:0.2.0a1",
        "MENDICANT_PORT": str(port),
        "MENDICANT_BIND_HOST": "127.0.0.1",
        "MENDICANT_PUBLIC_ORIGIN": "",
        "MENDICANT_SECRET_KEY": secrets.token_urlsafe(36),
        "MENDICANT_INTERNAL_TOKEN": secrets.token_urlsafe(32),
        "MENDICANT_SANDBOX_TOKEN": secrets.token_urlsafe(32),
        "DOCKER_GID": docker_gid,
        "MENDICANT_PROXY_SSL_INSECURE": "1",
    }
    env_file = work / "l4.env"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")
    os.chmod(env_file, 0o600)

    t0 = time.monotonic()
    subprocess.run(["docker", "pull", "-q", "python:3.12-slim-bookworm"], capture_output=True, timeout=300)

    p_sb = subprocess.run(
        ["docker", "build", "-f", str(REPO / "docker" / "Dockerfile.sandbox"), "-t", "mendicant/sandbox:0.2.0a1", str(REPO)],
        capture_output=True, text=True, timeout=900,
    )
    assert p_sb.returncode == 0, f"sandbox image build failed:\n{p_sb.stdout[-4000:]}\n{p_sb.stderr[-4000:]}"

    compose_cmd = [
        "docker", "compose", "-f", str(REPO / "docker-compose.yml"),
        "--project-directory", str(REPO), "--env-file", str(env_file), "-p", project, "build",
    ]
    p_build = subprocess.run(compose_cmd, env={**os.environ, **env}, capture_output=True, text=True, timeout=1200)
    assert p_build.returncode == 0, f"compose build failed:\n{p_build.stdout[-4000:]}\n{p_build.stderr[-4000:]}"
    build_seconds = time.monotonic() - t0

    up_env = {**os.environ, **env}
    p_up = subprocess.run(
        ["docker", "compose", "-f", str(REPO / "docker-compose.yml"), "--project-directory", str(REPO), "--env-file", str(env_file), "-p", project, "up", "-d"],
        env=up_env, capture_output=True, text=True, timeout=600,
    )
    assert p_up.returncode == 0, f"compose up failed: {p_up.stderr[-3000:]}"

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 180.0
    ready = False
    last_body = ""
    while time.monotonic() < deadline:
        try:
            r = httpx.get(f"{base_url}/api/ready", timeout=4.0, trust_env=False)
            last_body = r.text
            if r.status_code == 200 and r.json().get("ready", True) is True:
                ready = True
                break
        except Exception:
            pass
        time.sleep(2.0)
    assert ready, f"Stack did not become ready in 180s; last /api/ready body: {last_body}"

    p_tok = subprocess.run(
        ["docker", "compose", "-f", str(REPO / "docker-compose.yml"), "--project-directory", str(REPO), "--env-file", str(env_file), "-p", project, "exec", "-T", "app", "cat", "/data/setup_token.txt"],
        env=up_env, capture_output=True, text=True, timeout=30,
    )
    assert p_tok.returncode == 0 and p_tok.stdout.strip(), f"could not read setup token: {p_tok.stderr}"

    client = httpx.Client(base_url=base_url, trust_env=False, timeout=30.0)
    r_setup = client.post("/api/setup", json={"token": p_tok.stdout.strip(), "password": L4_PASSWORD})
    assert r_setup.status_code == 200, f"setup failed {r_setup.status_code}: {r_setup.text}"

    ctx = L4Context(
        repo=REPO, project=project, env=env, env_file=env_file, work=work, port=port,
        client=client, build_seconds=build_seconds,
    )
    r_me = ctx.api("GET", "/api/tasks")
    assert r_me.status_code == 200, f"authed API call after setup failed {r_me.status_code}: {r_me.text}"

    try:
        yield ctx
    finally:
        client.close()
        ctx.compose("down", "-v", "--remove-orphans", check=False, timeout=300)
        for tid in sorted(ctx.tracked_task_ids):
            ps = subprocess.run(["docker", "ps", "-aq", "--filter", f"label=mendicant.task_id={tid}"], capture_output=True, text=True)
            for cid in ps.stdout.split():
                subprocess.run(["docker", "rm", "-f", cid], capture_output=True)
            nets = subprocess.run(["docker", "network", "ls", "-q", "--filter", f"label=mendicant.task_id={tid}"], capture_output=True, text=True)
            for nid in nets.stdout.split():
                subprocess.run(["docker", "network", "rm", nid], capture_output=True)
            vol = f"mendicant-ws-{tid}"
            if subprocess.run(["docker", "volume", "inspect", vol], capture_output=True).returncode == 0:
                subprocess.run(["docker", "volume", "rm", vol], capture_output=True)
        for cname in ctx.tracked_canary_names:
            subprocess.run(["docker", "rm", "-f", cname], capture_output=True)
        for proj in ctx.extra_compose_projects:
            subprocess.run(["docker", "compose", "-p", proj, "down", "-v", "--remove-orphans"], capture_output=True, timeout=120)
        shutil.rmtree(work, ignore_errors=True)


def _redact_diag(text: str, env: dict[str, str]) -> str:
    import re

    out = text
    for k, v in (env or {}).items():
        if any(tag in k for tag in ("TOKEN", "SECRET", "PASSWORD")) and v and len(v) >= 6:
            out = out.replace(v, "<redacted>")
    out = out.replace(L4_PASSWORD, "<redacted>")
    out = re.sub(r"(?i)(authorization['\"\s:=]+bearer\s+)[^'\"\s,}]+", r"\1<redacted>", out)
    out = re.sub(r"(?i)(\"?(?:password|token|secret_key)\"?\s*[:=]\s*\"?)([^\s\",}]{8,})", r"\1<redacted>", out)
    return out


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.when != "call" or not report.failed:
        return
    ctx = item.funcargs.get("l4")
    if ctx is None or not isinstance(ctx, L4Context):
        return
    parts: list[str] = []

    def _safe(label: str, fn) -> None:
        try:
            res = fn()
            out = res.stdout if hasattr(res, "stdout") else str(res)
            err = getattr(res, "stderr", "")
            parts.append(f"=== {label} ===\n{out[-8000:]}\n{err[-2000:]}")
        except Exception as exc:
            parts.append(f"=== {label} failed: {type(exc).__name__}: {exc} ===")

    _safe("compose ps -a", lambda: ctx.compose("ps", "-a", check=False, timeout=30))
    _safe(
        "managed sandbox containers",
        lambda: ctx.docker("ps", "-a", "--filter", "label=mendicant.managed=true", check=False, timeout=30),
    )
    for svc in ("sandbox-manager", "proxy"):
        _safe(f"compose logs {svc}", lambda s=svc: ctx.compose("logs", "--tail=60", s, check=False, timeout=45))
    _safe("compose logs app", lambda: ctx.compose("logs", "--tail=50", "app", check=False, timeout=45))
    try:
        ps = ctx.docker(
            "ps", "-aq", "--filter", "label=mendicant.managed=true", check=False, timeout=30
        ).stdout.split()
        for cid in ps[:12]:
            _safe(f"sandbox container logs {cid[:12]}", lambda c=cid: ctx.docker("logs", "--tail=40", c, check=False, timeout=30))
    except Exception:
        pass
    text = _redact_diag("\n".join(parts), ctx.env)
    report.sections.append(("L4 compose diagnostics (tokens redacted)", text[-22000:]))


@pytest.fixture(autouse=True)
def _ensure_app_ready_before_each_l4_test(request):
    # Prevent cascade connection-reset failures if a previous test stopped,
    # killed, or restarted app (including failed restore.sh paths).
    ctx = request.getfixturevalue("l4")
    if not isinstance(ctx, L4Context):
        return
    deadline = time.monotonic() + 120.0
    last_err = ""
    while time.monotonic() < deadline:
        try:
            r = httpx.get(f"{ctx.base_url}/api/ready", timeout=3.0, trust_env=False)
            if r.status_code == 200:
                ctx.reset_client()
                return
            last_err = f"status {r.status_code}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
        time.sleep(2.0)
    raise RuntimeError(f"L4 app not /api/ready before {request.node.nodeid}: {last_err}")
