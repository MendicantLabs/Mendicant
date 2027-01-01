#!/usr/bin/env python3
"""LLM-free live Docker deployment smoke test for Mendicant M2 (stdlib only on host).

Deploys a FRESH isolated Compose project via ``install.sh`` on a given loopback
port, completes first-run setup, verifies auth/CSRF, provisions a real per-task
sandbox and MITM listener through the API, executes ``id -u`` inside the sandbox
(expect ``10001``), checks proxy status/CA cert, and runs an online backup and
verified restore. Never prints the setup token or admin password. By default it
tears down ONLY its own Compose project (including volumes) afterwards.

Usage:
  python3 scripts/agent_live_smoke.py --project m2smoke01 --port 18787
  python3 scripts/agent_live_smoke.py --project m2smoke01 --port 18787 --keep
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, Request, build_opener

REPO = Path(__file__).resolve().parents[1]


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


class SmokeFailure(RuntimeError):
    pass


class HttpSession:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.jar = http.cookiejar.CookieJar()
        self.opener = build_opener(HTTPCookieProcessor(self.jar))

    def csrf(self) -> str:
        for c in list(self.jar):
            if c.name == "mendicant_csrf":
                return c.value
        return ""

    def req(self, method: str, path: str, body: dict[str, Any] | None = None, *, with_csrf: bool = True, timeout: float = 120.0) -> tuple[int, Any]:
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if with_csrf and self.csrf():
            headers["X-CSRF-Token"] = self.csrf()
        req = Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
                code = resp.status
        except HTTPError as exc:
            raw = exc.read()
            code = exc.code
        except URLError as exc:
            raise SmokeFailure(f"{method} {path} transport error: {exc.reason}") from exc
        try:
            parsed: Any = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            parsed = raw.decode("utf-8", errors="replace")
        return code, parsed


def _docker_compose(project: str, *args: str, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    cmd = ["docker", "compose", "--project-name", project, *args]
    env = dict(os.environ, COMPOSE_PROJECT_NAME=project)
    return subprocess.run(cmd, cwd=str(REPO), capture_output=True, text=True, timeout=timeout, env=env)


def _redact_text(text: str) -> str:
    out = text
    env_file = REPO / ".env"
    if env_file.is_file():
        try:
            for ln in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                if "=" in ln and not ln.lstrip().startswith("#"):
                    k, v = ln.split("=", 1)
                    if any(tag in k for tag in ("TOKEN", "SECRET", "PASSWORD")) and len(v.strip()) >= 6:
                        out = out.replace(v.strip(), "<redacted>")
        except OSError:
            pass
    out = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1<redacted>", out)
    out = re.sub(r"(?i)(password\"?\s*[:=]\s*\"?)([^\"\s,}]{6,})", r"\1<redacted>", out)
    return out


def _collect_diagnostics(project: str) -> str:
    parts: list[str] = []

    def _run(label: str, argv: list[str], timeout: float = 40) -> None:
        try:
            p = subprocess.run(argv, cwd=str(REPO), capture_output=True, text=True, timeout=timeout)
            parts.append(f"=== {label} (rc={p.returncode}) ===\n{p.stdout[-6000:]}\n{p.stderr[-4000:]}")
        except Exception as exc:
            parts.append(f"=== {label} failed: {type(exc).__name__}: {exc} ===")

    _run("compose ps -a", ["docker", "compose", "--project-name", project, "ps", "-a"], 30)
    _run("compose logs sandbox-manager proxy", ["docker", "compose", "--project-name", project, "logs", "--tail=60", "sandbox-manager", "proxy"], 50)
    try:
        pids = subprocess.run(
            ["docker", "ps", "-aq", "--filter", "label=mendicant.managed=true"],
            capture_output=True, text=True, timeout=20,
        ).stdout.split()
        for cid in pids[:8]:
            _run(f"sandbox logs {cid[:12]}", ["docker", "logs", "--tail=40", cid], 30)
    except Exception as exc:
        parts.append(f"sandbox ps failed: {exc}")
    return _redact_text("\n".join(parts))[-16000:]


def run_smoke(project: str, port: int, *, keep: bool, skip_deploy: bool) -> dict[str, Any]:
    if not shutil.which("docker"):
        raise SmokeFailure("docker CLI not found")
    if not (1 <= port <= 65535):
        raise SmokeFailure(f"invalid port {port}")
    if not skip_deploy and not _port_free(port):
        raise SmokeFailure(f"loopback port {port} is already in use; pass another --port")

    results: list[dict[str, Any]] = []

    def record(step: str, ok: bool, detail: Any = None) -> None:
        results.append({"step": step, "ok": bool(ok), "detail": detail})
        if not ok:
            raise SmokeFailure(f"step failed: {step}: {detail}")

    started = False
    t0 = time.monotonic()
    try:
        if not skip_deploy:
            env = dict(os.environ)
            env["MENDICANT_PORT"] = str(port)
            env["MENDICANT_BIND_HOST"] = "127.0.0.1"
            env["MENDICANT_PUBLIC_ORIGIN"] = ""
            env["COMPOSE_PROJECT_NAME"] = project
            # Isolated install from this directory's compose file. If .env exists from a prior
            # unrelated run in this tree, back it up and restore after our test is done.
            env_file = REPO / ".env"
            backup_env = env_file.read_bytes() if env_file.exists() else None
            try:
                if backup_env is not None:
                    env_file.unlink()
                p = subprocess.run(
                    ["bash", "install.sh"],
                    cwd=str(REPO),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=900,
                )
                started = True
                record("install_sh_exit_zero", p.returncode == 0, {"returncode": p.returncode})
                m_el = re.search(r"elapsed (\d+)s", p.stdout)
                elapsed_val = int(m_el.group(1)) if m_el else None
                record(
                    "install_sh_ready_under_600s",
                    elapsed_val is not None and elapsed_val < 600,
                    {"reported_elapsed_s": elapsed_val},
                )
            finally:
                if backup_env is not None and (REPO / ".env").exists():
                    # Preserve test .env separately? No: restore caller's original .env bytes exactly.
                    (REPO / ".env").write_bytes(backup_env)
                    os.chmod(REPO / ".env", 0o600)

        base_url = f"http://127.0.0.1:{port}"
        sess = HttpSession(base_url)

        # Ensure /api/ready responds 200
        deadline = time.monotonic() + 180
        ready = False
        while time.monotonic() < deadline:
            try:
                code, body = sess.req("GET", "/api/ready")
                if code == 200 and isinstance(body, dict) and body.get("ready", True):
                    ready = True
                    break
            except SmokeFailure:
                pass
            time.sleep(2)
        record("api_ready_200", ready, base_url)

        if skip_deploy:
            raise SmokeFailure("--skip-deploy is not supported for first-run setup smoke (pass a fresh project/port instead)")

        tok_p = _docker_compose(project, "exec", "-T", "app", "cat", "/data/setup_token.txt")
        setup_token = tok_p.stdout.strip() if tok_p.returncode == 0 else ""
        record("setup_token_present_in_volume", bool(setup_token), "read from /data/setup_token.txt (never printed)")

        password = "M2-Smoke!" + secrets.token_urlsafe(18)
        code, body = sess.req("POST", "/api/setup", {"token": setup_token, "password": password}, with_csrf=False)
        record("setup_admin_200", code == 200, code)

        code, body = sess.req("GET", "/api/tasks")
        record("authed_get_tasks_200", code == 200 and isinstance(body, dict) and "items" in body, code)

        code, _ = sess.req(
            "POST", "/api/tasks",
            {"name": "csrf probe", "network_mode": "proxy_only"}, with_csrf=False,
        )
        record("csrf_enforced_403_without_header", code == 403, code)

        code, task = sess.req(
            "POST", "/api/tasks",
            {
                "name": "agent live smoke sandbox",
                "objective": "Verify sandbox and proxy provisioning without an LLM",
                "mode": "guided",
                "network_mode": "proxy_only",
                "scope": {"allowed_networks": ["10.0.0.0/8"], "allowed_ports": [80, 443]},
            },
        )
        tid = (task or {}).get("id") if isinstance(task, dict) else None
        record("create_task_200", code in (200, 201) and bool(tid), {"status_code": code, "task_id": tid})

        code, sb = sess.req("POST", f"/api/tasks/{tid}/sandbox/ensure", {})
        record(
            "sandbox_ensure_200",
            code == 200 and isinstance(sb, dict) and bool(sb.get("container_id_short")) and sb.get("network_mode") == "proxy_only",
            sb if isinstance(sb, dict) else code,
        )

        # Execute id -u inside the sandbox via sidecar from app container (httpx exists inside app image).
        exec_code = (
            "import os, json, httpx; "
            "r = httpx.post('http://sandbox-manager:8790/v1/sandboxes/" + str(tid) + "/exec', "
            "json={'argv': ['/usr/bin/id', '-u']}, "
            "headers={'Authorization': 'Bearer ' + os.environ['MENDICANT_SANDBOX_TOKEN']}, timeout=30.0)\n"
            "try:\n"
            "    d = r.json()\n"
            "except Exception:\n"
            "    d = {'detail': r.text[:500]}\n"
            "print('EXECOUT=' + json.dumps({'http': r.status_code, 'exit': d.get('exit_code'), 'stdout': d.get('stdout'), 'stderr': d.get('stderr'), 'code': d.get('code'), 'detail': d.get('detail'), 'user': '10001:10001'}))\n"
        )
        ep = _docker_compose(project, "exec", "-T", "app", "python", "-c", exec_code, timeout=90)
        lines = [ln for ln in ep.stdout.splitlines() if ln.startswith("EXECOUT=")]
        ex = json.loads(lines[-1][8:]) if lines else {}
        record(
            "sandbox_exec_runs_as_uid_10001",
            ex.get("http") == 200 and ex.get("exit") == 0 and str(ex.get("stdout") or "").strip() == "10001",
            ex,
        )

        code, st = sess.req("POST", f"/api/tasks/{tid}/sandbox/stop", {})
        record("sandbox_stop_200", code == 200 and isinstance(st, dict) and st.get("stopped") is True, code)

        code, ps = sess.req("GET", "/api/proxy/status")
        record("proxy_status_ok", code == 200 and isinstance(ps, dict) and ps.get("ok") is True and ps.get("configured") is True, ps)

        code, pem = sess.req("GET", "/api/proxy/ca.crt")
        record(
            "proxy_ca_public_only_200",
            code == 200 and isinstance(pem, str) and "BEGIN CERTIFICATE" in pem and "PRIVATE KEY" not in pem,
            code,
        )

        code, binfo = sess.req("POST", "/api/system/backup", {})
        bname = (binfo or {}).get("filename") if isinstance(binfo, dict) else None
        record("online_backup_200", code == 200 and bool(bname), code)

        code, rinfo = sess.req("POST", "/api/system/restore", {"filename": bname, "confirm": True})
        record(
            "verified_restore_200",
            code == 200 and isinstance(rinfo, dict) and rinfo.get("restored") is True and rinfo.get("integrity_check") == "ok",
            code,
        )

        return {
            "ok": True,
            "project": project,
            "port": port,
            "total_seconds": round(time.monotonic() - t0, 1),
            "steps": results,
            "cleanup_performed": not keep,
        }
    except Exception as exc:
        # Capture diagnostics BEFORE `docker compose down -v` removes containers/logs.
        diag = _collect_diagnostics(project)
        msg = str(exc)
        raise SmokeFailure(f"{msg}\n\n--- deployment diagnostics (secrets redacted) ---\n{diag}") from exc
    finally:
        if started and not keep:
            if "tid" in locals() and tid:
                del_code = (
                    "import os, httpx; "
                    f"httpx.delete('http://sandbox-manager:8790/v1/sandboxes/{tid}?keep_volume=false', "
                    "headers={'Authorization': 'Bearer ' + os.environ['MENDICANT_SANDBOX_TOKEN']}, timeout=30.0)"
                )
                try:
                    _docker_compose(project, "exec", "-T", "app", "python", "-c", del_code, timeout=45)
                except Exception:
                    pass
            down = _docker_compose(project, "down", "-v", "--remove-orphans", timeout=180)
            # Remove leftover dynamic sandbox containers/networks labeled with this compose project if any.
            ps = subprocess.run(
                ["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"],
                capture_output=True, text=True,
            )
            for cid in ps.stdout.split():
                subprocess.run(["docker", "rm", "-f", cid], capture_output=True)
            if "tid" in locals() and tid:
                tcs = subprocess.run(["docker", "ps", "-aq", "--filter", f"label=mendicant.task_id={tid}"], capture_output=True, text=True).stdout.split()
                for cid in tcs:
                    subprocess.run(["docker", "rm", "-f", cid], capture_output=True)
                tns = subprocess.run(["docker", "network", "ls", "-q", "--filter", f"label=mendicant.task_id={tid}"], capture_output=True, text=True).stdout.split()
                for nid in tns:
                    subprocess.run(["docker", "network", "rm", nid], capture_output=True)
            # Task containers have mendicant labels, not compose project; clean by this smoke's task label prefix if any remain.
            print(json.dumps({"cleanup_rc": down.returncode}, indent=2), file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Mendicant M2 live Docker deployment smoke test (LLM-free)")
    ap.add_argument("--project", default=None, help="Isolated compose project name (default: m2smoke<random>)")
    ap.add_argument("--port", type=int, default=18787, help="Loopback host port to publish on (default: 18787)")
    ap.add_argument("--keep", action="store_true", help="Keep test stack and volumes running after smoke (default: tear down)")
    ap.add_argument("--skip-deploy", action="store_true", help="Reserved; refuses")
    args = ap.parse_args(argv)

    project = args.project or f"m2smoke{secrets.token_hex(3)}"
    if not all(c.isalnum() or c == "-" for c in project) or not project[0].isalnum():
        print(json.dumps({"ok": False, "error": "invalid --project name"}), file=sys.stderr)
        return 2
    try:
        res = run_smoke(project, args.port, keep=args.keep, skip_deploy=args.skip_deploy)
        json.dump(res, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    except SmokeFailure as exc:
        print(json.dumps({"ok": False, "project": project, "error": str(exc)}, indent=2), file=sys.stderr)
        if not args.keep:
            _docker_compose(project, "down", "-v", "--remove-orphans", timeout=180)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
