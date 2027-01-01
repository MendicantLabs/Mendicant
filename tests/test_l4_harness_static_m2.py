"""Non-Docker unit tests for L4 harness helpers and live smoke failure reporting."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import types
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_l4_ctx():
    l4h = _load_module("l4_harness_unit_mod", REPO / "tests_l4" / "l4_harness.py")
    ctx = l4h.L4Context(
        repo=REPO,
        project="m2l4unit",
        env={},
        env_file=Path("/tmp/nonexistent-l4.env"),
        work=Path("/tmp"),
        port=18799,
        client=httpx.Client(base_url="http://127.0.0.1:18799"),
    )
    return ctx


def test_l4_exec_sidecar_sends_dict_json_not_json_string(monkeypatch):
    ctx = _make_l4_ctx()
    monkeypatch.setenv("MENDICANT_SANDBOX_TOKEN", "tok-unit-test-secret")
    seen: list[dict] = []

    def fake_request(method, url, **kwargs):
        seen.append({"method": method, "url": url, **kwargs})
        if kwargs.get("json") == {"bad": "body"}:
            return httpx.Response(409, json={"code": "sandbox_not_running", "detail": "logs tail here"})
        return httpx.Response(200, json={"ok": True, "argv": (kwargs.get("json") or {}).get("argv")})

    monkeypatch.setattr(httpx, "request", fake_request)

    def fake_exec_service(service, argv, check=True, timeout=120.0):
        code = argv[-1]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            exec(compile(code, "<exec_sidecar>", "exec"), {"__name__": "__main__"})
        return types.SimpleNamespace(stdout=buf.getvalue(), stderr="", returncode=0)

    ctx.exec_service = fake_exec_service  # type: ignore[method-assign]
    try:
        st, body = ctx.exec_sidecar("POST", "/v1/sandboxes/task123/exec", {"argv": ["id", "-u"]})
        assert st == 200 and body == {"ok": True, "argv": ["id", "-u"]}
        assert isinstance(seen[0]["json"], dict) and seen[0]["json"] == {"argv": ["id", "-u"]}

        st2, body2 = ctx.exec_sidecar("POST", "/v1/sandboxes/task123/exec", {"bad": "body"})
        assert st2 == 409 and body2["code"] == "sandbox_not_running"

        st3, body3 = ctx.exec_sidecar("GET", "/v1/sandboxes", None)
        assert st3 == 200 and seen[-1]["json"] is None
    finally:
        ctx.client.close()


def test_l4_exec_sidecar_transport_exception_returns_599(monkeypatch):
    ctx = _make_l4_ctx()
    monkeypatch.setenv("MENDICANT_SANDBOX_TOKEN", "tok-unit-test-secret")

    def boom(method, url, **kwargs):
        raise httpx.ReadError("connection reset by peer (simulated)")

    monkeypatch.setattr(httpx, "request", boom)

    def fake_exec_service(service, argv, check=True, timeout=120.0):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            exec(compile(argv[-1], "<exec_sidecar>", "exec"), {"__name__": "__main__"})
        return types.SimpleNamespace(stdout=buf.getvalue(), stderr="", returncode=0)

    ctx.exec_service = fake_exec_service  # type: ignore[method-assign]
    try:
        st, body = ctx.exec_sidecar("POST", "/v1/sandboxes/x/exec", {"argv": ["id"]})
        assert st == 599 and body["code"] == "harness_sidecar_transport_error"
        assert "connection reset" in body["detail"]
    finally:
        ctx.client.close()


def test_l4_api_retries_once_on_stale_keepalive_read_error():
    ctx = _make_l4_ctx()
    state = {"old_closed": False, "calls": 0}

    class FakeResp:
        status_code = 200

    class OldClient:
        cookies = httpx.Cookies()

        def request(self, *a, **k):
            state["calls"] += 1
            raise httpx.ReadError("[Errno 104] Connection reset by peer")

        def close(self):
            state["old_closed"] = True

    class NewClient:
        def __init__(self):
            self.cookies = httpx.Cookies()

        def request(self, *a, **k):
            state["calls"] += 1
            return FakeResp()

        def close(self):
            pass

    ctx.client = OldClient()  # type: ignore[assignment]
    old_close = ctx.client.close

    orig_reset = ctx.reset_client

    def _patched_reset():
        state["old_closed"] = True
        ctx.client = NewClient()  # type: ignore[assignment]
        _ = orig_reset, old_close

    ctx.reset_client = _patched_reset  # type: ignore[method-assign]
    r = ctx.api("GET", "/api/ready")
    assert r.status_code == 200 and state["old_closed"] and state["calls"] == 2
    ctx.client.close()


def test_smoke_failure_includes_redacted_diagnostics_and_restores_env(tmp_path, monkeypatch):
    sm = _load_module("agent_live_smoke_unit_mod", REPO / "scripts" / "agent_live_smoke.py")
    monkeypatch.setattr(sm, "REPO", tmp_path)
    monkeypatch.setattr(sm.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(sm, "_collect_diagnostics", lambda project: "compose ps: exited\nBearer supersecretvalue123\nMENDICANT_SANDBOX_TOKEN=smoke_secret_token_value_123456")

    orig_env = b"MENDICANT_SANDBOX_TOKEN=original_secret_value_123456\nMENDICANT_PORT=8787\n"
    env_path = tmp_path / ".env"
    env_path.write_bytes(orig_env)
    os.chmod(env_path, 0o600)

    (tmp_path / "install.sh").write_text(
        "#!/bin/sh\n"
        "echo 'MENDICANT_SANDBOX_TOKEN=smoke_secret_token_value_123456' > .env\n"
        "exit 1\n"
    )
    real_run = subprocess.run

    def fake_run(argv, **kwargs):
        if isinstance(argv, list) and argv and argv[0] == "bash" and "install.sh" in argv[1]:
            return real_run(argv, **kwargs)
        return subprocess.CompletedProcess(argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    monkeypatch.setattr(sm, "_docker_compose", lambda project, *a, **k: subprocess.CompletedProcess([], 0, "", ""))

    failed_msg = ""
    try:
        sm.run_smoke("m2smokeunit1", 19877, keep=False, skip_deploy=False)
    except sm.SmokeFailure as exc:
        failed_msg = str(exc)

    assert "install_sh_exit_zero" in failed_msg
    assert "deployment diagnostics" in failed_msg
    assert "compose ps: exited" in failed_msg
    # .env was restored byte-for-byte with 0600 permissions
    assert env_path.read_bytes() == orig_env
    assert stat.S_IMODE(env_path.stat().st_mode) == 0o600

    red = sm._redact_text("Authorization: Bearer abcdef1234567890 MENDICANT_SECRET_KEY=" + "x" * 24)
    assert "abcdef1234567890" not in red
    assert json.dumps({"ok": True})  # sanity
