"""App-side sandbox and MITM listener orchestration (PRD 11.3, 11.4).

Coordinates three things per task:
1. Task bridge + volume + container lifecycle via ``sandbox-manager`` (the only
   component with Docker socket access).
2. Per-task MITM listener registration on ``proxy`` (app reaches proxy on the
   dedicated ``proxy-ingest`` alias on ``ingest-net``).
3. Tool execution routing: ``TaskSandboxExecutor`` instances bound to each
   task so ``RealToolRuntime`` runs bash/custom/Armory tools inside the task
   sandbox instead of on the host, and HTTP tools inside the sandbox use the
   task's scoped MITM listener via ``HTTP_PROXY`` env.
"""

from __future__ import annotations

import logging
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import or_, select, update

from mendicant.db.models import Engagement
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.proxy.client import ProxyControlClient
from mendicant.sandbox.client import SandboxSidecarClient, SandboxUnavailableError
from mendicant.sandbox.executor import TaskSandboxExecutor
from mendicant.sandbox.policy import (
    ALLOWED_NETWORK_MODES,
    PROXY_PORT_MAX,
    PROXY_PORT_MIN,
    SCOPE_BADGES,
)

logger = logging.getLogger(__name__)

TERMINAL_TASK_STATUSES = ("completed", "stopped", "failed", "archived")
MIN_DATA_FREE_BYTES = 2 * 1024**3


