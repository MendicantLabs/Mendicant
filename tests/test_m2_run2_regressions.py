"""Regression tests for Run 2 real-Docker failures (Gate 3A/3B run on agent-01)."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[1]


def test_restore_sh_stages_0755_0644_copy_from_0700_parent_and_recovers_on_error(tmp_path):
    # Parent dir mode 0700 mimics L4's tempfile.mkdtemp work directory.
    src_dir = tmp_path / "l4-work-0700" / "host-backups"
    src_dir.mkdir(parents=True)
    os.chmod(src_dir.parent, 0o700)
    archive_name = "mendicant-backup-20261228T194709Z-abcdef.zip"
    archive = src_dir / archive_name
    archive.write_bytes(b"dummy-zip-bytes")
    os.chmod(archive, 0o600)

    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    docker_py = bin_dir / "docker"
    log_file = tmp_path / "docker-calls.jsonl"
    stage_modes_file = tmp_path / "stage-modes.json"
    docker_py.write_text(
        f"#!{sys.executable}\n"
        "import json, os, stat, sys\n"
        f"log_path = {str(log_file)!r}\n"
        f"modes_path = {str(stage_modes_file)!r}\n"
        "args = sys.argv[1:]\n"
        "with open(log_path, 'a') as fh:\n"
        "    fh.write(json.dumps(args) + '\\n')\n"
        "if 'run' in args:\n"
        "    vidx = args.index('-v') + 1\n"
        "    vol = args[vidx]\n"
        "    src, rest = vol.split(':/mnt/mendicant-restore', 1)\n"
        "    staged = os.path.join(src, os.path.basename(" + repr(archive_name) + "))\n"
        "    info = {'src': src, 'dir_mode': oct(stat.S_IMODE(os.stat(src).st_mode)), 'file_mode': oct(stat.S_IMODE(os.stat(staged).st_mode))}\n"
        "    json.dump(info, open(modes_path, 'w'))\n"
        "    sys.exit(1 if os.environ.get('FAKE_DOCKER_FAIL_RUN') == '1' else 0)\n"
        "sys.exit(0)\n"
    )
    docker_py.chmod(0o755)
    curl_py = bin_dir / "curl"
    curl_py.write_text(f"#!{sys.executable}\nimport sys; sys.stdout.write('200')\n")
    curl_py.chmod(0o755)

    env = {**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin", "MENDICANT_PORT": "19876"}

    # 1) Success path: staged mount must be 0755 dir / 0644 file, original untouched, staging removed after.
    ok_run = subprocess.run(["bash", str(REPO / "restore.sh"), "--archive", str(archive), "--yes"], cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=30)
    assert ok_run.returncode == 0, f"{ok_run.stdout}\n{ok_run.stderr}"
    info = json.loads(stage_modes_file.read_text())
    assert info["dir_mode"] == "0o755" and info["file_mode"] == "0o644", info
    assert not os.path.exists(info["src"]), "staging dir not cleaned up"
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600, "original archive mode changed"
    assert stat.S_IMODE(src_dir.parent.stat().st_mode) == 0o700, "original parent mode changed"

    # 2) Failure path: restore run fails, EXIT trap restarts app and waits ready, staging cleaned, exit non-zero.
    log_file.unlink(missing_ok=True)
    env_fail = dict(env, FAKE_DOCKER_FAIL_RUN="1")
    fail_run = subprocess.run(["bash", str(REPO / "restore.sh"), "--archive", str(archive), "--yes"], cwd=str(tmp_path), env=env_fail, capture_output=True, text=True, timeout=30)
    assert fail_run.returncode != 0
    calls = [json.loads(ln) for ln in log_file.read_text().splitlines()]
    assert any("up" in c and "-d" in c and "app" in c for c in calls), f"app was not restarted after failed restore: {calls}"
    info2 = json.loads(stage_modes_file.read_text())
    assert not os.path.exists(info2["src"]), "staging dir leaked after failure"


def test_l4_static_no_tuple_unpack_of_sandbox_sh_and_policy_gate_scope_logic():
    t2 = (REPO / "tests_l4" / "test_l4_02_sandbox_guardrails.py").read_text()
    assert "_, r_ws = l4.sandbox_sh" not in t2 and "_, r_meta = l4.sandbox_sh" not in t2
    assert "_, r_sbm = l4.sandbox_sh" not in t2 and "_, r_ing = l4.sandbox_sh" not in t2
    t3 = (REPO / "tests_l4" / "test_l4_03_proxy_containment_and_mitm.py").read_text()
    assert 'EngagementScope.from_dict({json.dumps({"allowed_networks": [in_ip + "/32"], "allowed_ports": [8000, 8443]})})' in t3 and "})!r})" not in t3

    from mendicant.agents.scope import EngagementScope
    from mendicant.tools.policy_gate import PolicyContext, PolicyGate

    in_ip, out_ip = "172.18.0.4", "172.18.0.5"
    scope_dict = {"allowed_networks": [in_ip + "/32"], "allowed_ports": [8000, 8443]}
    scope = EngagementScope.from_dict(json.loads(json.dumps(scope_dict)))
    ctx = PolicyContext(engagement_id="task-x", scope=scope, mode="guided")

    async def _check():
        pg = PolicyGate(None)
        d1 = await pg.evaluate(tool_name="http_request", args={"url": f"http://{out_ip}:8000/pg-block"}, context=ctx)
        d2 = await pg.evaluate(tool_name="bash", args={"command": f"curl http://{out_ip}:8000/pg-bash"}, context=ctx)
        sc_meta = EngagementScope.from_dict({"allowed_networks": ["169.254.0.0/16"], "allowed_ports": [80]})
        ctx_meta = PolicyContext(engagement_id="task-x", scope=sc_meta, mode="guided")
        d3 = await pg.evaluate(tool_name="http_request", args={"url": "http://169.254.169.254/latest"}, context=ctx_meta)
        return [d1, d2, d3]

    decisions = asyncio.run(_check())
    assert all(not d.allowed and d.blocked_by_scope for d in decisions), [
        {"allowed": d.allowed, "scope_block": d.blocked_by_scope, "reason": d.reason} for d in decisions
    ]

    # Also execute the L4 crash-recovery check_code snippet standalone against a
    # temp SQLite DB so missing imports / NameErrors fail in Gate 3A, not only on Docker.
    import tempfile
    t4_src = (REPO / "tests_l4" / "test_l4_04_backup_restore_and_crash.py").read_text()
    raw_block = t4_src.split('    check_code = f"""\n', 1)[1].split('\n""', 1)[0]
    snippet = raw_block.replace("{{", "{").replace("}}", "}").replace("{intent_id!r}", repr("intent-check-1"))
    db_file = Path(tempfile.mkdtemp(prefix="m2-checkcode-")) / "check.db"

    async def _seed_intent():
        from mendicant.db.base import make_engine, session_factory as make_sf
        from mendicant.db.models import Base, Intent
        eng = make_engine(f"sqlite+aiosqlite:///{db_file}")
        try:
            async with eng.begin() as conn:
                await conn.run_sync(lambda sync_c: Base.metadata.create_all(sync_c))
            sf = make_sf(eng)
            async with sf() as s:
                s.add(Intent(
                    id="intent-check-1", engagement_id=None, instruction="crash probe",
                    status="interrupted", error="process_restarted", priority=1,
                    attempts=1, max_attempts=1, skill_tags=[], allowed_mcp_categories=[], state_version=0,
                ))
                await s.commit()
        finally:
            await eng.dispose()

    asyncio.run(_seed_intent())
    r_sub = subprocess.run(
        [sys.executable, "-c", snippet],
        env={**os.environ, "MENDICANT_DATABASE_URL": f"sqlite+aiosqlite:///{db_file}"},
        capture_output=True, text=True, timeout=30,
    )
    assert r_sub.returncode == 0, f"check_code snippet failed standalone:\n{r_sub.stderr}"
    line = [ln for ln in r_sub.stdout.splitlines() if ln.startswith("INTENT=")][-1]
    parsed = json.loads(line[7:])
    assert parsed["status"] == "interrupted"


