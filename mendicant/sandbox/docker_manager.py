"""sandbox-manager sidecar FastAPI service (PRD 11.3).

Runs with Uvicorn on port 8790, reachable ONLY on the internal ``control-net``
bridge. Every mutating and inspection route requires a constant-time compared
Bearer token (``MENDICANT_SANDBOX_TOKEN``). ``app`` never mounts the Docker
socket; this sidecar alone mounts ``/var/run/docker.sock``.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import threading
import uuid
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from mendicant.sandbox.policy import (
    CA_BUNDLE_PATH,
    CA_READY_MARKER,
    CONTAINER_USER,
    LABEL_MANAGED,
    SCOPE_BADGES,
    SandboxPolicyError,
    build_container_spec,
    build_labels,
    names_for_task,
    validate_create_request,
    validate_exec_request,
)

logger = logging.getLogger(__name__)


def _parse_allowlist(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _public_container(info: dict[str, Any]) -> dict[str, Any]:
    labels = info.get("labels") or {}
    return {
        "task_id": labels.get("mendicant.task_id", ""),
        "engagement_id": labels.get("mendicant.engagement_id", ""),
        "instance_id": labels.get("mendicant.instance", ""),
        "network_mode": labels.get("mendicant.network_mode", "bridge_egress"),
        "container_id": info.get("id", ""),
        "container_id_short": info.get("short_id") or str(info.get("id", ""))[:12],
        "name": info.get("name", ""),
        "state": info.get("status", "unknown"),
        "running": bool(info.get("running")),
        "image": info.get("image", ""),
        "image_digest": info.get("image_digest"),
        "networks": info.get("networks", {}),
    }


def create_sandbox_app(
    *,
    backend: Any | None = None,
    allowed_images: list[str] | None = None,
    proxy_container_name: str | None = None,
    token: str | None = None,
) -> FastAPI:
    from contextlib import asynccontextmanager


    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        if state.get("backend") is None:
            from mendicant.sandbox.backend import DockerBackend

            state["backend"] = DockerBackend(base_url=os.environ.get("DOCKER_HOST"))
        yield

    app = FastAPI(title="Mendicant sandbox-manager", version="0.2.0a1", docs_url=None, redoc_url=None, lifespan=_lifespan)

    state: dict[str, Any] = {
        "backend": backend,
        "allowed_images": list(allowed_images) if allowed_images is not None else _parse_allowlist(os.environ.get("MENDICANT_ALLOWED_SANDBOX_IMAGES")),
        "proxy_container_name": proxy_container_name if proxy_container_name is not None else os.environ.get("MENDICANT_PROXY_CONTAINER"),
        "token": token if token is not None else os.environ.get("MENDICANT_SANDBOX_TOKEN"),
        "exec_cancels": {},
        "create_locks": {},
        "lock_guard": threading.Lock(),
    }
    app.state.sandbox_state = state

    @app.exception_handler(SandboxPolicyError)
    async def _policy_error(_request: Request, exc: SandboxPolicyError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"code": exc.code, "detail": exc.message})

    @app.exception_handler(Exception)
    async def _unhandled_error(_request: Request, exc: Exception) -> JSONResponse:
        # Always return a JSON 500 instead of dropping the HTTP connection. Never
        # include env vars or tokens in the response body.
        msg = str(exc)[:400].replace("\n", " ")
        logger.error("sandbox-manager unhandled error %s: %s", type(exc).__name__, msg)
        return JSONResponse(status_code=500, content={"code": "internal_error", "detail": f"{type(exc).__name__}: {msg}"})

    @app.middleware("http")
    async def _bearer_auth(request: Request, call_next):
        if request.url.path in ("/healthz", "/health"):
            return await call_next(request)
        expected = state["token"]
        if not expected:
            return JSONResponse(
                status_code=503,
                content={"code": "sandbox_token_not_configured", "detail": "MENDICANT_SANDBOX_TOKEN is not set; refusing all requests"},
            )
        if request.headers.get("origin"):
            return JSONResponse(
                status_code=403,
                content={"code": "browser_origin_forbidden", "detail": "Machine-to-machine endpoint rejects browser Origin"},
            )
        auth = request.headers.get("authorization") or ""
        supplied = auth[7:] if auth.lower().startswith("bearer ") else ""
        if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), str(expected).encode("utf-8")):
            return JSONResponse(status_code=401, content={"code": "unauthorized", "detail": "Invalid or missing sandbox bearer token"})
        return await call_next(request)

    def _lock_for(task_id: str) -> asyncio.Lock:
        locks = state["create_locks"]
        if task_id not in locks:
            locks[task_id] = asyncio.Lock()
        return locks[task_id]

    async def _to_thread(fn, *args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    async def _find_owned(task_id: str, instance_id: str | None = None) -> dict[str, Any]:
        backend: Any = state["backend"]
        rows = await _to_thread(backend.find_containers, task_id=task_id)
        for info in rows:
            labels = info.get("labels") or {}
            if labels.get(LABEL_MANAGED) != "true" or labels.get("mendicant.task_id") != task_id:
                continue
            if instance_id is not None and labels.get("mendicant.instance") != instance_id:
                continue
            return info
        raise SandboxPolicyError(404, "sandbox_not_found", f"No managed sandbox for task {task_id}")

    async def _log_tail(backend: Any, container_id: str, tail: int = 30) -> str:
        fn = getattr(backend, "container_logs_tail", None)
        if fn is None:
            return ""
        try:
            return str(await _to_thread(fn, container_id, tail))[:4000]
        except Exception as exc:
            return f"<log tail failed: {type(exc).__name__}>"

    async def _exec_ready_probe(backend: Any, container_id: str) -> tuple[bool, str]:
        try:
            res = await _to_thread(
                backend.exec_run_streaming,
                container_id,
                ["/bin/sh", "-c", f"test -f {CA_READY_MARKER} && test -s {CA_BUNDLE_PATH}"],
                user=CONTAINER_USER,
                workdir="/workspace",
                env={},
                timeout_s=5.0,
                max_output_bytes=8192,
                cancel_event=None,
            )
            return int(res.get("exit_code") if res.get("exit_code") is not None else 1) == 0, str(res.get("stderr") or "")[:300]
        except Exception as exc:
            return False, f"{type(exc).__name__}: {str(exc)[:200]}"

    async def _wait_until_ready(backend: Any, container_id: str, timeout_s: float = 25.0) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        last_err = ""
        while True:
            info = await _to_thread(backend.inspect_container, container_id)
            if info is None:
                raise SandboxPolicyError(500, "sandbox_vanished", f"Container {container_id[:12]} missing after start")
            if not info.get("running"):
                tail = await _log_tail(backend, container_id)
                raise SandboxPolicyError(
                    503,
                    "sandbox_exited_on_start",
                    f"Sandbox container exited during startup (status={info.get('status')}). Container logs tail: {tail or '<empty>'}",
                )
            ok, err = await _exec_ready_probe(backend, container_id)
            if ok:
                return info
            last_err = err
            if loop.time() >= deadline:
                tail = await _log_tail(backend, container_id)
                raise SandboxPolicyError(
                    503,
                    "sandbox_readiness_timeout",
                    f"Sandbox container did not finish CA bundle init within {int(timeout_s)}s (last probe: {last_err}). Container logs tail: {tail or '<empty>'}",
                )
            await asyncio.sleep(0.25)

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        ok = False
        if state["backend"] is not None:
            try:
                ok = bool(await _to_thread(state["backend"].ping))
            except Exception:
                ok = False
        return {"ok": True, "docker": ok}

    @app.get("/v1/sandboxes")
    async def list_sandboxes(instance_id: str | None = None) -> dict[str, Any]:
        backend: Any = state["backend"]
        rows = await _to_thread(backend.find_containers)
        items = [_public_container(info) for info in rows if info.get("labels", {}).get(LABEL_MANAGED) == "true"]
        if instance_id is not None:
            items = [it for it in items if it["instance_id"] == instance_id]
        return {"items": items, "total": len(items)}

    @app.post("/v1/sandboxes")
    async def create_sandbox(body: dict[str, Any] | None = None) -> dict[str, Any]:
        backend: Any = state["backend"]
        spec = validate_create_request(body or {}, state["allowed_images"])
        task_id = spec["task_id"]
        network_mode = spec["network_mode"]
        network_name, cont_name, vol_name = names_for_task(task_id)

        async with _lock_for(task_id):
            existing = None
            try:
                rows = await _to_thread(backend.find_containers, task_id=task_id)
            except Exception:
                rows = []
            for r in rows:
                if (r.get("labels") or {}).get(LABEL_MANAGED) == "true":
                    existing = r
                    break

            labels = build_labels(spec)
            net_info = await _to_thread(
                backend.create_network,
                network_name,
                labels,
                network_mode == "proxy_only",
            )

            try:
                proxy_info = await _to_thread(backend.find_proxy_container, state["proxy_container_name"])
                await _to_thread(backend.connect_container, network_name, proxy_info["id"])

                proxy_bridge_ip = None
                for _ in range(25):
                    refreshed = await _to_thread(backend.inspect_container, proxy_info["id"])
                    if refreshed:
                        proxy_bridge_ip = (refreshed.get("networks") or {}).get(network_name, {}).get("ip")
                    if proxy_bridge_ip:
                        break
                    await asyncio.sleep(0.1)
                if not proxy_bridge_ip:
                    raise SandboxPolicyError(503, "proxy_bridge_ip_unavailable", f"Proxy has no IP on {network_name} yet")

                # Do NOT pre-create volumes via volumes.create (that yields a
                # root-owned rootfs on fresh volumes). Only verify an existing
                # volume is ours; otherwise mounts let Docker create it from the
                # image mountpoint with 10001 ownership and VolumeOptions labels.
                for vname in [vol_name, *(spec.get("extra_volumes") or [])]:
                    vlabels = await _to_thread(backend.volume_labels, vname)
                    if vlabels is not None and vlabels.get(LABEL_MANAGED) != "true":
                        raise SandboxPolicyError(403, "foreign_volume_collision", f"Volume {vname} exists and is not Mendicant-managed")

                if existing is not None:
                    ex_labels = existing.get("labels") or {}
                    if ex_labels.get("mendicant.instance") != spec["instance_id"]:
                        raise SandboxPolicyError(409, "sandbox_owner_mismatch", "Existing task sandbox belongs to a different instance_id")
                    if ex_labels.get("mendicant.network_mode") != network_mode:
                        if existing.get("running"):
                            await _to_thread(backend.stop_container, existing["id"], 10)
                        await _to_thread(backend.remove_container, existing["id"])
                        existing = None
                    else:
                        if not existing.get("running"):
                            await _to_thread(backend.start_container, existing["id"])
                        ready_info = await _wait_until_ready(backend, existing["id"])
                        result = _public_container(ready_info)
                        result.update(
                            {
                                "state": "running",
                                "running": True,
                                "ready": True,
                                "reused": True,
                                "network_name": network_name,
                                "network_internal": bool(net_info.get("internal")),
                                "network_subnets": net_info.get("subnets") or [],
                                "volume_name": vol_name,
                                "proxy_bridge_ip": proxy_bridge_ip,
                                "proxy_port": spec.get("proxy_port"),
                                "scope_enforcement": SCOPE_BADGES[network_mode],
                            }
                        )
                        return result

                await _to_thread(backend.container_exists_by_name, cont_name)
                cspec = build_container_spec(
                    spec,
                    network_name=network_name,
                    volume_name=vol_name,
                    proxy_bridge_ip=proxy_bridge_ip,
                )
                cid = await _to_thread(backend.create_container, cspec)
                await _to_thread(backend.start_container, cid)
                ready_info = await _wait_until_ready(backend, cid)
            except Exception:
                # Best-effort rollback of bridge attachment on failed creation.
                try:
                    await _to_thread(backend.disconnect_container, network_name, proxy_info["id"])  # type: ignore[possibly-undefined]
                except Exception:
                    pass
                raise

            info = ready_info
            out = _public_container(info)
            out.update(
                {
                    "state": "running",
                    "ready": True,
                    "reused": False,
                    "network_name": network_name,
                    "network_internal": bool(net_info.get("internal")),
                    "network_subnets": net_info.get("subnets") or [],
                    "volume_name": vol_name,
                    "proxy_bridge_ip": proxy_bridge_ip,
                    "proxy_port": spec.get("proxy_port"),
                    "scope_enforcement": SCOPE_BADGES[network_mode],
                }
            )
            logger.info("created sandbox for task %s mode=%s", task_id, network_mode)
            return out

    @app.post("/v1/sandboxes/{task_id}/exec")
    async def exec_in_sandbox(task_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        backend: Any = state["backend"]
        body = body or {}
        info = await _find_owned(task_id, body.get("instance_id"))
        if not info.get("running"):
            tail = await _log_tail(backend, info["id"])
            raise SandboxPolicyError(
                409,
                "sandbox_not_running",
                f"Sandbox for task {task_id} is not running (status={info.get('status')}). Container logs tail: {tail or '<empty>'}",
            )
        es = validate_exec_request(body)
        exec_request_id = body.get("exec_request_id")
        if exec_request_id is not None:
            if not isinstance(exec_request_id, str) or not (8 <= len(exec_request_id) <= 64) or not exec_request_id.isalnum():
                raise SandboxPolicyError(400, "invalid_exec_request_id", "exec_request_id must be 8..64 alphanumeric chars")
        else:
            exec_request_id = uuid.uuid4().hex

        cancel_event = threading.Event()
        key = (task_id, exec_request_id)
        state["exec_cancels"][key] = cancel_event
        try:
            res = await _to_thread(
                backend.exec_run_streaming,
                info["id"],
                es["argv"],
                user=CONTAINER_USER,
                workdir=es["cwd"],
                env={
                    "SSL_CERT_FILE": CA_BUNDLE_PATH,
                    "CURL_CA_BUNDLE": CA_BUNDLE_PATH,
                    "REQUESTS_CA_BUNDLE": CA_BUNDLE_PATH,
                    "NO_PROXY": "",
                    "no_proxy": "",
                    **es["env"],
                },
                timeout_s=es["timeout_s"],
                max_output_bytes=es["max_output_bytes"],
                cancel_event=cancel_event,
            )
        finally:
            state["exec_cancels"].pop(key, None)
        res["task_id"] = task_id
        res["exec_request_id"] = exec_request_id
        return res

    @app.post("/v1/sandboxes/{task_id}/exec/{exec_request_id}/cancel")
    async def cancel_exec(task_id: str, exec_request_id: str) -> dict[str, Any]:
        ev = state["exec_cancels"].get((task_id, exec_request_id))
        if ev is None:
            return {"task_id": task_id, "exec_request_id": exec_request_id, "cancelled": False}
        ev.set()
        return {"task_id": task_id, "exec_request_id": exec_request_id, "cancelled": True}

    @app.post("/v1/sandboxes/{task_id}/stop")
    async def stop_sandbox(task_id: str) -> dict[str, Any]:
        backend: Any = state["backend"]
        info = await _find_owned(task_id)
        await _to_thread(backend.stop_container, info["id"], 10)
        return {"task_id": task_id, "state": "stopped"}

    @app.post("/v1/sandboxes/{task_id}/start")
    async def start_sandbox(task_id: str) -> dict[str, Any]:
        backend: Any = state["backend"]
        info = await _find_owned(task_id)
        mode = (info.get("labels") or {}).get("mendicant.network_mode") or "bridge_egress"
        net_name = names_for_task(task_id)[0]
        if net_name not in (info.get("networks") or {}):
            await _to_thread(backend.connect_container, net_name, info["id"])
        if not info.get("running"):
            await _to_thread(backend.start_container, info["id"])
        await _wait_until_ready(backend, info["id"])
        return {"task_id": task_id, "state": "running", "network_mode": mode, "ready": True}

    @app.delete("/v1/sandboxes/{task_id}")
    async def delete_sandbox(task_id: str, keep_volume: bool = Query(default=True)) -> dict[str, Any]:
        backend: Any = state["backend"]
        try:
            info = await _find_owned(task_id)
        except SandboxPolicyError as exc:
            if exc.status_code == 404:
                return {"task_id": task_id, "deleted": False, "volume_removed": False, "volume_skipped_unlabeled": False}
            raise

        removed: list[str] = []
        if info.get("running"):
            await _to_thread(backend.stop_container, info["id"], 5)
        await _to_thread(backend.remove_container, info["id"])
        removed.append(info["id"])

        net_name, _, vol_name = names_for_task(task_id)
        try:
            proxy_info = await _to_thread(backend.find_proxy_container, state["proxy_container_name"])
            await _to_thread(backend.disconnect_container, net_name, proxy_info["id"])
        except Exception:
            pass

        volume_removed = False
        volume_skipped_unlabeled = False
        if not keep_volume:
            vlabels = await _to_thread(backend.volume_labels, vol_name)
            if vlabels is None:
                volume_skipped_unlabeled = True
            elif vlabels.get(LABEL_MANAGED) == "true":
                await _to_thread(backend.remove_volume, vol_name)
                volume_removed = True
            else:
                volume_skipped_unlabeled = True

        try:
            ninfo = await _to_thread(backend.network_info, net_name)
            if ninfo and (ninfo.get("container_count") or 0) <= 1:
                await _to_thread(backend.remove_network, net_name)
        except Exception:
            pass

        return {
            "task_id": task_id,
            "deleted": True,
            "removed_containers": removed,
            "volume_removed": volume_removed,
            "volume_skipped_unlabeled": volume_skipped_unlabeled,
        }

    @app.get("/v1/images/{image:path}/binaries")
    async def image_binaries(image: str, tools: str = Query(default="")) -> dict[str, Any]:
        if image not in state["allowed_images"]:
            raise SandboxPolicyError(403, "image_not_allowed", f"Image {image!r} is not in allowlist")
        requested = [t.strip() for t in tools.split(",") if t.strip()]
        found = await _to_thread(state["backend"].list_binaries_in_image, image, requested) if requested else []
        return {"image": image, "found": found, "binaries": {name: name in found for name in requested}}

    return app


app = create_sandbox_app()
