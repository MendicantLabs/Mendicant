"""L4-05: real sandbox image inventory, capabilities, readiness, and schema filtering."""

from __future__ import annotations

import json
import shlex

from l4_harness import L4Context, REPO

_RAW_TOOLS = {"fping", "masscan", "nmap"}


def test_l4_05a_real_image_inventory_and_network_capabilities(l4: L4Context) -> None:
    manifest = json.loads(
        (REPO / "mendicant" / "armory" / "image_manifests" / "mendicant-sandbox-0.2.0a1.json").read_text()
    )
    executables = sorted({
        str(name)
        for entry in manifest["tools"].values()
        for name in entry["executables"]
    } | {"sh"})
    assert {"censys", "asnmap", "fping"} <= set(executables)

    for network_mode in ("bridge_egress", "proxy_only"):
        task = l4.create_task(
            f"L4 M6 image contract {network_mode}",
            network_mode=network_mode,
            scope={"allowed_networks": ["127.0.0.1/32"], "allowed_ports": [80]},
        )
        tid = task["id"]
        info = l4.ensure_sandbox(tid)
        container = l4.inspect_container(info["container_id"])
        assert container["HostConfig"]["ReadonlyRootfs"] is True
        cap_add = container["HostConfig"].get("CapAdd") or []
        if network_mode == "bridge_egress":
            assert "NET_RAW" in cap_add
        else:
            assert "NET_RAW" not in cap_add

        check_bins = "; ".join(f"command -v {shlex.quote(name)} >/dev/null" for name in executables)
        bins = l4.sandbox_sh(tid, f"set -eu; {check_bins}", timeout_s=60.0)
        assert bins["exit_code"] == 0, (network_mode, executables, bins)

        uid = l4.sandbox_sh(tid, "id -u")["stdout"].strip()
        assert uid == "10001"
        ro = l4.sandbox_sh(tid, "touch /etc/l4-m6-readonly", expect_200=True)
        assert ro["exit_code"] != 0, "sandbox root filesystem must be read-only"
        rw = l4.sandbox_sh(tid, "printf m6 > /workspace/l4-m6-write && test \"$(cat /workspace/l4-m6-write)\" = m6")
        assert rw["exit_code"] == 0, "/workspace must be writable"

        censys_version = l4.sandbox_sh(
            tid,
            "/opt/mendicant-censys/bin/python -c \"import importlib.metadata as m; print(m.version('censys'))\"",
        )
        assert censys_version["exit_code"] == 0 and censys_version["stdout"].strip() == "2.3.0"

        # Open a raw socket only, without sending any packet or contacting a target.
        raw = l4.sandbox_sh(
            tid,
            "python3 -c \"import socket; s=socket.socket(socket.AF_INET,socket.SOCK_RAW,socket.IPPROTO_ICMP); s.close()\"",
            expect_200=True,
        )
        if network_mode == "bridge_egress":
            assert raw["exit_code"] == 0, ("bridge NET_RAW missing", raw)
        else:
            assert raw["exit_code"] != 0, ("proxy_only unexpectedly has NET_RAW", raw)


def test_l4_05b_live_readiness_and_agent_schema_filtering(l4: L4Context) -> None:
    script = """
import asyncio, json, os
from mendicant.db.base import make_engine, session_factory as make_sf
from mendicant.sandbox.orchestrator import SandboxOrchestrator
from mendicant.tools.runtime import RealToolRuntime

async def main():
    eng = make_engine(os.environ['MENDICANT_DATABASE_URL'])
    sf = make_sf(eng)
    orch = SandboxOrchestrator(sf)
    runtime = RealToolRuntime(sf, sandbox_router=orch)
    try:
        report = await runtime.readiness.inspect(TASK_ID, provision=True, live=True)
        defs = await runtime.list_tool_defs(engagement_id=TASK_ID)
        payload = {
            'ready': report['ready'],
            'image': report['image'],
            'network_mode': report['network_mode'],
            'available_tools': report['available_tools'],
            'tools': report['tools'],
            'schema_names': [d.name for d in defs],
        }
        print('M6_SCHEMA=' + json.dumps(payload))
    finally:
        await orch.aclose()
        await eng.dispose()

asyncio.run(main())
"""

    for network_mode in ("bridge_egress", "proxy_only"):
        task = l4.create_task(
            f"L4 M6 schema filter {network_mode}",
            network_mode=network_mode,
            scope={"allowed_networks": ["127.0.0.1/32"], "allowed_ports": [80]},
        )
        tid = task["id"]
        # Explicit readiness endpoint and the schema check both use task-bound sandboxes only.
        response = l4.api("POST", f"/api/tasks/{tid}/execution/readiness", json_body={}, timeout=240.0)
        assert response.status_code == 200, response.text
        api_report = response.json()
        assert api_report["task_id"] == tid and api_report["network_mode"] == network_mode
        assert api_report["executor_type"] == "task_sandbox"

        code = script.replace("TASK_ID", repr(tid))
        out = l4.exec_service("app", ["python", "-c", code], timeout=240.0).stdout
        line = [line for line in out.splitlines() if line.startswith("M6_SCHEMA=")][-1]
        payload = json.loads(line[len("M6_SCHEMA="):])

        tools = payload["tools"]
        ready_armory = {
            name for name, info in tools.items()
            if name not in {"bash", "http_request"} and info.get("ready") is True
        }
        schema_armory = {
            name[len("armory__"):] for name in payload["schema_names"]
            if name.startswith("armory__")
        }
        assert schema_armory <= ready_armory, (network_mode, schema_armory - ready_armory)
        assert "bash" in payload["schema_names"] and payload["tools"]["bash"]["ready"] is True
        assert payload["ready"] is True

        if network_mode == "bridge_egress":
            assert _RAW_TOOLS <= ready_armory
        else:
            assert not (_RAW_TOOLS & ready_armory)
            assert not (_RAW_TOOLS & schema_armory)

        # No Censys credentials are injected by this fixture: binary presence is not schema readiness.
        assert "censys-cli" not in ready_armory
        assert "armory__censys-cli" not in payload["schema_names"]
        assert payload["tools"]["censys-cli"]["reason"] == "credentials_not_configured"

        # Reports must not contain any Compose secret environment values.
        serialized = json.dumps({"runtime_payload": payload, "http_api_report": api_report})
        for key, value in l4.env.items():
            if any(part in key for part in ("TOKEN", "SECRET", "PASSWORD")) and value:
                assert value not in serialized, f"secret value leaked through readiness: {key}"
