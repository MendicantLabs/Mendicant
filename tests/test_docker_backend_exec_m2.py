"""Unit tests for DockerBackend real-SDK kwargs and exec streaming (mocked API client, no daemon)."""

from __future__ import annotations

import threading
import time

from mendicant.sandbox.backend import DockerBackend
from mendicant.sandbox.policy import CONTAINER_USER, build_container_spec, validate_create_request


class _FakeErrors:
    NotFound = type("NotFound", (Exception,), {})
    APIError = type("APIError", (Exception,), {})


class _FakeAPI:
    def __init__(self) -> None:
        self.exec_start_calls: list[dict] = []
        self.exec_create_calls: list[dict] = []
        self.exit_code: int | None = None
        self.kill_exec_id: str | None = None
        self._pid = 4242

    def exec_create(self, container_id, argv, **kwargs):
        rec = {"container_id": container_id, "argv": argv, **kwargs}
        self.exec_create_calls.append(rec)
        if any("kill -9" in str(tok) for tok in argv):
            eid = "kill-exec-1"
            self.kill_exec_id = eid
        else:
            eid = "main-exec-1"
        return {"Id": eid}

    def exec_start(self, exec_id, stream=False, detach=False, demux=False):
        self.exec_start_calls.append({"exec_id": exec_id, "stream": stream, "detach": detach, "demux": demux})
        if exec_id == self.kill_exec_id:
            self.exit_code = 137
            return None
        assert stream is True and detach is False and demux is True

        def _gen():
            yield (b"10001\n", None)
            self.exit_code = 0

        return _gen()

    def exec_inspect(self, exec_id):
        return {"Pid": self._pid if exec_id == "main-exec-1" else 0, "ExitCode": self.exit_code}


class _FakeContainers:
    def __init__(self) -> None:
        self.create_kwargs: dict | None = None

    def create(self, **kwargs):
        self.create_kwargs = kwargs
        return type("C", (), {"id": "deadbeef1234"})()

    def get(self, ref):
        class _Logs:
            def logs(self, tail=30):
                return b"line1\nline2\nentrypoint failure detail\n"
        return _Logs()


def _backend_with_fake(api: _FakeAPI) -> tuple[DockerBackend, _FakeContainers]:
    b = DockerBackend.__new__(DockerBackend)
    b._docker_errors = _FakeErrors
    cs = _FakeContainers()
    b.client = type("Client", (), {"api": api, "containers": cs})()
    return b, cs


def test_backend_exec_streaming_single_exec_start_and_output():
    api = _FakeAPI()
    b, _ = _backend_with_fake(api)
    res = b.exec_run_streaming("c1", ["/usr/bin/id", "-u"], timeout_s=5.0)
    assert res["exit_code"] == 0 and res["stdout"] == "10001\n"
    main_starts = [c for c in api.exec_start_calls if c["exec_id"] == "main-exec-1"]
    assert len(main_starts) == 1, f"exec_start must be called exactly once on main exec, got {api.exec_start_calls}"


def test_backend_exec_cancel_kills_as_10001_not_root():
    api = _FakeAPI()
    # Never finish main exec naturally so cancel triggers _kill_exec.
    def _blocking_start(exec_id, stream=False, detach=False, demux=False):
        api.exec_start_calls.append({"exec_id": exec_id, "stream": stream, "detach": detach, "demux": demux})
        if exec_id == api.kill_exec_id:
            api.exit_code = 137
            return None
        def _gen():
            time.sleep(0.3)
            yield (b"", b"")
        return _gen()

    api.exec_start = _blocking_start
    b, _ = _backend_with_fake(api)
    ev = threading.Event()
    threading.Timer(0.15, ev.set).start()
    res = b.exec_run_streaming("c1", ["/bin/sh", "-c", "sleep 30"], timeout_s=10.0, cancel_event=ev)
    assert res["cancelled"] is True
    kill_creates = [c for c in api.exec_create_calls if any("kill -9" in str(t) for t in c["argv"])]
    assert kill_creates and all(c["user"] == CONTAINER_USER for c in kill_creates), kill_creates


def test_backend_create_container_kwargs_accepted_by_real_docker_sdk():
    spec = validate_create_request(
        {
            "task_id": "sdkargs01",
            "engagement_id": "sdkargs01",
            "instance_id": "inst1",
            "image": "mendicant/sandbox:0.2.0a1",
            "network_mode": "proxy_only",
            "proxy_port": 18701,
            "ca_cert_pem": "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n",
        },
        ["mendicant/sandbox:0.2.0a1"],
    )
    cspec = build_container_spec(spec, network_name="mend-sb-sdkargs01", volume_name="mendicant-ws-sdkargs01", proxy_bridge_ip="172.30.1.2")
    b, cs = _backend_with_fake(_FakeAPI())
    cid = b.create_container(cspec)
    assert cid == "deadbeef1234" and cs.create_kwargs["mounts"] == cspec["mounts"]
    assert "volumes" not in cs.create_kwargs and cs.create_kwargs["user"] == CONTAINER_USER

    # Also exercise real docker SDK create_container conversion when the real SDK
    # package is installed (the repo's own ./docker directory is a namespace package
    # when docker SDK is absent, so guard on importing docker.models.containers).
    try:
        import docker as docker_sdk
        from docker.models.containers import _create_container_args
    except ImportError:
        docker_sdk = None
    if docker_sdk is not None:

        converted = _create_container_args(dict(cspec, version="1.41"))
        assert converted["host_config"]["Mounts"] == cspec["mounts"]
        api = docker_sdk.APIClient(base_url="unix://var/run/docker.sock", version="1.41")
        captured: dict = {}
        api.create_container_from_config = lambda config, name=None, platform=None: captured.update(config=config) or {"Id": "x" * 64}
        try:
            api.create_container(**converted)
            assert captured["config"]["HostConfig"]["Mounts"][0]["Target"] == "/workspace"
            assert captured["config"]["User"] == "10001:10001"
        finally:
            api.close()
