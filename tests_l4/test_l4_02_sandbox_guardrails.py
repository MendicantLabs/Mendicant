"""L4-02: sandbox sidecar guardrails, non-root exec, read-only fs, network isolation, orphans."""

from __future__ import annotations

import json

from l4_harness import L4Context


def _instance_id(l4: L4Context) -> str:
    out = l4.exec_service("app", ["cat", "/data/instance_id"]).stdout.strip()
    assert out, "instance_id missing on app /data volume"
    return out.splitlines()[-1].strip()


def test_01_sidecar_guardrails_and_non_root_sandbox(l4: L4Context) -> None:
    task_row = l4.create_task("L4 guardrail sandbox", network_mode="proxy_only")
    tid = task_row["id"]
    inst = _instance_id(l4)

    # Reject unallowlisted image and dangerous overrides BEFORE touching Docker.
    st_bad_img, body_bad_img = l4.exec_sidecar("POST", "/v1/sandboxes", {
        "task_id": "l4badimg1", "engagement_id": "l4badimg1", "instance_id": inst,
        "image": "alpine:latest", "network_mode": "proxy_only",
    })
    assert st_bad_img == 403 and body_bad_img["code"] == "image_not_allowed"

    for extra in ({"privileged": True}, {"cap_add": ["SYS_ADMIN"]}, {"volumes": {"/etc": "/host_etc"}}, {"network_mode": "host"}):
        payload = {
            "task_id": "l4badcfg1", "engagement_id": "l4badcfg1", "instance_id": inst,
            "image": "mendicant/sandbox:0.2.0a1", "network_mode": "proxy_only",
        }
        payload.update(extra)
        st, _ = l4.exec_sidecar("POST", "/v1/sandboxes", payload)
        assert st in (400, 403), f"Expected 4xx guardrail rejection for {extra}, got {st}"

    # Create real proxy_only sandbox via sidecar
    st_c, created = l4.exec_sidecar("POST", "/v1/sandboxes", {
        "task_id": tid, "engagement_id": tid, "instance_id": inst,
        "image": "mendicant/sandbox:0.2.0a1", "network_mode": "proxy_only", "proxy_port": 18777,
    })
    assert st_c == 200, created
    cid = created["container_id"]
    l4.tracked_task_ids.add(tid)

    insp = l4.inspect_container(cid)
    assert insp["HostConfig"]["Privileged"] is False
    assert "ALL" in (insp["HostConfig"]["CapDrop"] or [])
    assert insp["HostConfig"]["ReadonlyRootfs"] is True
    assert "no-new-privileges:true" in (insp["HostConfig"]["SecurityOpt"] or [])

    # Network created as internal=True for proxy_only
    net_name = created["network_name"]
    net_in = json.loads(l4.docker("network", "inspect", net_name).stdout)[0]
    assert net_in["Internal"] is True

    # Exec as non-root UID 10001
    _, r_uid = l4.sandbox_exec(tid, ["/usr/bin/id", "-u"])
    assert r_uid["exit_code"] == 0 and r_uid["stdout"].strip() == "10001", r_uid

    # Root filesystem read-only; /workspace writable
    _, r_ro = l4.sandbox_exec(tid, ["/usr/bin/touch", "/etc/l4-nope"])
    assert r_ro["exit_code"] != 0, "sandbox root filesystem was writable!"
    r_ws = l4.sandbox_sh(tid, "echo hello-l4 > /workspace/l4.txt && cat /workspace/l4.txt")
    assert r_ws["exit_code"] == 0 and "hello-l4" in r_ws["stdout"]

    # Sidecar refuses cwd outside /workspace and non-argv command strings
    st_cwd, _ = l4.sandbox_exec(tid, ["/bin/ls"], cwd="/etc", expect_200=False)
    assert st_cwd == 403
    st_str, _ = l4.exec_sidecar("POST", f"/v1/sandboxes/{tid}/exec", {"argv": "id"})
    assert st_str == 400

    # Metadata IP unreachable from proxy_only sandbox
    r_meta = l4.sandbox_sh(tid, "python3 -c \"import socket;socket.create_connection(('169.254.169.254',80),timeout=2)\"", timeout_s=15.0)
    assert r_meta["exit_code"] != 0

    # Sandbox attached ONLY to its own task bridge (cannot reach control-net or ingest-net services)
    insp_cont = l4.inspect_container(cid)
    nets = list(insp_cont["NetworkSettings"]["Networks"].keys())
    assert nets == [net_name], nets

    sbm = l4.inspect_container(l4.service_container_id("sandbox-manager"))
    sbm_ip = next(v["IPAddress"] for k, v in sbm["NetworkSettings"]["Networks"].items() if k.endswith("control-net"))
    app = l4.inspect_container(l4.service_container_id("app"))
    app_ingest_ip = next(v["IPAddress"] for k, v in app["NetworkSettings"]["Networks"].items() if k.endswith("ingest-net"))

    r_sbm = l4.sandbox_sh(tid, f"python3 -c \"import socket;socket.create_connection(('{sbm_ip}',8790),timeout=2)\"", timeout_s=15.0)
    assert r_sbm["exit_code"] != 0
    r_ing = l4.sandbox_sh(tid, f"python3 -c \"import socket;socket.create_connection(('{app_ingest_ip}',8787),timeout=2)\"", timeout_s=15.0)
    assert r_ing["exit_code"] != 0

    # Stop keeps container/volume, start restores exec
    st_stop, _ = l4.exec_sidecar("POST", f"/v1/sandboxes/{tid}/stop")
    assert st_stop == 200
    st_exec_stopped, body_stopped = l4.sandbox_exec(tid, ["/usr/bin/id", "-u"], expect_200=False)
    assert st_exec_stopped == 409 and body_stopped["code"] == "sandbox_not_running"
    assert l4.docker("volume", "inspect", created["volume_name"], check=False).returncode == 0

    st_start, _ = l4.exec_sidecar("POST", f"/v1/sandboxes/{tid}/start")
    assert st_start == 200
    _, r_after = l4.sandbox_exec(tid, ["/usr/bin/id", "-u"])
    assert r_after["exit_code"] == 0 and r_after["stdout"].strip() == "10001"

    # Clean delete removes container; volume removal obeys labels
    st_del, dbody = l4.exec_sidecar("DELETE", f"/v1/sandboxes/{tid}?keep_volume=false")
    assert st_del == 200 and dbody["deleted"] is True
    assert l4.docker("inspect", cid, check=False).returncode != 0