def test_l4_api_recovers_after_multiple_consecutive_resets(monkeypatch):
    import importlib.util
    import time

    monkeypatch.setattr(time, "sleep", lambda s: None)
    spec = importlib.util.spec_from_file_location("l4_harness_r3_mod", REPO / "tests_l4" / "l4_harness.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    ctx = mod.L4Context(
        repo=REPO, project="p", env={}, env_file=Path("/tmp/e"), work=Path("/tmp"), port=1,
        client=httpx.Client(base_url="http://127.0.0.1:1"),
    )

    attempts = {"n": 0}

    class FlakyClient:
        def __init__(self, fail: bool):
            self.cookies = httpx.Cookies()
            self.fail = fail
        def request(self, *a, **k):
            attempts["n"] += 1
            if self.fail and attempts["n"] <= 3:
                raise httpx.ReadError("[Errno 104] Connection reset by peer")
            return types_ok()
        def close(self):
            pass

    def types_ok():
        return httpx.Response(200, json={"ok": True}, request=httpx.Request("GET", "http://x/api/ready"))

    clients = [FlakyClient(True), FlakyClient(True), FlakyClient(True), FlakyClient(False)]
    idx = {"i": 0}

    def fake_reset():
        idx["i"] += 1
        ctx.client = clients[idx["i"]]

    ctx.client = clients[0]
    ctx.reset_client = fake_reset
    r = ctx.api("GET", "/api/tasks")
    assert r.status_code == 200 and attempts["n"] == 4
    ctx.client.close()
