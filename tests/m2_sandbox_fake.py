"""In-memory fakes for M2 sandbox/proxy tests (no Docker daemon required)."""

from __future__ import annotations

import base64
import inspect
from typing import Any, Callable

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from datetime import datetime, timedelta, timezone

from mendicant.sandbox.policy import CA_READY_MARKER, SandboxPolicyError


def generate_test_ca_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Mendicant Test CA")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


class FakeDockerBackend:
    """Implements the DockerBackend method surface used by docker_manager.py."""

    def __init__(self) -> None:
        self.networks: dict[str, dict[str, Any]] = {}
        self.volumes: dict[str, dict[str, str]] = {}
        self.containers: dict[str, dict[str, Any]] = {}
        self.exec_calls: list[dict[str, Any]] = []
        self.binaries: set[str] = {"nmap", "curl", "python3", "sh", "ffuf"}
        self.exec_behavior: Callable[..., dict[str, Any]] | None = None
        self.exit_on_start: bool = False
        self.logs_by_container: dict[str, str] = {}
        self._counter = 0
        self._ip_counter = 10
        self._proxy_ip_map: dict[str, str] = {}
        self.proxy_container = {
            "id": "proxycontainer0001",
            "name": "proj-proxy-1",
            "labels": {"com.docker.compose.service": "proxy"},
        }

    def _new_id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}{self._counter:056d}"[:64]

    def _next_ip(self) -> str:
        self._ip_counter += 1
        return f"172.30.10.{self._ip_counter}"

    def ping(self) -> bool:
        return True

    def inspect_container(self, ref: str) -> dict[str, Any] | None:
        if ref in (self.proxy_container["id"], self.proxy_container["name"]):
            return self.find_proxy_container()
        for info in self.containers.values():
            if info["id"] == ref or info["short_id"] == ref or info["name"] == ref:
                return self._summary(info)
        return None

    def _summary(self, rec: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": rec["id"],
            "short_id": rec["short_id"],
            "name": rec["name"],
            "status": rec["status"],
            "running": rec["status"] == "running",
            "labels": dict(rec["labels"]),
            "networks": {k: dict(v) for k, v in rec["networks"].items()},
            "image": rec["image"],
            "image_digest": rec.get("image_digest") or "sha256:" + "ab" * 32,
        }

    def find_containers(self, *, task_id: str | None = None, instance_id: str | None = None, label_filters: dict | None = None):
        out = []
        for rec in self.containers.values():
            labels = rec["labels"]
            if labels.get("mendicant.managed") != "true":
                continue
            if task_id is not None and labels.get("mendicant.task_id") != task_id:
                continue
            if instance_id is not None and labels.get("mendicant.instance") != instance_id:
                continue
            if label_filters and any(labels.get(k) != v for k, v in label_filters.items()):
                continue
            out.append(self._summary(rec))
        return out

    def create_network(self, name: str, labels: dict[str, str], internal: bool) -> dict[str, Any]:
        existing = self.networks.get(name)
        if existing is not None:
            if existing["labels"].get("mendicant.managed") != "true":
                raise SandboxPolicyError(403, "foreign_network_collision", "unmanaged network")
            if existing["internal"] != bool(internal):
                if any(existing["containers"]):
                    raise SandboxPolicyError(409, "network_mode_conflict", "network attached and mode differs")
                existing["internal"] = bool(internal)
            return self.network_info(name)
        self.networks[name] = {
            "name": name,
            "internal": bool(internal),
            "labels": dict(labels),
            "containers": set(),
            "subnets": ["172.30.10.0/24"],
        }
        return self.network_info(name)

    def network_info(self, name: str) -> dict[str, Any]:
        net = self.networks.get(name)
        if net is None:
            return {}
        # Proxy is attached to task networks but counted in network endpoints; reflect set size.
        return {
            "name": net["name"],
            "internal": net["internal"],
            "labels": dict(net["labels"]),
            "subnets": list(net["subnets"]),
            "container_count": len(net["containers"]),
        }

    def connect_container(self, network_name: str, container_ref: str, aliases=None) -> None:
        net = self.networks[network_name]
        for rec in self.containers.values():
            if rec["id"] == container_ref or rec["name"] == container_ref:
                net["containers"].add(rec["id"])
                if network_name not in rec["networks"]:
                    rec["networks"][network_name] = {"ip": self._next_ip(), "mac": ""}
                return
        # Non-container (proxy string id) registered as pseudo endpoint
        net["containers"].add(container_ref)

    def disconnect_container(self, network_name: str, container_ref: str) -> None:
        net = self.networks.get(network_name)
        if not net:
            return
        for rec in self.containers.values():
            if rec["id"] == container_ref or rec["name"] == container_ref:
                net["containers"].discard(rec["id"])
                rec["networks"].pop(network_name, None)
                return
        net["containers"].discard(container_ref)

    def remove_network(self, name: str) -> None:
        net = self.networks.get(name)
        if net is not None and net["labels"].get("mendicant.managed") == "true":
            self.networks.pop(name, None)

    def ensure_volume(self, name: str, labels: dict[str, str]) -> str:
        existing = self.volumes.get(name)
        if existing is not None and existing.get("mendicant.managed") != "true":
            raise SandboxPolicyError(403, "foreign_volume_collision", "unmanaged volume")
        self.volumes[name] = dict(labels)
        return name

    def volume_labels(self, name: str) -> dict[str, str] | None:
        v = self.volumes.get(name)
        return dict(v) if v is not None else None

    def remove_volume(self, name: str) -> None:
        self.volumes.pop(name, None)

    def create_container(self, cspec: dict[str, Any]) -> str:
        cid = self._new_id("c")
        nets = {cspec["network"]: {"ip": self._next_ip(), "mac": ""}} if cspec.get("network") else {}
        self.containers[cid] = {
            "id": cid,
            "short_id": cid[:12],
            "name": cspec["name"],
            "status": "created",
            "labels": dict(cspec.get("labels") or {}),
            "networks": nets,
            "image": cspec["image"],
            "spec": cspec,
        }
        if cspec.get("network") in self.networks:
            self.networks[cspec["network"]]["containers"].add(cid)
        # Simulate Docker daemon creating named volumes from Mounts with labels.
        for m in cspec.get("mounts") or []:
            if m.get("Type") == "volume" and m.get("Source") not in self.volumes:
                self.volumes[m["Source"]] = dict((m.get("VolumeOptions") or {}).get("Labels") or {})
        return cid

    def start_container(self, ref: str) -> None:
        info = self._rec(ref)
        if self.exit_on_start:
            info["status"] = "exited"
            self.logs_by_container[info["id"]] = "sandbox-init: gosu: setgroups: Operation not permitted (simulated)"
        else:
            info["status"] = "running"

    def container_logs_tail(self, ref: str, tail: int = 30) -> str:
        rec = self._rec(ref)
        return self.logs_by_container.get(rec["id"], "simulated container log line")

    def stop_container(self, ref: str, timeout: int = 10) -> None:
        info = self._rec(ref)
        info["status"] = "exited"

    def remove_container(self, ref: str) -> None:
        rec = self._rec(ref)
        cid = rec["id"]
        for net in self.networks.values():
            net["containers"].discard(cid)
        self.containers.pop(cid, None)

    def _rec(self, ref: str) -> dict[str, Any]:
        for rec in self.containers.values():
            if ref in (rec["id"], rec["short_id"], rec["name"]):
                return rec
        raise KeyError(f"no container {ref}")

    def container_exists_by_name(self, name: str):
        for rec in self.containers.values():
            if rec["name"] == name.lstrip("/"):
                if rec["labels"].get("mendicant.managed") != "true":
                    raise SandboxPolicyError(409, "unmanaged_container_name_collision", "unmanaged collision")
                return self._summary(rec)
        return None

    def find_proxy_container(self, configured_name: str | None = None):
        nets = {}
        for name, net in self.networks.items():
            if self.proxy_container["id"] in net["containers"]:
                if name not in self._proxy_ip_map:
                    self._proxy_ip_map[name] = self._next_ip()
                nets[name] = {"ip": self._proxy_ip_map[name], "mac": ""}
        return {
            "id": self.proxy_container["id"],
            "short_id": self.proxy_container["id"][:12],
            "name": self.proxy_container["name"],
            "status": "running",
            "running": True,
            "labels": dict(self.proxy_container["labels"]),
            "networks": nets,
            "image": "mendicant/proxy:0.2.0a1",
        }

    def exec_run_streaming(self, container_id: str, argv: list[str], *, user="10001:10001", workdir="/workspace", env=None, timeout_s=120.0, max_output_bytes=4*1024*1024, cancel_event=None):
        rec = self._rec(container_id)
        if CA_READY_MARKER in " ".join(argv):
            return {
                "exec_id": "readyprobe",
                "exit_code": 0,
                "stdout": "",
                "stderr": "",
                "duration_ms": 1.0,
                "truncated": False,
                "timed_out": False,
                "cancelled": False,
            }
        call = {
            "container_id": container_id,
            "task_id": rec["labels"].get("mendicant.task_id"),
            "argv": list(argv),
            "user": user,
            "workdir": workdir,
            "env": dict(env or {}),
            "timeout_s": timeout_s,
            "max_output_bytes": max_output_bytes,
        }
        self.exec_calls.append(call)
        if self.exec_behavior is not None:
            res = self.exec_behavior(call=call, cancel_event=cancel_event)
        else:
            res = None
        if res is None:
            if len(argv) >= 5 and argv[0] == "/bin/sh" and argv[1] == "-c" and "command -v" in argv[2]:
                binary = argv[-1]
                code = 0 if binary in self.binaries else 1
            else:
                code = 0
            res = {
                "exec_id": "e" + str(len(self.exec_calls)),
                "exit_code": code,
                "stdout": f"ran:{' '.join(argv)}" if code == 0 else "",
                "stderr": "" if code == 0 else "not found",
                "duration_ms": 5.0,
                "truncated": False,
                "timed_out": False,
                "cancelled": False,
            }
        return res

    def list_binaries_in_image(self, image: str, binaries: list[str]) -> list[str]:
        return sorted(b for b in binaries if b in self.binaries)