def test_02_orphan_reconciliation_on_real_docker(l4: L4Context) -> None:
    inst = _instance_id(l4)
    orphan_tid = "l4orphan00001"
    l4.tracked_task_ids.add(orphan_tid)

    # Create orphan container directly on sidecar for a task_id absent from SQL.
    st, created = l4.exec_sidecar("POST", "/v1/sandboxes", {
        "task_id": orphan_tid, "engagement_id": orphan_tid, "instance_id": inst,
        "image": "mendicant/sandbox:0.2.0a1", "network_mode": "proxy_only",
    })
    assert st == 200, created
    cid = created["container_id"]

    # Foreign instance sandbox must never be touched by reconciliation.
    foreign_tid = "l4foreign0001"
    l4.tracked_task_ids.add(foreign_tid)
    st_f, foreign = l4.exec_sidecar("POST", "/v1/sandboxes", {
        "task_id": foreign_tid, "engagement_id": foreign_tid, "instance_id": "some-other-install-id",
        "image": "mendicant/sandbox:0.2.0a1", "network_mode": "bridge_egress",
    })
    assert st_f == 200
    foreign_cid = foreign["container_id"]

    # Run app's real orchestrator reconcile_once() in an exec'd Python process.
    code = """
import asyncio, json, os
from mendicant.db.base import make_engine, session_factory as make_sf
from mendicant.sandbox.orchestrator import SandboxOrchestrator

async def main():
    eng = make_engine(os.environ["MENDICANT_DATABASE_URL"])
    sf = make_sf(eng)
    orch = SandboxOrchestrator(sf)
    try:
        stats = await orch.reconcile_once()
        print("RECON=" + json.dumps(stats))
    finally:
        await orch.aclose()
        await eng.dispose()

asyncio.run(main())
"""
    out = l4.exec_service("app", ["python", "-c", code], timeout=120.0).stdout
    line = [ln for ln in out.splitlines() if ln.startswith("RECON=")][-1]
    stats = json.loads(line[len("RECON=") :])
    assert stats["removed_terminal_or_unknown"] >= 1, stats

    # Orphan removed; foreign-instance sandbox still present and running.
    assert l4.docker("inspect", cid, check=False).returncode != 0
    fin = l4.inspect_container(foreign_cid)
    assert fin["State"]["Running"] is True

    # Clean foreign sandbox explicitly via sidecar admin path with keep_volume=false (destroy).
    l4.exec_sidecar("DELETE", f"/v1/sandboxes/{foreign_tid}?keep_volume=false")
