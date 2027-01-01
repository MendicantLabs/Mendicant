"""Shared L4Context class and helpers for L4 real-Docker E2E tests.

Zero-skip policy: every missing prerequisite (Docker daemon, Compose v2, build
failure, readiness timeout) raises an error and fails the run. Never calls
``pytest.skip``.

Isolation: uses its own random ``COMPOSE_PROJECT_NAME`` and random loopback host
port, never touches the operator's repo ``.env`` file, and tears down only
resources carrying this run's compose project or explicitly recorded task IDs.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

REPO = Path(__file__).resolve().parents[1]
L4_PASSWORD = "M2-L4-Gate-Pass!987654321"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class L4Context:
    repo: Path
    project: str
    env: dict[str, str]
    env_file: Path
    work: Path
    port: int
    client: httpx.Client
    build_seconds: float = 0.0
    tracked_task_ids: set[str] = field(default_factory=set)
    tracked_canary_names: list[str] = field(default_factory=list)
    extra_compose_projects: list[str] = field(default_factory=list)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def merged_env(self) -> dict[str, str]:
        return {**os.environ, **self.env}

    def run(self, args: list[str], *, check: bool = True, timeout: float = 600.0, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = self.merged_env()
        if env_extra:
            env.update(env_extra)
        p = subprocess.run(args, cwd=str(self.repo), env=env, capture_output=True, text=True, timeout=timeout)
        if check and p.returncode != 0:
            raise AssertionError(
                f"command failed ({p.returncode}): {' '.join(args)}\nstdout:\n{p.stdout[-3000:]}\nstderr:\n{p.stderr[-3000:]}"
            )
        return p

    def compose(self, *args: str, check: bool = True, timeout: float = 600.0, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        cmd = [
            "docker", "compose",
            "-f", str(self.repo / "docker-compose.yml"),
            "--project-directory", str(self.repo),
            "--env-file", str(self.env_file),
            "-p", self.project,
            *args,
        ]
        return self.run(cmd, check=check, timeout=timeout, env_extra=env_extra)

    def docker(self, *args: str, check: bool = True, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
        return self.run(["docker", *args], check=check, timeout=timeout)

    def inspect_container(self, ref: str) -> dict[str, Any]:
        p = self.docker("inspect", ref)
        data = json.loads(p.stdout)
        assert data and isinstance(data, list), f"no container inspect result for {ref}"
        return data[0]

    def service_container_id(self, service: str) -> str:
        p = self.compose("ps", "-q", service)
        cid = p.stdout.strip().splitlines()[0] if p.stdout.strip() else ""
        assert cid, f"service {service} has no container"
        return cid

    def exec_service(self, service: str, argv: list[str], *, check: bool = True, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
        return self.compose("exec", "-T", service, *argv, check=check, timeout=timeout)

    def exec_sidecar(self, method: str, path: str, body: dict[str, Any] | None = None, *, timeout: float = 120.0) -> tuple[int, Any]:
        # Pass repr(body) directly to json=. Wrapping json.dumps in repr double-encodes
        # the body as a JSON string, which makes FastAPI return 422.
        code = (
            "import os, json, sys, httpx\n"
            "try:\n"
            f"    r = httpx.request({method!r}, 'http://sandbox-manager:8790' + {path!r}, "
            f"json={repr(body)}, headers={{'Authorization': 'Bearer ' + os.environ['MENDICANT_SANDBOX_TOKEN']}}, timeout={float(timeout)!r})\n"
            "    out = str(r.status_code) + '\\n' + r.text\n"
            "except Exception as e:\n"
            "    out = '599\\n' + json.dumps({'code': 'harness_sidecar_transport_error', 'detail': type(e).__name__ + ': ' + str(e)[:500]})\n"
            "sys.stdout.write('\\n__L4_STATUS__' + out)\n"
        )
        p = self.exec_service("app", ["python", "-c", code], check=False, timeout=timeout + 30.0)
        marker = "__L4_STATUS__"
        idx = p.stdout.rfind(marker)
        assert idx >= 0, f"sidecar call subprocess failed rc={p.returncode}: {p.stdout[-1000:]} {p.stderr[-2000:]}"
        tail = p.stdout[idx + len(marker) :].lstrip("\n")
        status_line, _, rest = tail.partition("\n")
        status_code = int(status_line.strip())
        rest = rest.strip()
        try:
            parsed: Any = json.loads(rest) if rest else {}
        except json.JSONDecodeError:
            parsed = rest
        return status_code, parsed

    def sandbox_exec(self, task_id: str, argv: list[str], *, timeout_s: float = 30.0, cwd: str = "/workspace", expect_200: bool = True) -> tuple[int, dict[str, Any]]:
        status, body = self.exec_sidecar(
            "POST",
            f"/v1/sandboxes/{task_id}/exec",
            {"argv": argv, "timeout_s": timeout_s, "cwd": cwd},
            timeout=max(60.0, float(timeout_s) + 60.0),
        )
        if expect_200:
            assert status == 200 and isinstance(body, dict), f"sidecar exec failed status={status}: {body}"
        return status, body

    def sandbox_sh(self, task_id: str, command: str, *, timeout_s: float = 30.0, expect_200: bool = True) -> dict[str, Any]:
        status, body = self.sandbox_exec(task_id, ["/bin/sh", "-c", command], timeout_s=timeout_s, expect_200=expect_200)
        assert status == 200, f"exec rejected: {status} {body}"
        return body

    def reset_client(self) -> None:
        cookies = list(self.client.cookies.jar)
        try:
            self.client.close()
        except Exception:
            pass
        self.client = httpx.Client(base_url=self.base_url, trust_env=False, timeout=30.0)
        for c in cookies:
            self.client.cookies.set(c.name, c.value, domain=c.domain, path=c.path)

    def api(self, method: str, path: str, *, json_body: Any = None, timeout: float = 60.0, params: dict[str, Any] | None = None) -> httpx.Response:
        import time

        def _headers() -> dict[str, str]:
            csrf = ""
            for c in reversed(list(self.client.cookies.jar)):
                if c.name == "mendicant_csrf":
                    csrf = c.value
                    break
            return {"X-CSRF-Token": csrf} if csrf else {}

        # Pooled keepalive sockets or early app startup after stop/kill/restore can
        # reset connections. Recreate client and retry up to 4 attempts with backoff.
        last_exc: Exception | None = None
        for attempt in range(4):
            try:
                return self.client.request(method, path, json=json_body, params=params, headers=_headers(), timeout=timeout)
            except (httpx.ReadError, httpx.RemoteProtocolError, httpx.ConnectError) as exc:
                last_exc = exc
                self.reset_client()
                if attempt < 3:
                    time.sleep(2.0)
        assert last_exc is not None
        raise last_exc

    def create_task(self, name: str, *, network_mode: str = "proxy_only", scope: dict[str, Any] | None = None) -> dict[str, Any]:
        r = self.api(
            "POST",
            "/api/tasks",
            json_body={
                "name": name,
                "objective": "M2 L4 containment test task",
                "mode": "guided",
                "network_mode": network_mode,
                "scope": scope or {"allowed_networks": ["10.0.0.0/8"], "allowed_ports": [80, 443, 8000, 8443]},
            },
        )
        assert r.status_code in (200, 201), f"create task failed {r.status_code}: {r.text}"
        row = r.json()
        tid = row.get("id") or row.get("task_id")
        assert tid, row
        self.tracked_task_ids.add(str(tid))
        return row

    def ensure_sandbox(self, task_id: str) -> dict[str, Any]:
        r = self.api("POST", f"/api/tasks/{task_id}/sandbox/ensure", json_body={}, timeout=180.0)
        assert r.status_code == 200, f"ensure sandbox failed {r.status_code}: {r.text}"
        return r.json()