class SandboxOrchestrator:
    def __init__(
        self,
        session_factory: Any,
        *,
        sidecar_client: Any | None = None,
        proxy_client: Any | None = None,
        data_dir: Path | str | None = None,
        default_image: str | None = None,
        instance_id: str | None = None,
        tag_map: dict | None = None,
    ) -> None:
        self.session_factory = session_factory
        from mendicant.tools.executors import data_dir_for_session_factory

        self.data_dir = Path(data_dir) if data_dir is not None else data_dir_for_session_factory(session_factory)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        env_enabled = bool(
            (os.environ.get("MENDICANT_SANDBOX_URL") or "").strip()
            and (os.environ.get("MENDICANT_SANDBOX_TOKEN") or "").strip()
        )
        explicit_enabled = sidecar_client is not None and proxy_client is not None
        self._enabled = bool(explicit_enabled or env_enabled)
        self._owns_sidecar = sidecar_client is None
        self._owns_proxy = proxy_client is None

        if self._enabled:
            if sidecar_client is None:
                sidecar_client = SandboxSidecarClient(
                    os.environ["MENDICANT_SANDBOX_URL"].strip(),
                    os.environ["MENDICANT_SANDBOX_TOKEN"].strip(),
                )
            if proxy_client is None:
                proxy_url = (os.environ.get("MENDICANT_PROXY_CONTROL_URL") or "http://proxy-ingest:8791").strip()
                proxy_client = ProxyControlClient(
                    proxy_url,
                    (os.environ.get("MENDICANT_INTERNAL_TOKEN") or "").strip(),
                )
        self.sidecar = sidecar_client
        self.proxy = proxy_client
        self.default_image = default_image or os.environ.get("MENDICANT_SANDBOX_IMAGE") or "mendicant/sandbox:0.2.0a1"
        self.tag_map = tag_map
        self._instance_id_override = instance_id
        self._ca_cache: str | None = None
        self._executors: dict[str, TaskSandboxExecutor] = {}
        self.sandbox_info: dict[str, dict[str, Any]] = {}

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def instance_id(self) -> str:
        if self._instance_id_override:
            return self._instance_id_override
        path = self.data_dir / "instance_id"
        try:
            if path.is_file():
                val = path.read_text(encoding="utf-8").strip()
                if val:
                    self._instance_id_override = val[:80]
                    return self._instance_id_override
            val = uuid.uuid4().hex
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, val.encode("ascii"))
            finally:
                os.close(fd)
            self._instance_id_override = val
            return val
        except OSError:
            if self._instance_id_override is None:
                self._instance_id_override = uuid.uuid4().hex
            return self._instance_id_override

    def storage_healthy(self) -> bool:
        try:
            return shutil.disk_usage(str(self.data_dir)).free >= MIN_DATA_FREE_BYTES
        except OSError:
            return True

    def executor_for(self, task_id: str) -> TaskSandboxExecutor:
        if task_id not in self._executors:
            self._executors[task_id] = TaskSandboxExecutor(
                self.sidecar,
                task_id,
                instance_id=self.instance_id,
                disk_free_check=self.storage_healthy,
            )
        return self._executors[task_id]

    # Backwards/forwards friendly alias for runtime router
    def executor_for_task(self, task_id: str) -> TaskSandboxExecutor:
        return self.executor_for(task_id)

    async def execute_http(self, task_id: str, payload: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
        """Run one request through the exact task listener, never direct app egress."""
        if not self._enabled:
            raise SandboxUnavailableError("sandbox orchestrator is not configured")
        return await self.proxy.execute_http(task_id, payload, timeout_s=timeout_s)

    async def scope_diagnostics(self, task_id: str) -> dict[str, Any]:
        """Return only safe listener policy metadata, never control credentials."""
        if not self._enabled:
            return {}
        try:
            listeners = await self.proxy.list_listeners()
        except Exception:
            return {}
        listener = next((item for item in listeners if item.get("task_id") == task_id), None)
        if listener is None:
            return {}
        last_block = listener.get("last_block")
        safe_block = None
        if isinstance(last_block, dict):
            safe_block = {
                key: last_block.get(key)
                for key in ("code", "reason", "host", "port", "at_unix")
                if last_block.get(key) is not None
            }
        return {
            "proxy_scope_snapshot_version": listener.get("scope_snapshot_version"),
            "last_block": safe_block,
        }

    async def aclose(self) -> None:
        if self._owns_sidecar and self.sidecar is not None:
            await self.sidecar.aclose()
        if self._owns_proxy and self.proxy is not None:
            await self.proxy.aclose()

    async def _get_task_fields(self, task_id: str) -> dict[str, Any]:
        async def _q(session):
            row = await session.get(Engagement, task_id)
            if row is None:
                return None
            return {
                "id": row.id,
                "status": row.status,
                "status_reason": row.status_reason,
                "network_mode": row.network_mode,
                "sandbox_image": row.sandbox_image,
                "proxy_port": row.proxy_port,
                "policy_revision": row.policy_revision,
                "scope_json": dict(row.scope_json or {}),
            }

        fields = await run_read_tx(self.session_factory, _q)
        if fields is None:
            raise SandboxUnavailableError(f"engagement {task_id} not found")
        return fields

    async def _allocate_proxy_port(self, task_id: str, current_port: int | None) -> int:
        async def _used_in_db(session) -> set[int]:
            rows = (
                await session.execute(
                    select(Engagement.proxy_port).where(Engagement.proxy_port.is_not(None))
                )
            ).scalars().all()
            return {int(r) for r in rows if r is not None}

        used = await run_read_tx(self.session_factory, _used_in_db)
        try:
            proxy_listeners = await self.proxy.list_listeners()
            for item in proxy_listeners:
                if item.get("task_id") != task_id and item.get("port"):
                    used.add(int(item["port"]))
        except Exception:
            pass

        candidates: list[int] = []
        if current_port is not None and PROXY_PORT_MIN <= int(current_port) <= PROXY_PORT_MAX:
            candidates.append(int(current_port))
        candidates.extend(p for p in range(PROXY_PORT_MIN, PROXY_PORT_MAX + 1) if p not in used)

        for candidate in candidates:
            if candidate in used and candidate != current_port:
                continue
            async def _claim(session, port=candidate) -> bool:
                stmt = (
                    update(Engagement)
                    .where(
                        Engagement.id == task_id,
                        or_(Engagement.proxy_port.is_(None), Engagement.proxy_port == port),
                    )
                    .values(proxy_port=port)
                    .returning(Engagement.id)
                )
                row_id = (await session.execute(stmt)).scalar_one_or_none()
                return row_id is not None

            try:
                if await run_write_tx(self.session_factory, _claim):
                    return candidate
            except Exception:
                continue
        raise SandboxUnavailableError("proxy listener port pool (18700..18999) exhausted")

    async def _public_ca_pem(self) -> str:
        try:
            pem = await self.proxy.get_ca_cert_pem()
            self._ca_cache = pem
            return pem
        except Exception:
            if self._ca_cache:
                return self._ca_cache
            raise

    async def ensure_task_sandbox(self, task_id: str) -> dict[str, Any]:
        if not self._enabled:
            raise SandboxUnavailableError("sandbox orchestrator is not configured")
        f = await self._get_task_fields(task_id)
        network_mode = f["network_mode"] if f["network_mode"] in ALLOWED_NETWORK_MODES else "bridge_egress"
        proxy_port = await self._allocate_proxy_port(task_id, f["proxy_port"])
        ca_pem = await self._public_ca_pem()

        created = await self.sidecar.create_sandbox(
            {
                "task_id": task_id,
                "engagement_id": task_id,
                "instance_id": self.instance_id,
                "image": f["sandbox_image"] or self.default_image,
                "network_mode": network_mode,
                "proxy_port": proxy_port,
                "ca_cert_pem": ca_pem,
            }
        )
        proxy_bridge_ip = created.get("proxy_bridge_ip")
        network_name = created.get("network_name") or f"mend-sb-{task_id[:12]}"
        if not proxy_bridge_ip:
            await self.sidecar.stop_sandbox(task_id)
            raise SandboxUnavailableError("sidecar did not return proxy_bridge_ip")

        try:
            await self.proxy.register_listener(
                {
                    "task_id": task_id,
                    "engagement_id": task_id,
                    "port": proxy_port,
                    "bind_ip": proxy_bridge_ip,
                    "bridge_name": network_name,
                    "scope_snapshot_version": int(f["policy_revision"] or 1),
                    "network_mode": network_mode,
                    "scope": f["scope_json"],
                }
            )
        except Exception:
            try:
                await self.sidecar.stop_sandbox(task_id)
            except Exception:
                pass
            raise

        if self.tag_map is not None:
            self.tag_map[task_id] = task_id
        info = {
            "state": "running" if created.get("running", True) else (created.get("state") or "running"),
            "image": created.get("image") or f["sandbox_image"] or self.default_image,
            "image_digest": created.get("image_digest") or created.get("image_id"),
            "policy_revision": int(f["policy_revision"] or 1),
            "container_id_short": created.get("container_id_short"),
            "container_id": created.get("container_id"),
            "workspace_volume": created.get("volume_name"),
            "network_name": network_name,
            "network_internal": bool(created.get("network_internal")),
            "proxy_port": proxy_port,
            "proxy_bridge_ip": proxy_bridge_ip,
            "network_mode": network_mode,
            "scope_enforcement": created.get("scope_enforcement") or SCOPE_BADGES[network_mode],
            "reused": bool(created.get("reused")),
        }
        self.sandbox_info[task_id] = info
        return info

    async def stop_task_sandbox(self, task_id: str) -> bool:
        if not self._enabled:
            return False
        try:
            await self.sidecar.stop_sandbox(task_id)
            info = self.sandbox_info.get(task_id)
            if info is not None:
                info["state"] = "stopped"
            return True
        except Exception as exc:
            logger.info("stop_task_sandbox %s skipped: %s", task_id[:8], type(exc).__name__)
            return False

    async def remove_task_sandbox(self, task_id: str, *, keep_volume: bool = True) -> bool:
        if not self._enabled:
            return False
        removed = False
        try:
            await self.sidecar.destroy_sandbox(task_id, keep_volume=keep_volume)
            removed = True
        except Exception as exc:
            logger.info("destroy sandbox %s raised %s", task_id[:8], type(exc).__name__)
        try:
            await self.proxy.delete_listener(task_id)
        except Exception:
            pass
        self.sandbox_info.pop(task_id, None)
        self._executors.pop(task_id, None)
        return removed

    async def push_scope_update(self, task_id: str) -> bool:
        if not self._enabled:
            return False
        info = self.sandbox_info.get(task_id)
        if not info:
            return False
        f = await self._get_task_fields(task_id)
        try:
            await self.proxy.register_listener(
                {
                    "task_id": task_id,
                    "engagement_id": task_id,
                    "port": int(info["proxy_port"]),
                    "bind_ip": info["proxy_bridge_ip"],
                    "bridge_name": info["network_name"],
                    "scope_snapshot_version": int(f["policy_revision"] or 1),
                    "network_mode": info["network_mode"],
                    "scope": f["scope_json"],
                }
            )
            info["policy_revision"] = int(f["policy_revision"] or 1)
            return True
        except Exception as exc:
            logger.warning("push_scope_update failed for task %s: %s", task_id[:8], type(exc).__name__)
            return False

    def info_for(self, task_id: str) -> dict[str, Any] | None:
        info = self.sandbox_info.get(task_id)
        return dict(info) if info else None

    async def reconcile_once(self) -> dict[str, int]:
        """PRD 11.3 orphan reconciliation pass for this install's instance_id."""
        stats = {"scanned": 0, "removed_terminal_or_unknown": 0, "stopped_interrupted": 0}
        if not self._enabled:
            return stats

        async def _tasks(session) -> dict[str, dict[str, Any]]:
            rows = (
                await session.execute(
                    select(
                        Engagement.id,
                        Engagement.status,
                        Engagement.status_reason,
                        Engagement.proxy_port,
                        Engagement.policy_revision,
                    )
                )
            ).all()
            return {
                r[0]: {
                    "status": r[1],
                    "status_reason": r[2],
                    "proxy_port": r[3],
                    "policy_revision": r[4],
                }
                for r in rows
            }

        tasks = await run_read_tx(self.session_factory, _tasks)
        try:
            sandboxes = await self.sidecar.list_sandboxes(instance_id=self.instance_id)
        except Exception as exc:
            logger.debug("sandbox list during reconcile failed: %s", type(exc).__name__)
            return stats

        for sb in sandboxes:
            stats["scanned"] += 1
            if sb.get("instance_id") and sb.get("instance_id") != self.instance_id:
                continue
            tid = sb.get("task_id") or ""
            row = tasks.get(tid)
            if row is None:
                # Unknown task in SQL: remove container, keep volume label safety in sidecar.
                try:
                    await self.sidecar.destroy_sandbox(tid, keep_volume=True)
                    await self.proxy.delete_listener(tid)
                    stats["removed_terminal_or_unknown"] += 1
                except Exception:
                    pass
                continue
            status = row["status"]
            is_interrupted = status == "interrupted" or row.get("status_reason") in ("process_restarted", "server_shutdown")
            if status in TERMINAL_TASK_STATUSES:
                try:
                    await self.sidecar.destroy_sandbox(tid, keep_volume=True)
                    await self.proxy.delete_listener(tid)
                    self.sandbox_info.pop(tid, None)
                    stats["removed_terminal_or_unknown"] += 1
                except Exception:
                    pass
            elif is_interrupted:
                if sb.get("running"):
                    try:
                        await self.sidecar.stop_sandbox(tid)
                        stats["stopped_interrupted"] += 1
                    except Exception:
                        pass
            elif status == "running":
                # Refresh cached sandbox_info so restarted app reports accurate containers.
                if tid not in self.sandbox_info:
                    mode = sb.get("network_mode") or "bridge_egress"
                    nets = sb.get("networks") or {}
                    proxy_ip = None
                    # Proxy IP on bridge is looked up lazily on next ensure; record basic info now.
                    info = {
                        "state": "running",
                        "image": sb.get("image"),
                        "image_digest": sb.get("image_digest") or sb.get("image_id"),
                        "policy_revision": int(row.get("policy_revision") or 1),
                        "container_id_short": sb.get("container_id_short"),
                        "container_id": sb.get("container_id"),
                        "workspace_volume": f"mendicant-ws-{tid}",
                        "network_name": next((n for n in nets), None),
                        "network_mode": mode,
                        "proxy_port": row.get("proxy_port"),
                        "proxy_bridge_ip": proxy_ip,
                        "scope_enforcement": SCOPE_BADGES.get(mode, SCOPE_BADGES["bridge_egress"]),
                        "reused": True,
                    }
                    self.sandbox_info[tid] = info
        return stats

    async def re_register_running_listeners(self) -> int:
        """After proxy restart, re-assert listeners for tasks that already have proxy_port."""
        if not self._enabled:
            return 0

        async def _rows(session):
            return (
                await session.execute(
                    select(Engagement.id).where(
                        Engagement.status == "running",
                        Engagement.proxy_port.is_not(None),
                    )
                )
            ).scalars().all()

        ids = list(await run_read_tx(self.session_factory, _rows))
        count = 0
        for tid in ids:
            try:
                await self.ensure_task_sandbox(tid)
                count += 1
            except Exception as exc:
                logger.warning("re-register running listener failed for %s: %s", tid[:8], type(exc).__name__)
        return count
