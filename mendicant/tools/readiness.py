"""Executor-aware declared and live execution readiness.

Passive inspection reads SQL and static image manifests only. Live inspection may
provision the explicitly selected task sandbox and execute binary-presence probes.
It never resolves model profiles, creates goals, or exposes credential values.
"""

from __future__ import annotations

import copy
import os
from typing import Any

from mendicant.armory.catalog import TOOLS
from mendicant.armory.image_manifests import load_manifest
from mendicant.db.models import Engagement
from mendicant.db.tx import run_read_tx
from mendicant.tools.executors import LocalProcessExecutor


def _credential_state(references: list[str]) -> tuple[bool, list[dict[str, Any]]]:
    items: list[dict[str, Any]] = []
    configured = True
    for reference in references:
        name = reference[4:] if reference.startswith("env:") else ""
        present = bool(name and os.environ.get(name))
        configured = configured and present
        items.append({"reference": reference, "configured": present})
    return configured, items


class ExecutionReadinessService:
    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime

    @property
    def orchestrator(self) -> Any | None:
        return getattr(self.runtime, "sandbox_router", None)

    def _cache_key(self, task_id: str | None) -> str:
        return str(task_id or "_standalone")

    def cached(self, task_id: str | None) -> dict[str, Any] | None:
        value = getattr(self.runtime, "_readiness_cache", {}).get(self._cache_key(task_id))
        return copy.deepcopy(value) if value is not None else None

    def _store(self, task_id: str | None, report: dict[str, Any]) -> None:
        self.runtime._readiness_cache[self._cache_key(task_id)] = copy.deepcopy(report)

    async def _task_fields(self, task_id: str | None) -> dict[str, Any] | None:
        if not task_id:
            return {"id": None, "network_mode": "bridge_egress", "sandbox_image": None}

        async def _q(session):
            row = await session.get(Engagement, str(task_id))
            if row is None:
                return None
            return {
                "id": row.id,
                "network_mode": row.network_mode or "bridge_egress",
                "sandbox_image": row.sandbox_image,
            }

        return await run_read_tx(self.runtime.session_factory, _q)

    @staticmethod
    def _tool_report(ready: bool, reason: str | None, **extra: Any) -> dict[str, Any]:
        return {"ready": bool(ready), "reason": reason, **extra}

    async def _probe_executables(self, executor: Any, names: set[str]) -> dict[str, bool]:
        found: dict[str, bool] = {}
        for name in sorted(names):
            try:
                found[name] = bool(await executor.which(name)) if hasattr(executor, "which") else False
            except Exception:
                found[name] = False
        return found

    def _armory_reports(
        self,
        *,
        manifest: dict[str, Any] | None,
        network_mode: str,
        binaries: dict[str, bool],
        live_checked: bool,
        executor_ready: bool,
    ) -> dict[str, dict[str, Any]]:
        selected = set(self.runtime.armory_tools) if self.runtime.armory_tools is not None else None
        reports: dict[str, dict[str, Any]] = {}
        for spec in TOOLS:
            if selected is not None and spec.id not in selected:
                continue
            entry = (manifest or {}).get("tools", {}).get(spec.id)
            credential_refs = list((entry or {}).get("credential_references") or [])
            credentials_ok, credentials = _credential_state(credential_refs)
            reason = None
            executable = next((name for name in spec.executables if binaries.get(name)), None)
            if not executor_ready:
                reason = "executor_not_ready"
            elif entry is None:
                reason = "not_in_image_manifest"
            elif network_mode not in set(entry.get("network_modes") or []):
                reason = "network_mode_not_supported"
            elif not credentials_ok:
                reason = "credentials_not_configured"
            elif live_checked and executable is None:
                reason = "executable_not_found"
            ready = reason is None
            reports[spec.id] = self._tool_report(
                ready,
                reason,
                executables=list(spec.executables),
                resolved_executable=executable if live_checked else None,
                version=entry.get("version") if entry else None,
                network_modes=list((entry or {}).get("network_modes") or []),
                required_capabilities=list((entry or {}).get("required_capabilities") or []),
                credential_references=credentials,
                live_checked=live_checked,
            )
        return reports

    async def inspect(
        self,
        task_id: str | None,
        *,
        provision: bool = False,
        live: bool = False,
    ) -> dict[str, Any]:
        fields = await self._task_fields(task_id)
        if fields is None:
            return {
                "task_id": task_id,
                "ready": False,
                "executor_type": "unavailable",
                "errors": [{"code": "task_not_found", "message": "Task not found"}],
                "tools": {},
            }
        orch = self.orchestrator
        network_mode = str(fields.get("network_mode") or "bridge_egress")
        if orch is not None and bool(getattr(orch, "enabled", False)):
            return await self._inspect_sandbox(
                task_id=str(task_id) if task_id else None,
                image=str(fields.get("sandbox_image") or orch.default_image),
                network_mode=network_mode,
                provision=provision,
                live=live,
            )
        return await self._inspect_non_sandbox(task_id, network_mode=network_mode, live=live)

    async def _inspect_sandbox(
        self,
        *,
        task_id: str | None,
        image: str,
        network_mode: str,
        provision: bool,
        live: bool,
    ) -> dict[str, Any]:
        orch = self.orchestrator
        manifest = load_manifest(image)
        errors: list[dict[str, str]] = []
        info = orch.info_for(task_id) if task_id else None
        if provision:
            if not task_id:
                errors.append({"code": "task_context_required", "message": "Sandbox readiness requires a task"})
            else:
                try:
                    info = await orch.ensure_task_sandbox(task_id)
                except Exception as exc:
                    code = getattr(exc, "code", None) or type(exc).__name__
                    errors.append({"code": "sandbox_provision_failed", "message": str(code)[:160]})
                    info = orch.info_for(task_id)
        executor_ready = bool(info and info.get("state") == "running" and not errors)
        if not task_id:
            if not errors:
                errors.append({"code": "task_context_required", "message": "Sandbox execution requires a task"})
            executor_ready = False
        elif info is None and not errors:
            errors.append({"code": "sandbox_not_provisioned", "message": "Explicit readiness or Start is required"})
        if manifest is None:
            errors.append({"code": "image_manifest_not_found", "message": "No capability manifest matches the exact image"})
            executor_ready = False
        live_checked = bool(live and executor_ready and task_id)
        binaries: dict[str, bool] = {}
        if live_checked:
            names = {"sh"}
            for entry in (manifest or {}).get("tools", {}).values():
                names.update(str(name) for name in entry.get("executables") or [])
            executor = orch.executor_for(task_id)
            binaries = await self._probe_executables(executor, names)
        bash_ready = executor_ready and (binaries.get("sh", False) if live_checked else True)
        http_ready = executor_ready
        tools = {
            "bash": self._tool_report(bash_ready, None if bash_ready else "shell_not_ready", live_checked=live_checked),
            "http_request": self._tool_report(http_ready, None if http_ready else "task_proxy_not_ready", live_checked=live_checked),
        }
        tools.update(
            self._armory_reports(
                manifest=manifest,
                network_mode=network_mode,
                binaries=binaries,
                live_checked=live_checked,
                executor_ready=executor_ready,
            )
        )
        ready = bool(bash_ready and http_ready and manifest is not None and not errors)
        report = {
            "task_id": task_id,
            "ready": ready,
            "executor_type": "task_sandbox",
            "image": (info or {}).get("image") or image,
            "resolved_image": (info or {}).get("image") or image,
            "image_digest": (info or {}).get("image_digest"),
            "network_mode": network_mode,
            "manifest": {
                "schema_version": manifest.get("schema_version"),
                "manifest_version": manifest.get("manifest_version"),
                "catalog_sha256": manifest.get("catalog_sha256"),
            } if manifest else None,
            "sandbox": {
                "state": (info or {}).get("state") or "not_provisioned",
                "provisioned": bool(info),
                "live_checked": live_checked,
                "scope_enforcement": (info or {}).get("scope_enforcement"),
            },
            "tools": tools,
            "available_tools": [name for name, item in tools.items() if item["ready"]],
            "errors": errors,
        }
        self._store(task_id, report)
        return report

    async def _inspect_non_sandbox(self, task_id: str | None, *, network_mode: str, live: bool) -> dict[str, Any]:
        executor = self.runtime.executor
        local = isinstance(executor, LocalProcessExecutor)
        local_allowed = bool(local and self.runtime.allow_local_executor and executor.allow_local)
        custom_executor = not local
        executor_ready = bool(local_allowed or custom_executor)
        executor_type = "local_process" if local else type(executor).__name__
        errors: list[dict[str, str]] = []
        if not executor_ready:
            errors.append({
                "code": "sandbox_orchestrator_not_configured",
                "message": "Production task execution requires SandboxOrchestrator; host fallback is disabled",
            })
        live_checked = bool(live and executor_ready)
        names = {"sh", "python3"}
        for spec in TOOLS:
            names.update(spec.executables)
        binaries = await self._probe_executables(executor, names) if live_checked else {}
        bash_ready = executor_ready and (binaries.get("sh", False) if live_checked else True)
        http_ready = executor_ready and (binaries.get("python3", False) if live_checked else True)
        # A non-sandbox development executor uses the in-process HTTP fixture path.
        if local:
            http_ready = executor_ready
        tools = {
            "bash": self._tool_report(bash_ready, None if bash_ready else "executor_not_ready", live_checked=live_checked),
            "http_request": self._tool_report(http_ready, None if http_ready else "executor_not_ready", live_checked=live_checked),
        }
        synthetic_manifest = {
            "tools": {
                spec.id: {
                    "executables": list(spec.executables),
                    "network_modes": ["bridge_egress", "proxy_only"],
                    "credential_references": ["env:CENSYS_API_ID", "env:CENSYS_API_SECRET"] if spec.id == "censys-cli" else [],
                }
                for spec in TOOLS
            }
        }
        tools.update(
            self._armory_reports(
                manifest=synthetic_manifest,
                network_mode=network_mode,
                binaries=binaries,
                live_checked=live_checked,
                executor_ready=executor_ready,
            )
        )
        report = {
            "task_id": str(task_id) if task_id else None,
            "ready": bool(bash_ready and http_ready and not errors),
            "executor_type": executor_type,
            "image": None,
            "resolved_image": None,
            "image_digest": None,
            "network_mode": network_mode,
            "manifest": None,
            "sandbox": {"state": "not_applicable", "provisioned": False, "live_checked": live_checked},
            "tools": tools,
            "available_tools": [name for name, item in tools.items() if item["ready"]],
            "errors": errors,
        }
        self._store(task_id, report)
        return report


__all__ = ["ExecutionReadinessService"]
