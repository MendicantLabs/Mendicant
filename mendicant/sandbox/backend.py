"""Docker SDK adapter for the sandbox-manager sidecar (PRD 11.3).

Only this module and ``docker_manager`` touch Docker. All methods are
synchronous; the FastAPI layer runs them via ``asyncio.to_thread``.
``policy.py`` stays pure stdlib so guardrail logic is testable anywhere.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from mendicant.sandbox.policy import (
    CONTAINER_USER,
    LABEL_INSTANCE,
    LABEL_MANAGED,
    SandboxPolicyError,
    cap_output,
)


class DockerBackend:
    """Thin wrapper over ``docker.DockerClient`` with normalized return shapes."""

    def __init__(self, base_url: str | None = None, timeout: float = 60.0) -> None:
        import docker  # imported lazily; never required in the app image

        self._docker_errors = __import__("docker.errors", fromlist=["errors"])
        if base_url:
            self.client = docker.DockerClient(base_url=base_url, timeout=timeout)
        else:
            self.client = docker.from_env(timeout=timeout)

    def ping(self) -> bool:
        try:
            return bool(self.client.ping())
        except Exception:
            return False

    # -- normalization helpers -------------------------------------------------
    def _summarize_container(self, c: Any) -> dict[str, Any]:
        c.reload()
        attrs = c.attrs or {}
        networks = {}
        for net_name, net_cfg in ((attrs.get("NetworkSettings") or {}).get("Networks") or {}).items():
            networks[net_name] = {"ip": net_cfg.get("IPAddress") or "", "mac": net_cfg.get("MacAddress") or ""}
        return {
            "id": c.id,
            "short_id": c.short_id,
            "name": (c.name or "").lstrip("/"),
            "status": c.status,
            "running": c.status == "running",
            "labels": dict(c.labels or {}),
            "networks": networks,
            "image": attrs.get("Config", {}).get("Image", ""),
            "image_digest": attrs.get("Image") or None,
        }

    def inspect_container(self, ref: str) -> dict[str, Any] | None:
        try:
            return self._summarize_container(self.client.containers.get(ref))
        except self._docker_errors.NotFound:
            return None

    def container_logs_tail(self, ref: str, tail: int = 30) -> str:
        try:
            raw = self.client.containers.get(ref).logs(tail=max(1, int(tail)))
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        except Exception as exc:
            return f"<container logs unavailable: {type(exc).__name__}>"
        return text[-4000:]

    def find_containers(
        self,
        *,
        task_id: str | None = None,
        instance_id: str | None = None,
        label_filters: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        wanted = {LABEL_MANAGED: "true"}
        if task_id:
            wanted["mendicant.task_id"] = task_id
        if instance_id:
            wanted[LABEL_INSTANCE] = instance_id
        if label_filters:
            wanted.update(label_filters)
        docker_filter = {"label": [f"{k}={v}" for k, v in wanted.items()]}
        out: list[dict[str, Any]] = []
        for c in self.client.containers.list(all=True, filters=docker_filter):
            info = self._summarize_container(c)
            if all(info["labels"].get(k) == v for k, v in wanted.items()):
                out.append(info)
        return out

    # -- networks --------------------------------------------------------------
    def create_network(self, name: str, labels: dict[str, str], internal: bool) -> dict[str, Any]:
        for net in self.client.networks.list(names=[name]):
            if net.name != name:
                continue
            net.reload()
            existing_labels = net.attrs.get("Labels") or {}
            if existing_labels.get(LABEL_MANAGED) != "true":
                raise SandboxPolicyError(403, "foreign_network_collision", f"Network {name} exists and is not Mendicant-managed")
            if bool(net.attrs.get("Internal")) != bool(internal):
                # Network mode changed between runs: recreate with correct isolation
                # only if no sandbox endpoints remain attached.
                attached = net.attrs.get("Containers") or {}
                if attached:
                    raise SandboxPolicyError(409, "network_mode_conflict", f"Existing network {name} is attached and has a different internal flag")
                net.remove()
                break
            return self.network_info(name)
        options = {
            "com.docker.network.bridge.enable_icc": "true",
            "com.docker.network.bridge.enable_ip_masquerade": "false" if internal else "true",
        }
        net = self.client.networks.create(
            name,
            driver="bridge",
            internal=bool(internal),
            labels=labels,
            options=options,
            attachable=False,
            check_duplicate=True,
        )
        return self.network_info(name)

    def network_info(self, name: str) -> dict[str, Any]:
        try:
            net = self.client.networks.get(name)
            net.reload()
        except self._docker_errors.NotFound:
            return {}
        attrs = net.attrs or {}
        ipam = attrs.get("IPAM") or {}
        subnets = [cfg.get("Subnet") for cfg in (ipam.get("Config") or []) if cfg.get("Subnet")]
        return {
            "name": net.name,
            "id": net.id,
            "internal": bool(attrs.get("Internal")),
            "subnets": subnets,
            "labels": dict(attrs.get("Labels") or {}),
            "container_count": len(attrs.get("Containers") or {}),
        }

    def connect_container(self, network_name: str, container_ref: str, aliases: list[str] | None = None) -> None:
        net = self.client.networks.get(network_name)
        try:
            net.connect(container_ref, aliases=aliases)
        except self._docker_errors.APIError as exc:
            status = getattr(exc, "status_code", None)
            if status == 409 or "already exists" in str(exc).lower():
                return
            raise

    def disconnect_container(self, network_name: str, container_ref: str) -> None:
        try:
            net = self.client.networks.get(network_name)
        except self._docker_errors.NotFound:
            return
        try:
            net.disconnect(container_ref, force=True)
        except self._docker_errors.APIError:
            return

    def remove_network(self, name: str) -> None:
        try:
            net = self.client.networks.get(name)
        except self._docker_errors.NotFound:
            return
        labels = net.attrs.get("Labels") or {}
        if labels.get(LABEL_MANAGED) != "true":
            raise SandboxPolicyError(403, "foreign_network_forbidden", f"Refusing to delete unmanaged network {name}")
        net.remove()

    # -- volumes ---------------------------------------------------------------
    def ensure_volume(self, name: str, labels: dict[str, str]) -> str:
        try:
            v = self.client.volumes.get(name)
        except self._docker_errors.NotFound:
            self.client.volumes.create(name=name, labels=labels)
            return name
        attrs = v.attrs or {}
        vlabels = attrs.get("Labels") or {}
        if vlabels.get(LABEL_MANAGED) != "true":
            raise SandboxPolicyError(403, "foreign_volume_collision", f"Volume {name} exists and is not Mendicant-managed")
        return name

    def volume_labels(self, name: str) -> dict[str, str] | None:
        try:
            v = self.client.volumes.get(name)
        except self._docker_errors.NotFound:
            return None
        return dict((v.attrs or {}).get("Labels") or {})

    def remove_volume(self, name: str) -> None:
        try:
            self.client.volumes.get(name).remove(force=True)
        except self._docker_errors.NotFound:
            return

    # -- containers ------------------------------------------------------------
    def create_container(self, cspec: dict[str, Any]) -> str:
        c = self.client.containers.create(**cspec)
        return c.id

    def start_container(self, ref: str) -> None:
        self.client.containers.get(ref).start()

    def stop_container(self, ref: str, timeout: int = 10) -> None:
        try:
            self.client.containers.get(ref).stop(timeout=timeout)
        except self._docker_errors.NotFound:
            return

    def remove_container(self, ref: str) -> None:
        try:
            self.client.containers.get(ref).remove(force=True)
        except self._docker_errors.NotFound:
            return

    def container_exists_by_name(self, name: str) -> dict[str, Any] | None:
        found = self.find_containers(label_filters={"mendicant.managed": "true"})
        for info in found:
            if info["name"] == name.lstrip("/"):
                return info
        # Also catch unlabeled collisions so we never adopt an unmanaged container.
        try:
            c = self.client.containers.get(name)
            c.reload()
            labels = c.labels or {}
            if labels.get(LABEL_MANAGED) != "true":
                raise SandboxPolicyError(409, "unmanaged_container_name_collision", f"Container name {name} is already in use by an unmanaged container")
        except self._docker_errors.NotFound:
            return None
        return None

    def find_proxy_container(self, configured_name: str | None = None) -> dict[str, Any]:
        """Locate the Mendicant proxy container via compose service label or configured name."""
        if configured_name:
            info = self.inspect_container(configured_name)
            if info is not None:
                return info
        # Self lookup via hostname (Docker sets hostname to short container ID by default)
        import socket

        self_info = self.inspect_container(socket.gethostname())
        project = (self_info["labels"].get("com.docker.compose.project") if self_info else None)
        filters: dict[str, Any] = {"label": ["com.docker.compose.service=proxy"]}
        if project:
            filters["label"].append(f"com.docker.compose.project={project}")
        for c in self.client.containers.list(all=True, filters=filters):
            info = self._summarize_container(c)
            return info
        raise SandboxPolicyError(503, "proxy_container_not_found", "Could not locate proxy container on Docker host")

    # -- exec ------------------------------------------------------------------
    def exec_run_streaming(
        self,
        container_id: str,
        argv: list[str],
        *,
        user: str = CONTAINER_USER,
        workdir: str = "/workspace",
        env: dict[str, str] | None = None,
        timeout_s: float = 120.0,
        max_output_bytes: int = 4 * 1024 * 1024,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        api = self.client.api
        exec_id = api.exec_create(
            container_id,
            argv,
            user=user,
            workdir=workdir,
            environment=env or None,
            stdin=False,
            tty=False,
        )["Id"]

        out_buf = bytearray()
        err_buf = bytearray()
        state = {"out_trunc": False, "err_trunc": False}
        started_event = threading.Event()
        stream_done = threading.Event()
        stream_err: list[str] = []

        def _append(buf: bytearray, chunk: bytes, key: str) -> None:
            if not chunk:
                return
            room = max(0, max_output_bytes - len(buf))
            if room:
                buf.extend(chunk[:room])
            if len(chunk) > room:
                state[key] = True

        def _reader() -> None:
            try:
                # Single exec_start call for the lifetime of the exec. Starting the
                # exec twice (detach=True + stream=True) causes Docker to 409 on the
                # second start and can leave ExitCode racing process creation.
                stream = api.exec_start(exec_id, stream=True, demux=True)
                started_event.set()
                for pair in stream:
                    if not pair:
                        continue
                    out_b, err_b = pair if isinstance(pair, tuple) else (pair, None)
                    if out_b:
                        _append(out_buf, out_b, "out_trunc")
                    if err_b:
                        _append(err_buf, err_b, "err_trunc")
            except Exception as exc:
                stream_err.append(f"{type(exc).__name__}: {exc}"[:200])
            finally:
                started_event.set()
                stream_done.set()

        reader = threading.Thread(target=_reader, name=f"exec-reader-{exec_id[:8]}", daemon=True)
        start_mono = time.monotonic()
        reader.start()
        started_event.wait(timeout=15.0)

        timed_out = False
        cancelled = False
        exit_code: int | None = None
        stream_done_mono: float | None = None
        deadline = start_mono + timeout_s

        def _kill_exec() -> None:
            try:
                info = api.exec_inspect(exec_id)
                pid = int(info.get("Pid") or 0)
                if pid > 0:
                    # Exec processes run as 10001:10001 (no CAP_KILL in container),
                    # so the killer exec must also run as 10001:10001.
                    kid = api.exec_create(
                        container_id,
                        ["/bin/sh", "-c", f"kill -9 {pid} 2>/dev/null || true"],
                        user=CONTAINER_USER,
                        tty=False,
                    )["Id"]
                    api.exec_start(kid, detach=True)
            except Exception:
                pass

        while True:
            try:
                info = api.exec_inspect(exec_id)
            except Exception:
                break
            code = info.get("ExitCode")
            if code is not None:
                exit_code = int(code)
                break
            if stream_done.is_set():
                if stream_done_mono is None:
                    stream_done_mono = time.monotonic()
                elif time.monotonic() - stream_done_mono > 5.0:
                    break
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                _kill_exec()
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_exec()
                break
            time.sleep(0.1)

        if timed_out or cancelled:
            end_wait = time.monotonic() + 3.0
            while time.monotonic() < end_wait:
                try:
                    code = api.exec_inspect(exec_id).get("ExitCode")
                    if code is not None:
                        exit_code = int(code)
                        break
                except Exception:
                    break
                time.sleep(0.1)

        reader.join(timeout=3.0)
        duration_ms = (time.monotonic() - start_mono) * 1000.0
        out_text, out_trunc = cap_output(bytes(out_buf), max_output_bytes)
        err_text, err_trunc = cap_output(bytes(err_buf), max_output_bytes)
        if timed_out or cancelled:
            final_code: int | None = exit_code if exit_code is not None else 137
        elif exit_code is not None:
            final_code = exit_code
        elif stream_done.is_set() and not stream_err:
            final_code = 0
        else:
            final_code = 1
            if stream_err and not err_text:
                err_text = stream_err[0]

        return {
            "exec_id": exec_id,
            "exit_code": final_code,
            "stdout": out_text,
            "stderr": err_text,
            "duration_ms": round(duration_ms, 2),
            "truncated": bool(out_trunc or err_trunc or state["out_trunc"] or state["err_trunc"]),
            "timed_out": timed_out,
            "cancelled": cancelled,
        }

    def list_binaries_in_image(self, image: str, binaries: list[str]) -> list[str]:
        if not binaries or len(binaries) > 128:
            raise SandboxPolicyError(400, "invalid_binaries", "Provide between 1 and 128 binary names")
        for b in binaries:
            if not isinstance(b, str) or not b or len(b) > 128 or not b.replace("-", "").replace("_", "").replace(".", "").isalnum():
                raise SandboxPolicyError(400, "invalid_binaries", f"Invalid binary name {b!r}")

        from mendicant.sandbox.policy import build_labels, build_container_spec, names_for_task

        tmp_task = "binprobe" + __import__("hashlib").sha256(image.encode()).hexdigest()[:8]
        net_name, cont_name, _ = names_for_task(tmp_task)
        vol_name = f"mendicant-ws-{tmp_task[:40]}"
        # Never use real task labels; give an isolated label set for the probe.
        spec = {
            "task_id": tmp_task,
            "engagement_id": tmp_task,
            "instance_id": "binprobe",
            "image": image,
            "network_mode": "proxy_only",
            "mem_limit_bytes": 256 * 1024**2,
            "nano_cpus": 1_000_000_000,
            "pids_limit": 128,
        }
        cspec = build_container_spec(spec, network_name=net_name, volume_name=vol_name, proxy_bridge_ip=None)
        # Override labels/network/volumes for ephemeral network='none' probe.
        cspec["labels"] = build_labels(spec)
        cspec.pop("network", None)
        cspec.pop("volumes", None)
        cspec.pop("mounts", None)
        cid = self.create_container(cspec)
        try:
            self.start_container(cid)
            script = "for b in \"$@\"; do command -v \"$b\" >/dev/null 2>&1 && echo \"FOUND:$b\" || true; done"
            res = self.exec_run_streaming(
                cid,
                ["/bin/sh", "-c", script, "probe", *binaries],
                user="10001:10001",
                timeout_s=30,
                max_output_bytes=65536,
            )
            logs = res["stdout"]
            exit_code = int(res["exit_code"] if res["exit_code"] is not None else 1)
        finally:
            self.remove_container(cid)
        if exit_code != 0:
            raise SandboxPolicyError(500, "binary_probe_failed", f"Binary probe exited with {exit_code}")
        found = set()
        for line in logs.splitlines():
            if line.startswith("FOUND:"):
                name = line[len("FOUND:") :].strip()
                if name in binaries:
                    found.add(name)
        return sorted(found)