class FakeProxyControlClient:
    def __init__(self, ca_pem: str | None = None) -> None:
        self.ca_pem = ca_pem or generate_test_ca_pem()
        self.listeners: dict[str, dict[str, Any]] = {}
        self.register_calls: list[dict[str, Any]] = []
        self.deleted_listeners: list[str] = []
        self.fail_register = False
        self.fail_ca = False
        self.attribution_anomalies = 0
        self.dropped_flows = 0
        self.http_calls: list[dict[str, Any]] = []
        self.http_behavior: Callable[..., Any] | None = None

    async def execute_http(self, task_id: str, payload: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
        call = {"task_id": task_id, "payload": dict(payload), "timeout_s": timeout_s}
        self.http_calls.append(call)
        if self.http_behavior is not None:
            result = self.http_behavior(call=call)
            return await result if inspect.isawaitable(result) else result
        return {
            "status_code": 200,
            "reason": "OK",
            "headers": {},
            "body_b64": base64.b64encode(b"fixture-ok").decode("ascii"),
            "truncated": False,
            "duration_ms": 1.0,
            "listener": dict(self.listeners.get(task_id) or {}),
        }

    async def list_listeners(self) -> list[dict[str, Any]]:
        return list(self.listeners.values())

    async def register_listener(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.register_calls.append(dict(payload))
        if self.fail_register:
            raise RuntimeError("proxy control down")
        item = dict(payload)
        item["stats"] = {"allowed": 0, "blocked": 0}
        item["running"] = True
        self.listeners[payload["task_id"]] = item
        return item

    async def update_listener(self, task_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await self.register_listener(dict(payload, task_id=task_id))

    async def delete_listener(self, task_id: str) -> dict[str, Any]:
        self.deleted_listeners.append(task_id)
        existed = task_id in self.listeners
        self.listeners.pop(task_id, None)
        return {"task_id": task_id, "removed": existed}

    async def get_ca_cert_pem(self) -> str:
        if self.fail_ca:
            raise RuntimeError("ca fetch failed")
        return self.ca_pem

    async def get_status(self) -> dict[str, Any]:
        return {
            "ok": True,
            "listeners": len(self.listeners),
            "attribution_anomalies": self.attribution_anomalies,
            "spool": {"dropped_flows": self.dropped_flows, "spool_files": 0},
        }

    async def aclose(self) -> None:
        pass
