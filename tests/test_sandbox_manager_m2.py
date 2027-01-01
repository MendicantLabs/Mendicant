"""M2 sandbox-manager FastAPI route contract tests against FakeDockerBackend."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from mendicant.sandbox.docker_manager import create_sandbox_app
from tests.m2_sandbox_fake import FakeDockerBackend, generate_test_ca_pem

TOKEN = "sandbox-test-token-very-secret-123456"


@pytest.fixture
def fake_backend() -> FakeDockerBackend:
    return FakeDockerBackend()


def make_client(fake: FakeDockerBackend, *, token: str | None = TOKEN, allow=None) -> httpx.AsyncClient:
    app = create_sandbox_app(
        backend=fake,
        allowed_images=allow if allow is not None else ["mendicant/sandbox:0.2.0a1"],
        token=token,
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sandbox", timeout=10.0)


def auth_headers(token: str = TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def payload(task_id: str = "taskA1", mode: str = "proxy_only") -> dict:
    return {
        "task_id": task_id,
        "engagement_id": task_id,
        "instance_id": "inst-test-1",
        "image": "mendicant/sandbox:0.2.0a1",
        "network_mode": mode,
        "proxy_port": 18711,
        "ca_cert_pem": generate_test_ca_pem(),
    }


@pytest.mark.asyncio
async def test_bearer_auth_origin_and_fail_closed(fake_backend):
    async with make_client(fake_backend) as c:
        assert (await c.get("/v1/sandboxes")).status_code == 401
        assert (await c.get("/v1/sandboxes", headers=auth_headers("wrong"))).status_code == 401
        ok = await c.get("/v1/sandboxes", headers=auth_headers())
        assert ok.status_code == 200 and ok.json()["items"] == []
        origin_resp = await c.get(
            "/v1/sandboxes", headers={**auth_headers(), "Origin": "http://evil.example"}
        )
        assert origin_resp.status_code == 403
        assert (await c.get("/healthz")).status_code == 200

    async with make_client(fake_backend, token="") as c2:
        r = await c2.get("/v1/sandboxes", headers=auth_headers())
        assert r.status_code == 503
        assert r.json()["code"] == "sandbox_token_not_configured"


@pytest.mark.asyncio
async def test_create_exec_stop_start_delete_lifecycle(fake_backend):
    async with make_client(fake_backend) as c:
        r = await c.post("/v1/sandboxes", json=payload("tA", "proxy_only"), headers=auth_headers())
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["state"] == "running"
        assert data["network_internal"] is True
        assert data["network_name"].startswith("mend-sb-")
        assert data["proxy_bridge_ip"]
        assert data["scope_enforcement"] == "Network-contained (proxy only)"

        net = fake_backend.networks[data["network_name"]]
        assert net["internal"] is True
        vol_name = data["volume_name"]
        assert fake_backend.volumes[vol_name]["mendicant.managed"] == "true"

        # Re-create is idempotent reuse
        r2 = await c.post("/v1/sandboxes", json=payload("tA", "proxy_only"), headers=auth_headers())
        assert r2.status_code == 200 and r2.json()["reused"] is True
        assert r2.json()["container_id"] == data["container_id"]

        # Exec runs with forced non-root user and workspace cwd
        ex = await c.post(
            "/v1/sandboxes/tA/exec",
            json={"argv": ["nmap", "-sT", "10.0.0.1"], "cwd": "out", "user": "0:0"},
            headers=auth_headers(),
        )
        # 'user' isn't in validate_exec_request's allowed map (silently ignored; server forces 10001)
        assert ex.status_code == 200, ex.text
        body = ex.json()
        assert body["exit_code"] == 0 and "nmap" in body["stdout"]
        call = fake_backend.exec_calls[-1]
        assert call["user"] == "10001:10001"
        assert call["workdir"] == "/workspace/out"

        # Guardrails on exec
        assert (await c.post("/v1/sandboxes/tA/exec", json={"argv": "id"}, headers=auth_headers())).status_code == 400
        bad_cwd = await c.post("/v1/sandboxes/tA/exec", json={"argv": ["ls"], "cwd": "/etc"}, headers=auth_headers())
        assert bad_cwd.status_code == 403

        # Stop prevents exec, start resumes
        assert (await c.post("/v1/sandboxes/tA/stop", json={}, headers=auth_headers())).status_code == 200
        stopped_exec = await c.post("/v1/sandboxes/tA/exec", json={"argv": ["id"]}, headers=auth_headers())
        assert stopped_exec.status_code == 409
        assert stopped_exec.json()["code"] == "sandbox_not_running"
        assert (await c.post("/v1/sandboxes/tA/start", json={}, headers=auth_headers())).status_code == 200

        # Default delete keeps volume, removes container and network
        d = await c.delete("/v1/sandboxes/tA", headers=auth_headers())
        assert d.status_code == 200
        assert d.json()["deleted"] is True and d.json()["volume_removed"] is False
        assert fake_backend.containers == {}
        assert vol_name in fake_backend.volumes
        assert data["network_name"] not in fake_backend.networks

        # Re-create and delete with keep_volume=false removes labeled volume
        await c.post("/v1/sandboxes", json=payload("tA"), headers=auth_headers())
        d2 = await c.delete("/v1/sandboxes/tA?keep_volume=false", headers=auth_headers())
        assert d2.json()["volume_removed"] is True
        assert vol_name not in fake_backend.volumes

        # Unlabeled volume is NEVER deleted even with keep_volume=false
        await c.post("/v1/sandboxes", json=payload("tB"), headers=auth_headers())
        fake_backend.volumes["mendicant-ws-tB"]["mendicant.managed"] = "false"
        d3 = await c.delete("/v1/sandboxes/tB?keep_volume=false", headers=auth_headers())
        assert d3.json()["volume_removed"] is False
        assert d3.json()["volume_skipped_unlabeled"] is True
        assert "mendicant-ws-tB" in fake_backend.volumes


@pytest.mark.asyncio
async def test_bridge_egress_cap_net_raw_and_guardrail_rejections(fake_backend):
    async with make_client(fake_backend) as c:
        r = await c.post("/v1/sandboxes", json=payload("tBridge", "bridge_egress"), headers=auth_headers())
        assert r.status_code == 200, r.text
        assert r.json()["network_internal"] is False
        assert r.json()["scope_enforcement"] == "Policy gate (bash can bypass network scope)"
        cid = r.json()["container_id"]
        spec = fake_backend.containers[cid]["spec"]
        assert spec["cap_add"] == ["NET_RAW"]

        bad_img = await c.post("/v1/sandboxes", json=payload("tImg") | {"image": "ubuntu:latest"}, headers=auth_headers())
        assert bad_img.status_code == 403
        priv = await c.post("/v1/sandboxes", json=payload("tPriv") | {"privileged": True}, headers=auth_headers())
        assert priv.status_code == 403
        assert "tPriv" not in [s.get("task_id") for s in fake_backend.find_containers()]


@pytest.mark.asyncio
async def test_concurrent_exec_cancellation_via_sidecar(fake_backend):
    started = asyncio.Event()

    def blocking_exec(*, call, cancel_event):
        started_loop.call_soon_threadsafe(started.set)
        for _ in range(500):
            if cancel_event.is_set():
                return {
                    "exec_id": "e",
                    "exit_code": 137,
                    "stdout": "",
                    "stderr": "",
                    "duration_ms": 30.0,
                    "truncated": False,
                    "timed_out": False,
                    "cancelled": True,
                }
            import time as _t

            _t.sleep(0.01)
        return {"exit_code": 0, "stdout": "finished", "stderr": "", "duration_ms": 100, "truncated": False, "timed_out": False, "cancelled": False}

    started_loop = asyncio.get_running_loop()
    fake_backend.exec_behavior = blocking_exec

    app = create_sandbox_app(
        backend=fake_backend,
        allowed_images=["mendicant/sandbox:0.2.0a1"],
        token=TOKEN,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sandbox", timeout=10.0) as c,         httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sandbox", timeout=10.0) as c2:
        r = await c.post("/v1/sandboxes", json=payload("tCancel"), headers=auth_headers())
        assert r.status_code == 200, r.text

        exec_task = asyncio.create_task(
            c.post(
                "/v1/sandboxes/tCancel/exec",
                json={"argv": ["/bin/sh", "-c", "sleep 30"], "exec_request_id": "cancelme001"},
                headers=auth_headers(),
            )
        )
        await asyncio.wait_for(started.wait(), timeout=5.0)
        cr = await c2.post(
            "/v1/sandboxes/tCancel/exec/cancelme001/cancel",
            json={},
            headers=auth_headers(),
        )
        assert cr.status_code == 200 and cr.json()["cancelled"] is True

        done = await asyncio.wait_for(exec_task, timeout=5.0)
        assert done.status_code == 200, done.text
        assert done.json()["cancelled"] is True


@pytest.mark.asyncio
async def test_list_label_filtering_and_binary_probe(fake_backend):
    async with make_client(fake_backend) as c:
        await c.post("/v1/sandboxes", json=payload("inst1task"), headers=auth_headers())
        lst = await c.get("/v1/sandboxes", params={"instance_id": "inst-test-1"}, headers=auth_headers())
        assert lst.status_code == 200 and lst.json()["total"] == 1
        lst_other = await c.get("/v1/sandboxes", params={"instance_id": "other-instance"}, headers=auth_headers())
        assert lst_other.json()["total"] == 0

        good = await c.get("/v1/images/mendicant/sandbox:0.2.0a1/binaries", params={"tools": "nmap,curl,nonexistent"}, headers=auth_headers())
        assert good.status_code == 200
        assert good.json()["binaries"] == {"nmap": True, "curl": True, "nonexistent": False}

        bad = await c.get("/v1/images/evil/image:1/binaries", params={"tools": "sh"}, headers=auth_headers())
        assert bad.status_code == 403


@pytest.mark.asyncio
async def test_create_container_exits_on_start_returns_503_with_log_tail(fake_backend):
    fake_backend.exit_on_start = True
    async with make_client(fake_backend) as c:
        r = await c.post("/v1/sandboxes", json=payload("tExitStart"), headers=auth_headers())
        assert r.status_code == 503, r.text
        body = r.json()
        assert body["code"] == "sandbox_exited_on_start"
        assert "Operation not permitted" in body["detail"]
        assert "log" in body["detail"].lower() or "logs tail" in body["detail"].lower()


@pytest.mark.asyncio
async def test_exec_on_stopped_container_409_includes_log_tail_and_ca_env_on_exec(fake_backend):
    async with make_client(fake_backend) as c:
        r = await c.post("/v1/sandboxes", json=payload("tCaEnv"), headers=auth_headers())
        assert r.status_code == 200
        assert fake_backend.exec_calls == []  # readiness probes are not agent exec calls

        ex = await c.post("/v1/sandboxes/tCaEnv/exec", json={"argv": ["/usr/bin/id", "-u"]}, headers=auth_headers())
        assert ex.status_code == 200
        call = fake_backend.exec_calls[-1]
        assert call["env"]["SSL_CERT_FILE"] == "/tmp/mendicant-ca/ca-certificates.crt"
        assert call["env"]["CURL_CA_BUNDLE"] == "/tmp/mendicant-ca/ca-certificates.crt"
        assert call["user"] == "10001:10001"

        # Override via caller env still allowed
        ex2 = await c.post(
            "/v1/sandboxes/tCaEnv/exec",
            json={"argv": ["/usr/bin/id", "-u"], "env": {"SSL_CERT_FILE": "/workspace/custom.pem"}},
            headers=auth_headers(),
        )
        assert ex2.status_code == 200
        assert fake_backend.exec_calls[-1]["env"]["SSL_CERT_FILE"] == "/workspace/custom.pem"

        # Find container and simulate exit + logs
        info = next(iter(fake_backend.containers.values()))
        info["status"] = "exited"
        fake_backend.logs_by_container[info["id"]] = "sandbox-init: simulated crash reason line"
        r409 = await c.post("/v1/sandboxes/tCaEnv/exec", json={"argv": ["/usr/bin/id"]}, headers=auth_headers())
        assert r409.status_code == 409
        b409 = r409.json()
        assert b409["code"] == "sandbox_not_running"
        assert "simulated crash reason line" in b409["detail"]


@pytest.mark.asyncio
async def test_foreign_existing_volume_rejected_before_container_create(fake_backend):
    from mendicant.sandbox.policy import names_for_task

    _, _, vol_name = names_for_task("tForeignVol")
    fake_backend.volumes[vol_name] = {}  # unlabeled pre-existing volume
    async with make_client(fake_backend) as c:
        r = await c.post("/v1/sandboxes", json=payload("tForeignVol"), headers=auth_headers())
        assert r.status_code == 403
        assert r.json()["code"] == "foreign_volume_collision"
        assert fake_backend.containers == {}


@pytest.mark.asyncio
async def test_unhandled_exception_returns_json_500_not_connection_drop(fake_backend):
    def boom(*args, **kwargs):
        raise RuntimeError("docker daemon socket exploded")

    async with make_client(fake_backend) as c:
        r = await c.post("/v1/sandboxes", json=payload("tBoom500"), headers=auth_headers())
        assert r.status_code == 200
        # Patch find_containers to raise during list (outside create lock catch)
        fake_backend.find_containers = boom
        app = c._transport.app
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://sandbox",
        ) as raw_c:
            r2 = await raw_c.get("/v1/sandboxes", headers=auth_headers())
            assert r2.status_code == 500
            data = r2.json()
            assert data["code"] == "internal_error"
            assert "docker daemon socket exploded" in data["detail"]
