"""RealToolRuntime: builtin, Armory, custom argv, and MCP tool execution."""

from __future__ import annotations

import asyncio
import base64

import inspect
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

import httpx
from sqlalchemy import select

from mendicant.armory.catalog import TOOLS
from mendicant.db.models import AppSetting, Artifact, CustomTool, ToolExecution
from mendicant.db.tx import run_read_tx
from mendicant.evidence.artifacts import read_artifact_bytes
from mendicant.security.ssrf import UnsafeURLError, validate_outbound_url
from mendicant.tools.armory_argv import (
    armory_category_name,
    armory_safety_class,
    build_armory_argv,
    get_armory_spec,
)
from mendicant.tools.defs import ToolDef, ToolExecResult, sanitize_json_schema
from mendicant.tools.executors import (
    ExecutorResult,
    LocalExecutorDisabledError,
    LocalProcessExecutor,
    data_dir_for_session_factory,
    workspace_root_for,
)
from mendicant.tools.quarantine import filter_quarantined_defs
from mendicant.tools.readiness import ExecutionReadinessService

MAX_TRAFFIC_BODY_BYTES = 2 * 1024 * 1024
_SENSITIVE_HEADERS = {"authorization", "cookie", "set-cookie", "proxy-authorization", "x-api-key"}
_ORIGIN_BOUND_HEADERS = _SENSITIVE_HEADERS - {"set-cookie"}
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z0-9_]+)\}")


def _http_origin(value: str) -> tuple[str, str, int | None]:
    parsed = urlsplit(value)
    scheme = parsed.scheme.lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None:
        port = 443 if scheme == "https" else 80 if scheme == "http" else None
    return scheme, (parsed.hostname or "").lower(), port


def _executor_adapter(sandbox_client: Any) -> Any:
    class _SandboxExecutor:
        async def which(self, binary: str) -> bool:
            if hasattr(sandbox_client, "which"):
                res = sandbox_client.which(binary)
                return bool(await res) if inspect.isawaitable(res) else bool(res)
            return True

        async def run_argv(self, argv: list[str], **kwargs: Any) -> ExecutorResult:
            if "cancel_event" in kwargs and not _callable_accepts_kw(getattr(sandbox_client, "run_argv", None), "cancel_event"):
                kwargs.pop("cancel_event", None)
            if hasattr(sandbox_client, "run_argv"):
                res = await sandbox_client.run_argv(argv, **kwargs)
                if isinstance(res, ExecutorResult):
                    return res
                if isinstance(res, dict):
                    return ExecutorResult(
                        argv=argv,
                        exit_code=res.get("exit_code", 0),
                        stdout=str(res.get("stdout") or "").encode() if isinstance(res.get("stdout"), str) else res.get("stdout", b""),
                        stderr=str(res.get("stderr") or "").encode() if isinstance(res.get("stderr"), str) else res.get("stderr", b""),
                        duration_ms=float(res.get("duration_ms") or 0.0),
                        timed_out=bool(res.get("timed_out")),
                        truncated=bool(res.get("truncated")),
                    )
            raise RuntimeError("sandbox_client does not expose run_argv")

    return _SandboxExecutor()


def substitute_argv_template(template: list[str], values: dict[str, Any]) -> list[str]:
    """Substitute `{param}` placeholders into argv tokens without shell parsing."""
    out: list[str] = []
    for token in template:
        token_str = str(token)

        def _repl(match: re.Match[str]) -> str:
            key = match.group(1)
            val = values.get(key)
            return str(val) if val is not None else ""

        out.append(_PLACEHOLDER_RE.sub(_repl, token_str))
    return out


def _callable_accepts_kw(fn: Any, kw: str) -> bool:
    if fn is None:
        return False
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.kind == inspect.Parameter.VAR_KEYWORD or p.name == kw:
            return True
    return False


async def _check_argv_scope(argv: list[str], scope_check: Callable | None) -> str | None:
    """F-01 execution-layer backstop for custom/Armory tool argv.

    Checks EVERY target-like token in the final argv against ``scope_check`` --
    http(s) URLs, IPv4/IPv6 literals (including hex/decimal encodings), CIDRs,
    host:port pairs, and common-TLD bare domains -- not just URLs, so a custom
    tool classified ``local_write`` cannot reach out-of-scope targets at the
    execution layer. Reuses the gate's ``_token_to_targets`` extraction so the
    two layers agree on what counts as a target; file-extension arguments
    (results.txt, scan.json, ...) are not treated as domains. Same
    ``scope_blocked`` failure mode as the URL-only check it replaces.
    """
    if scope_check is None:
        return None
    import re as _re

    from mendicant.tools.policy_gate import _token_to_targets

    _IPV4_CIDR_RE = _re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}/\d{1,2}$")

    def _looks_like_cidr(bare: str) -> bool:
        if _IPV4_CIDR_RE.fullmatch(bare):
            return True
        # IPv6 CIDR: hex/colon charset, at least two colons, trailing /prefix.
        return (
            ":" in bare
            and bare.count(":") >= 2
            and _re.fullmatch(r"[0-9a-fA-F:/]+", bare)
            and bare.rsplit("/", 1)[-1].isdigit()
        )

    async def _check(value: str) -> bool:
        val = scope_check(value)
        if inspect.isawaitable(val):
            val = await val
        return bool(val)

    for tok in argv[1:]:
        bare = tok.strip().strip("'\"`(),;")
        # 1) http(s) URLs embedded in, or constituting, the token.
        candidates = _re.findall(r"https?://[^\s'\"<>|\\`]+", tok)
        if not candidates and tok.startswith(("http://", "https://")):
            candidates = [tok]
        for u in candidates:
            u = u.rstrip("),.;]")
            if not await _check(u):
                return u
        # 2) CIDR literals (scope.allows understands networks).
        if _looks_like_cidr(bare):
            if not await _check(bare):
                return bare
        # 3) Target-like tokens: IP literals (all encodings), host:port pairs,
        #    and common-TLD bare domains.
        for t in _token_to_targets(tok, allow_bare_domain=True, common_tld_only=True):
            if not await _check(t):
                return t
    return None


class RealToolRuntime:
    """Execute normalized tools using injected executor or local dev executor.

    Default `allow_local_executor=False` never touches the host process table or
    filesystem through bash/custom/Armory execution. Per-engagement cwd roots live
    at `<db_dir>/workspaces/<task_id>` (`_standalone` when task_id is None), matching
    the workspace API. Only `metadata['traffic'][i]['req_body_bytes'/'res_body_bytes']`
    in returned Python objects may hold raw bytes; ToolGate strips them into body
    artifacts before any JSON persistence.
    """

    def __init__(
        self,
        session_factory,
        *,
        executor: Any | None = None,
        allow_local_executor: bool = False,
        workspace_root: Path | None = None,
        artifact_root: Path | None = None,
        sandbox_client: Any | None = None,
        sandbox_router: Any | None = None,
        mcp_manager: Any | None = None,
        armory_tools: list[str] | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.data_dir = data_dir_for_session_factory(session_factory)
        self.workspace_root = Path(workspace_root).resolve() if workspace_root else workspace_root_for(None, self.data_dir)
        self.artifact_root = artifact_root
        self.allow_local_executor = bool(allow_local_executor)
        self.mcp_manager = mcp_manager
        self.armory_tools = list(armory_tools) if armory_tools is not None else None
        self.sandbox_router = sandbox_router
        self._readiness_cache: dict[str, dict[str, Any]] = {}
        self.readiness = ExecutionReadinessService(self)
        if executor is not None:
            self.executor = executor
        elif sandbox_client is not None:
            self.executor = _executor_adapter(sandbox_client)
        else:
            self.executor = LocalProcessExecutor(
                allow_local=allow_local_executor,
                workspace_root=self.data_dir / "workspaces",
            )

    def _ws_root(self, engagement_id: str | None) -> Path:
        return workspace_root_for(engagement_id, self.data_dir)

    async def _executor_cwd(self, ws_root: Path) -> Path | None:
        exec_root = getattr(self.executor, "workspace_root", None)
        if exec_root is not None:
            try:
                if ws_root.resolve().is_relative_to(Path(exec_root).resolve()):
                    return ws_root
            except (OSError, ValueError):
                pass
            return None
        return ws_root

    def _executor_for_task(self, engagement_id: str | None) -> tuple[Any, bool]:
        """Return (executor, is_sandbox_bound). Never falls back to host execution in sandbox mode."""
        router = self.sandbox_router
        if router is not None and bool(getattr(router, "enabled", False)):
            if not engagement_id:
                raise RuntimeError("sandbox execution requires an engagement/task context")
            ex = router.executor_for(str(engagement_id))
            if inspect.isawaitable(ex):
                raise RuntimeError("sandbox router executor_for must be synchronous")
            return ex, True
        return self.executor, False

    def _builtin_defs(self) -> list[ToolDef]:
        return [
            ToolDef(
                name="bash",
                description="Run a shell command in the task execution environment",
                category="shell",
                safety_class="active_recon",
                input_schema={
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "timeout_s": {"type": "number"},
                    },
                    "required": ["command"],
                },
                trust="builtin",
                target_fields=["target", "host", "url"],
            ),
            ToolDef(
                name="http_request",
                description="Send an HTTP request to an in-scope URL and capture traffic",
                category="http",
                safety_class="active_recon",
                input_schema={
                    "type": "object",
                    "properties": {
                        "url": {"type": "string"},
                        "method": {"type": "string", "default": "GET"},
                        "headers": {"type": "object"},
                        "body": {"type": "string"},
                        "json_body": {"type": "object"},
                        "timeout_s": {"type": "number"},
                    },
                    "required": ["url"],
                },
                trust="builtin",
                target_fields=["url"],
            ),
            ToolDef(
                name="read_artifact",
                description="Read stored evidence bytes by artifact_id",
                category="evidence",
                safety_class="passive",
                input_schema={
                    "type": "object",
                    "properties": {"artifact_id": {"type": "string"}},
                    "required": ["artifact_id"],
                },
                is_read_only=True,
                low_impact=True,
                trust="builtin",
            ),
            ToolDef(
                name="write_artifact",
                description="Write a text file inside the task workspace root",
                category="workspace",
                safety_class="local_write",
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["path", "content"],
                },
                trust="builtin",
            ),
        ]

    async def _custom_rows(self) -> list[CustomTool]:
        async def _q(session):
            return list(
                (await session.execute(select(CustomTool).where(CustomTool.enabled.is_(True)))).scalars()
            )

        return await run_read_tx(self.session_factory, _q)

    async def _block_unreviewed_setting(self) -> bool:
        async def _q(session):
            row = await session.get(AppSetting, "block_unreviewed_skills")
            return row

        row = await run_read_tx(self.session_factory, _q)
        if row is not None and isinstance(row.value_json, dict):
            return bool(row.value_json.get("v", False))
        return False

    async def list_tool_defs(
        self,
        *,
        engagement_id: str | None = None,
        allowed_categories: list[str] | None = None,
        include_quarantined: bool = False,
        apply_readiness: bool = True,
    ) -> list[ToolDef]:
        defs = self._builtin_defs()
        custom_rows = await self._custom_rows()
        for row in custom_rows:
            from mendicant.tools.policy_gate import CATEGORY_POLICY_CLASS

            # F-01: unmapped/unknown custom categories default to active_recon
            # (fail-closed). Classifying custom tools as local_write let them
            # skip the gate-level scope check on bare IPs/targets.
            scls = CATEGORY_POLICY_CLASS.get(str(row.category or "").strip().lower()) or "active_recon"
            defs.append(
                ToolDef(
                    name=f"custom__{row.name}",
                    description=row.description,
                    category=row.category,
                    safety_class=scls,
                    input_schema=sanitize_json_schema(row.input_schema),
                    is_read_only=False,
                    low_impact=scls in ("passive", "active_recon", "local_write"),
                    trust="unreviewed",
                    target_fields=["target", "host", "url"],
                )
            )
        selected_armory = None
        if self.armory_tools is not None:
            wanted = set(self.armory_tools)
            selected_armory = [s for s in TOOLS if s.id in wanted]
        else:
            selected_armory = list(TOOLS)
        for spec in selected_armory:
            # F-07: always pass spec.id so the per-tool overrides
            # (katana/tlsx/amass/dnsrecon/dnsenum/fierce -> active_recon)
            # apply to the exposed tool definition, not just the category.
            armory_sc = armory_safety_class(spec.category_id, tool_id=spec.id)
            defs.append(
                ToolDef(
                    name=f"armory__{spec.id}",
                    description=f"{spec.description} Pass `argv` as a list of literal CLI arguments (no shell).",
                    category=spec.category_id,
                    safety_class=armory_sc,
                    input_schema={
                        "type": "object",
                        "properties": {
                            "argv": {"type": "array", "items": {"type": "string"}},
                            "target": {"type": "string"},
                            "url": {"type": "string"},
                            "timeout_s": {"type": "number"},
                        },
                    },
                    # F-07: Armory tools that actively touch targets
                    # (active_recon/high_impact) are not low-impact, so recon
                    # mode gates them through approval; genuine passive
                    # third-party OSINT (subfinder, whois, ...) stays
                    # low-impact. The always_ask_categories / active_recon
                    # labels apply on top of this in every mode.
                    low_impact=armory_sc == "passive",
                    trust="unreviewed",
                    target_fields=["target", "url", "host", "ip", "rhost"],
                )
            )
        if self.mcp_manager is not None:
            try:
                mcp_defs = await self.mcp_manager.list_available_tools()
                defs.extend(mcp_defs)
            except Exception:
                pass
        if apply_readiness:
            report = self.readiness.cached(engagement_id)
            orch = self.sandbox_router
            has_live_sandbox = bool(
                engagement_id
                and orch is not None
                and getattr(orch, "enabled", False)
                and orch.info_for(str(engagement_id))
            )
            local_probe = orch is None or not getattr(orch, "enabled", False)
            if report is None or (local_probe and not report.get("sandbox", {}).get("live_checked")):
                report = await self.readiness.inspect(
                    engagement_id,
                    provision=False,
                    live=bool(has_live_sandbox or local_probe),
                )
            readiness_tools = report.get("tools") or {}
            executor_ready = bool((readiness_tools.get("bash") or {}).get("ready"))
            filtered: list[ToolDef] = []
            for definition in defs:
                if definition.name in ("bash", "sandbox__bash"):
                    available = bool((readiness_tools.get("bash") or {}).get("ready"))
                elif definition.name in ("http_request", "http__request"):
                    available = bool((readiness_tools.get("http_request") or {}).get("ready"))
                elif definition.name.startswith("armory__"):
                    available = bool((readiness_tools.get(definition.name[len("armory__"):]) or {}).get("ready"))
                elif definition.name.startswith("custom__"):
                    available = executor_ready
                else:
                    available = True
                if available:
                    filtered.append(definition)
            defs = filtered
        if allowed_categories is not None:
            allowed = set(allowed_categories)
            core_names = {"bash", "sandbox__bash", "http_request", "read_artifact", "write_artifact"}
            defs = [d for d in defs if d.name in core_names or d.category in allowed]
        if include_quarantined:
            return defs
        block_unreviewed = await self._block_unreviewed_setting()
        return await filter_quarantined_defs(
            self.session_factory, defs, block_unreviewed=block_unreviewed
        )

    async def get_tool_def(
        self,
        name: str,
        *,
        engagement_id: str | None = None,
        apply_readiness: bool = False,
    ) -> ToolDef | None:
        if not apply_readiness:
            for d in self._builtin_defs():
                if d.name == name:
                    return d
        for d in await self.list_tool_defs(
            engagement_id=engagement_id,
            apply_readiness=apply_readiness,
        ):
            if d.name == name or d.namespaced_name == name:
                return d
        return None

    async def execute(
        self,
        name: str,
        args: dict[str, Any] | None = None,
        *,
        engagement_id: str | None = None,
        intent_id: str | None = None,
        session_id: str | None = None,
        tool_execution_id: str | None = None,
        timeout_s: float | None = None,
        scope_check: Callable | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> ToolExecResult:
        args = dict(args or {})
        start = time.monotonic()
        if cancel_event is not None and cancel_event.is_set():
            return ToolExecResult(output="Execution cancelled before start", exit_code=None, exit_status="interrupted")
        try:
            if name in ("bash", "sandbox__bash"):
                return await self._exec_bash(args, engagement_id, timeout_s, scope_check=scope_check, cancel_event=cancel_event)
            if name in ("http_request", "http__request"):
                return await self._exec_http(
                    args,
                    scope_check,
                    timeout_s,
                    engagement_id=engagement_id,
                    cancel_event=cancel_event,
                )
            if name == "read_artifact":
                return await self._exec_read_artifact(args, engagement_id)
            if name == "write_artifact":
                return self._exec_write_artifact(args, engagement_id)
            if name.startswith("mcp__"):
                if cancel_event is not None and cancel_event.is_set():
                    return ToolExecResult(output="Execution cancelled", exit_code=None, exit_status="interrupted")
                if self.mcp_manager is None:
                    return ToolExecResult(
                        output="MCP manager not attached",
                        exit_code=1,
                        exit_status="error",
                        duration_ms=(time.monotonic() - start) * 1000.0,
                    )
                call = getattr(self.mcp_manager, "call_tool_namespaced", None) or getattr(
                    self.mcp_manager, "call_tool_for_name"
                )
                res = call(name, args, timeout_s=timeout_s)
                return await res if inspect.isawaitable(res) else res
            if name.startswith("armory__"):
                return await self._exec_armory(
                    name[len("armory__") :], args, engagement_id, timeout_s, scope_check=scope_check, cancel_event=cancel_event
                )
            custom_name = name[len("custom__") :] if name.startswith("custom__") else name
            custom_row = await self._find_custom(custom_name)
            if custom_row is not None:
                return await self._exec_custom(
                    custom_row, args, engagement_id, timeout_s, scope_check=scope_check, cancel_event=cancel_event
                )
            return ToolExecResult(
                output=f"Unknown tool: {name}", exit_code=1, exit_status="error"
            )
        except LocalExecutorDisabledError as exc:
            return ToolExecResult(
                output=str(exc), exit_code=None, exit_status="error", metadata={"executor_disabled": True}
            )
        except (httpx.TimeoutException, asyncio.TimeoutError):
            return ToolExecResult(
                output="Target HTTP request timed out",
                exit_code=None,
                exit_status="timeout",
                duration_ms=(time.monotonic() - start) * 1000.0,
                timed_out=True,
                metadata={"timeout_layer": "target_http"},
            )
        except Exception as exc:
            from mendicant.security.redaction import redact_text

            return ToolExecResult(
                output=f"Tool execution failed: {redact_text(str(exc))}",
                exit_code=1,
                exit_status="error",
                duration_ms=(time.monotonic() - start) * 1000.0,
            )

    async def _require_ready(self, tool_id: str, engagement_id: str | None) -> ToolExecResult | None:
        report = self.readiness.cached(engagement_id)
        if report is None or not report.get("sandbox", {}).get("live_checked"):
            report = await self.readiness.inspect(engagement_id, provision=False, live=True)
        item = (report.get("tools") or {}).get(tool_id) or {}
        if item.get("ready"):
            return None
        reason = str(item.get("reason") or "executor_not_ready")
        disabled = any(
            error.get("code") == "sandbox_orchestrator_not_configured"
            for error in report.get("errors") or []
            if isinstance(error, dict)
        )
        message = (
            f"tool binary not installed in selected execution environment: {tool_id}"
            if reason == "executable_not_found"
            else f"Tool unavailable in selected execution environment: {reason}"
        )
        return ToolExecResult(
            output=message,
            exit_code=None,
            exit_status="error",
            metadata={
                "executor_not_ready": True,
                "executor_disabled": disabled,
                "readiness_reason": reason,
                "executor_type": report.get("executor_type"),
                "image": report.get("image"),
                "image_digest": report.get("image_digest"),
            },
        )

    async def _exec_bash(
        self,
        args: dict,
        engagement_id: str | None,
        timeout_s: float | None,
        *,
        scope_check: Callable | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> ToolExecResult:
        command = args.get("command") or args.get("cmd")
        if not command or not isinstance(command, str):
            return ToolExecResult(output="bash requires non-empty command", exit_code=2, exit_status="error")
        not_ready = await self._require_ready("bash", engagement_id)
        if not_ready is not None:
            return not_ready
        eff_timeout = timeout_s if timeout_s is not None else args.get("timeout_s", 120.0)
        try:
            eff_timeout = min(600.0, max(1.0, float(eff_timeout)))
        except (TypeError, ValueError):
            eff_timeout = 120.0
        if await self._scope_allows_bash_urls(command, scope_check) is False:
            return ToolExecResult(
                output="Blocked by scope: out-of-scope URL in command",
                exit_code=None,
                exit_status="blocked",
                metadata={"scope_blocked": True},
            )
        ex, is_sandbox = self._executor_for_task(engagement_id)
        ws_root = self._ws_root(engagement_id)
        cwd = Path("/workspace") if is_sandbox else await self._executor_cwd(ws_root)
        run_kw: dict[str, Any] = {
            "cwd": cwd,
            "timeout_s": eff_timeout,
            "max_output_bytes": 40 * 1024 * 1024,
            "shell": False,
        }
        if cancel_event is not None and _callable_accepts_kw(ex.run_argv, "cancel_event"):
            run_kw["cancel_event"] = cancel_event
        er: ExecutorResult = await ex.run_argv(["/bin/sh", "-c", command], **run_kw)
        stdout_text = er.stdout.decode("utf-8", errors="replace")
        stderr_text = er.stderr.decode("utf-8", errors="replace")
        output = stdout_text
        if stderr_text:
            output += ("\n" if output and not output.endswith("\n") else "") + "[stderr]\n" + stderr_text
        raw = er.stdout + (b"\n--- stderr ---\n" + er.stderr if er.stderr else b"")
        status = (
            "interrupted"
            if getattr(er, "cancelled", False)
            else ("timeout" if er.timed_out else ("success" if er.exit_code == 0 else "error"))
        )
        return ToolExecResult(
            output=output,
            raw_output=raw,
            exit_code=er.exit_code,
            exit_status=status,
            duration_ms=er.duration_ms,
            timed_out=er.timed_out,
            metadata={"stdout_bytes": len(er.stdout), "stderr_bytes": len(er.stderr), "truncated": er.truncated},
        )

    async def _scope_allows(self, scope_check: Callable | None, target: str) -> bool:
        if scope_check is None:
            return True
        try:
            val = scope_check(target)
            if inspect.isawaitable(val):
                val = await val
            return bool(val)
        except Exception:
            return False

    async def _scope_allows_bash_urls(self, command: str, scope_check: Callable | None) -> bool:
        if scope_check is None or not command:
            return True
        import re as _re

        for m in _re.findall(r"https?://[^\s'\"<>|\\`]+", command):
            u = m.rstrip("),.;]")
            if not await self._scope_allows(scope_check, u):
                return False
        return True

    async def _scope_diagnostics(
        self,
        engagement_id: str | None,
        url: str,
        *,
        denial_layer: str,
        reason: str,
        redirect_hop: int,
    ) -> dict[str, Any]:
        parsed = urlsplit(url)
        default_port = 443 if parsed.scheme == "https" else 80
        diagnostics: dict[str, Any] = {
            "denial_layer": denial_layer,
            "reason": reason[:500],
            "host": (parsed.hostname or "")[:255],
            "port": parsed.port or default_port,
            "redirect_hop": redirect_hop,
        }
        orch = self.sandbox_router
        if engagement_id and orch is not None and getattr(orch, "enabled", False):
            info = orch.info_for(str(engagement_id)) or {}
            if info.get("policy_revision") is not None:
                diagnostics["policy_revision"] = int(info["policy_revision"])
            getter = getattr(orch, "scope_diagnostics", None)
            if getter is not None:
                try:
                    extra = await getter(str(engagement_id))
                    if isinstance(extra, dict):
                        diagnostics.update(extra)
                except Exception:
                    pass
        return diagnostics

    async def _exec_http_sandbox(
        self,
        args: dict,
        scope_check: Callable | None,
        timeout_s: float | None,
        *,
        engagement_id: str,
        cancel_event: asyncio.Event | None,
    ) -> ToolExecResult:
        url = str(args.get("url") or "").strip()
        method = str(args.get("method") or "GET").upper()
        timeout = min(300.0, max(1.0, float(timeout_s if timeout_s is not None else args.get("timeout_s", 30.0) or 30.0)))
        headers: dict[str, str] = {}
        for key, value in (args.get("headers") or {}).items():
            if str(key).lower() not in ("host", "content-length", "connection", "transfer-encoding"):
                headers[str(key)] = str(value)
        body_bytes: bytes | None = None
        req_truncated = False
        if args.get("json_body") is not None:
            body_bytes = json.dumps(args["json_body"]).encode("utf-8")
            if not any(key.lower() == "content-type" for key in headers):
                headers["Content-Type"] = "application/json"
        elif args.get("body") is not None:
            raw_body = args["body"]
            body_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else bytes(raw_body)
        if body_bytes is not None and len(body_bytes) > MAX_TRAFFIC_BODY_BYTES:
            body_bytes = body_bytes[:MAX_TRAFFIC_BODY_BYTES]
            req_truncated = True

        traffic: list[dict[str, Any]] = []
        current_url = url
        current_method = method
        start = time.monotonic()
        final_status = 0
        final_reason = ""
        final_body = b""
        final_headers: dict[str, str] = {}
        final_truncated = False

        for hop in range(6):
            try:
                validate_outbound_url(current_url, allow_private=True, allow_loopback=True, resolve_dns=False)
            except UnsafeURLError as exc:
                diagnostics = await self._scope_diagnostics(
                    engagement_id, current_url, denial_layer="url_validation", reason=str(exc), redirect_hop=hop
                )
                return ToolExecResult(
                    output=f"Blocked unsafe URL: {exc}", exit_code=None, exit_status="blocked",
                    duration_ms=(time.monotonic() - start) * 1000.0,
                    metadata={
                        "scope_blocked": True,
                        "diagnostics": diagnostics,
                        "traffic": traffic,
                        "traffic_recorded_by_proxy": True,
                    },
                )
            if not await self._scope_allows(scope_check, current_url):
                reason = "redirect_out_of_scope" if hop else "target_out_of_scope"
                diagnostics = await self._scope_diagnostics(
                    engagement_id, current_url, denial_layer="scope_policy", reason=reason, redirect_hop=hop
                )
                return ToolExecResult(
                    output=f"Redirect blocked by scope: {current_url}" if hop else f"Target blocked by scope: {current_url}",
                    exit_code=None, exit_status="blocked", duration_ms=(time.monotonic() - start) * 1000.0,
                    metadata={
                        "scope_blocked": True,
                        "redirect_blocked": bool(hop),
                        "diagnostics": diagnostics,
                        "traffic": traffic,
                        "traffic_recorded_by_proxy": True,
                    },
                )

            if cancel_event is not None and cancel_event.is_set():
                return ToolExecResult(output="HTTP request cancelled", exit_code=None, exit_status="interrupted")
            payload = {
                "url": current_url,
                "method": current_method,
                "headers": headers,
                "body_b64": base64.b64encode(body_bytes).decode("ascii") if body_bytes is not None else None,
                "timeout_s": timeout,
            }
            response = await self.sandbox_router.execute_http(
                engagement_id,
                payload,
                timeout_s=timeout,
            )
            if response.get("timed_out"):
                return ToolExecResult(
                    output="Target HTTP request timed out", exit_code=None, exit_status="timeout",
                    duration_ms=float(response.get("duration_ms") or ((time.monotonic() - start) * 1000.0)),
                    timed_out=True,
                    metadata={"timeout_layer": "target_http", "traffic": traffic, "traffic_recorded_by_proxy": True},
                )

            status = int(response.get("status_code") or 0)
            res_headers = {str(k): str(v) for k, v in (response.get("headers") or {}).items()}
            res_body = base64.b64decode(response.get("body_b64") or "")
            res_truncated = bool(response.get("truncated"))
            parsed = urlsplit(current_url)
            default_port = 443 if parsed.scheme == "https" else 80
            host_part = parsed.hostname or ""
            path_q = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
            safe_req_headers = {
                key: ("<redacted>" if key.lower() in _SENSITIVE_HEADERS else value)
                for key, value in headers.items()
            }
            safe_res_headers = {
                key: ("<redacted>" if key.lower() in _SENSITIVE_HEADERS else value)
                for key, value in res_headers.items()
            }
            traffic.append({
                "method": current_method,
                "scheme": parsed.scheme,
                "host": host_part,
                "port": parsed.port or default_port,
                "path": path_q,
                "status_code": status,
                "req_headers": safe_req_headers,
                "res_headers": safe_res_headers,
                "req_body_bytes": body_bytes or b"",
                "res_body_bytes": res_body,
                "req_truncated": req_truncated,
                "res_truncated": res_truncated,
                "duration_ms": float(response.get("duration_ms") or 0.0),
                "url": current_url,
                "recording_source": "task_proxy",
            })
            proxy_denial = response.get("proxy_denial")
            if status == 403 and isinstance(proxy_denial, dict):
                diagnostics = await self._scope_diagnostics(
                    engagement_id, current_url, denial_layer="recording_proxy",
                    reason=str(proxy_denial.get("reason") or proxy_denial.get("code") or "proxy_scope_denied"),
                    redirect_hop=hop,
                )
                diagnostics.update({
                    "reason": str(proxy_denial.get("reason") or diagnostics["reason"])[:500],
                    "host": str(proxy_denial.get("host") or diagnostics["host"])[:255],
                    "port": int(proxy_denial.get("port") or diagnostics["port"]),
                    "proxy_scope_snapshot_version": proxy_denial.get("scope_snapshot_version"),
                    "last_block": (response.get("listener") or {}).get("last_block"),
                })
                return ToolExecResult(
                    output=f"Blocked by task recording proxy: {current_url}", exit_code=None, exit_status="blocked",
                    duration_ms=(time.monotonic() - start) * 1000.0,
                    metadata={
                        "scope_blocked": True, "diagnostics": diagnostics, "traffic": traffic,
                        "traffic_recorded_by_proxy": True,
                    },
                )
            location = next((value for key, value in res_headers.items() if key.lower() == "location"), None)
            if status in (301, 302, 303, 307, 308) and location and hop < 5:
                next_url = urljoin(current_url, location)
                if _http_origin(next_url) != _http_origin(current_url):
                    # Manual redirects must preserve httpx's cross-origin credential boundary.
                    headers = {
                        key: value for key, value in headers.items()
                        if key.lower() not in _ORIGIN_BOUND_HEADERS
                    }
                current_url = next_url
                if status == 303 and current_method not in ("GET", "HEAD"):
                    current_method = "GET"
                    body_bytes = None
                    headers = {key: value for key, value in headers.items() if key.lower() != "content-type"}
                continue
            final_status = status
            final_reason = str(response.get("reason") or "")
            final_body = res_body
            final_headers = res_headers
            final_truncated = res_truncated
            break

        masked_headers = {
            key: ("<redacted>" if key.lower() in _SENSITIVE_HEADERS else value)
            for key, value in final_headers.items()
        }
        preview_headers = "\n".join(f"{key}: {value}" for key, value in masked_headers.items())
        body_text = final_body.decode("utf-8", errors="replace")
        if len(body_text) > 24000:
            body_text = body_text[:24000] + "\n...[response preview truncated]...\n"
        return ToolExecResult(
            output=f"HTTP/{final_status} {final_reason}\n{preview_headers}\n\n{body_text}",
            raw_output=final_body,
            exit_code=0,
            exit_status="success",
            duration_ms=(time.monotonic() - start) * 1000.0,
            metadata={
                "traffic": traffic,
                "traffic_recorded_by_proxy": True,
                "status_code": final_status,
                "truncated": final_truncated,
            },
        )

    async def _exec_http(
        self,
        args: dict,
        scope_check: Callable | None,
        timeout_s: float | None,
        *,
        engagement_id: str | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> ToolExecResult:
        not_ready = await self._require_ready("http_request", engagement_id)
        if not_ready is not None:
            return not_ready
        _executor, is_sandbox = self._executor_for_task(engagement_id)
        if is_sandbox:
            return await self._exec_http_sandbox(
                args,
                scope_check,
                timeout_s,
                engagement_id=str(engagement_id),
                cancel_event=cancel_event,
            )
        timeout = float(timeout_s if timeout_s is not None else args.get("timeout_s", 30.0) or 30.0)
        timeout = min(300.0, max(1.0, timeout))
        # Bound the complete local/custom redirect and streaming operation, not
        # only individual socket reads. The public executor maps this to timeout.
        return await asyncio.wait_for(
            self._exec_http_local(
                args,
                scope_check,
                timeout,
                engagement_id=engagement_id,
                cancel_event=cancel_event,
            ),
            timeout=timeout,
        )

    async def _exec_http_local(
        self,
        args: dict,
        scope_check: Callable | None,
        timeout_s: float | None,
        *,
        engagement_id: str | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> ToolExecResult:
        url = str(args.get("url") or "").strip()
        method = str(args.get("method") or "GET").upper()
        timeout = float(timeout_s if timeout_s is not None else args.get("timeout_s", 30.0) or 30.0)
        timeout = min(300.0, max(1.0, timeout))
        raw_headers = args.get("headers") or {}
        headers: dict[str, str] = {}
        if isinstance(raw_headers, dict):
            for k, v in raw_headers.items():
                kl = str(k).lower()
                if kl in ("host", "content-length", "connection", "transfer-encoding"):
                    continue
                headers[str(k)] = str(v)
        body_bytes: bytes | None = None
        req_truncated = False
        if args.get("json_body") is not None:
            body_bytes = json.dumps(args["json_body"]).encode("utf-8")
            if not any(k.lower() == "content-type" for k in headers):
                headers["Content-Type"] = "application/json"
        elif args.get("body") is not None:
            raw_b = args["body"]
            body_bytes = raw_b.encode("utf-8") if isinstance(raw_b, str) else bytes(raw_b)
        if body_bytes is not None and len(body_bytes) > MAX_TRAFFIC_BODY_BYTES:
            body_bytes = body_bytes[:MAX_TRAFFIC_BODY_BYTES]
            req_truncated = True

        traffic: list[dict] = []
        current_url = url
        current_method = method
        start = time.monotonic()
        masked_res_headers: dict[str, str] = {}
        final_status = 0
        final_reason = ""
        final_body = b""
        final_res_truncated = False

        # H-01: trust_env=False so ambient HTTP_PROXY/ALL_PROXY (or a hostile
        # SSL_CERT_FILE/REQUESTS_CA_BUNDLE) cannot redirect or intercept the
        # assessment HTTP tool's outbound traffic.
        async with httpx.AsyncClient(follow_redirects=False, timeout=timeout, trust_env=False) as client:
            for hop in range(6):
                try:
                    validate_outbound_url(current_url, allow_private=True, allow_loopback=True, resolve_dns=False)
                except UnsafeURLError as exc:
                    diagnostics = await self._scope_diagnostics(
                        engagement_id, current_url, denial_layer="url_validation", reason=str(exc), redirect_hop=hop
                    )
                    return ToolExecResult(
                        output=f"Blocked unsafe URL: {exc}",
                        exit_code=None,
                        exit_status="blocked",
                        duration_ms=(time.monotonic() - start) * 1000.0,
                        metadata={"scope_blocked": True, "diagnostics": diagnostics, "traffic": traffic},
                    )
                if not await self._scope_allows(scope_check, current_url):
                    reason = "redirect_out_of_scope" if hop else "target_out_of_scope"
                    diagnostics = await self._scope_diagnostics(
                        engagement_id, current_url, denial_layer="scope_policy", reason=reason, redirect_hop=hop
                    )
                    return ToolExecResult(
                        output=f"Redirect blocked by scope: {current_url}" if hop else f"Target blocked by scope: {current_url}",
                        exit_code=None,
                        exit_status="blocked",
                        duration_ms=(time.monotonic() - start) * 1000.0,
                        metadata={"scope_blocked": True, "redirect_blocked": bool(hop), "diagnostics": diagnostics, "traffic": traffic},
                    )
                hop_start = time.monotonic()
                async with client.stream(
                    current_method,
                    current_url,
                    headers=headers,
                    content=body_bytes if current_method not in ("GET", "HEAD") else None,
                ) as resp:
                    status = int(resp.status_code)
                    res_headers = {str(k): str(v) for k, v in resp.headers.items()}
                    res_body_parts: list[bytes] = []
                    res_len = 0
                    res_trunc = False
                    async for chunk in resp.aiter_bytes():
                        if res_len >= MAX_TRAFFIC_BODY_BYTES:
                            res_trunc = True
                            break
                        room = MAX_TRAFFIC_BODY_BYTES - res_len
                        take = chunk[:room]
                        res_body_parts.append(take)
                        res_len += len(take)
                        if len(take) < len(chunk):
                            res_trunc = True
                            break
                    if res_trunc:
                        await resp.aclose()
                    res_body = b"".join(res_body_parts)
                    hop_ms = (time.monotonic() - hop_start) * 1000.0
                    parsed = urlsplit(current_url)
                    default_port = 443 if parsed.scheme == "https" else 80
                    host_part = parsed.hostname or ""
                    netloc = host_part if ":" not in host_part else f"[{host_part}]"
                    path_q = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
                    req_hdr_strings = {
                        str(k): ("<redacted>" if str(k).lower() in _SENSITIVE_HEADERS else str(v))
                        for k, v in headers.items()
                    }
                    safe_res_headers = {
                        str(k): ("<redacted>" if str(k).lower() in _SENSITIVE_HEADERS else str(v))
                        for k, v in res_headers.items()
                    }
                    traffic.append(
                        {
                            "method": current_method,
                            "scheme": parsed.scheme,
                            "host": host_part,
                            "port": parsed.port or default_port,
                            "path": path_q,
                            "status_code": status,
                            "req_headers": req_hdr_strings,
                            "res_headers": safe_res_headers,
                            "req_body_bytes": body_bytes or b"",
                            "res_body_bytes": res_body,
                            "req_truncated": req_truncated,
                            "res_truncated": res_trunc,
                            "duration_ms": hop_ms,
                            "url": current_url,
                            "netloc": netloc if (parsed.port or default_port) != default_port else netloc,
                        }
                    )
                    location = resp.headers.get("location")
                    if status in (301, 302, 303, 307, 308) and location and hop < 5:
                        next_url = urljoin(current_url, location)
                        if _http_origin(next_url) != _http_origin(current_url):
                            headers = {
                                key: value for key, value in headers.items()
                                if key.lower() not in _ORIGIN_BOUND_HEADERS
                            }
                        current_url = next_url
                        if status == 303 and current_method not in ("GET", "HEAD"):
                            current_method = "GET"
                            body_bytes = None
                            headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}
                        continue
                    final_status = status
                    final_reason = str(resp.reason_phrase or "")
                    final_body = res_body
                    final_res_truncated = res_trunc
                    masked_res_headers = {
                        k: ("<redacted>" if k.lower() in _SENSITIVE_HEADERS else v)
                        for k, v in res_headers.items()
                    }
                    break

        preview_headers = "\n".join(f"{k}: {v}" for k, v in masked_res_headers.items())
        body_text = final_body.decode("utf-8", errors="replace")
        if len(body_text) > 24000:
            body_text = body_text[:24000] + "\n...[response preview truncated]...\n"
        output = f"HTTP/{final_status} {final_reason}\n{preview_headers}\n\n{body_text}"
        result = ToolExecResult(
            output=output,
            raw_output=final_body,
            exit_code=0,
            exit_status="success",
            duration_ms=(time.monotonic() - start) * 1000.0,
            metadata={"traffic": traffic, "status_code": final_status, "truncated": final_res_truncated},
        )
        result.raw_output = final_body
        return result

    async def _exec_read_artifact(self, args: dict, engagement_id: str | None = None) -> ToolExecResult:
        aid = str(args.get("artifact_id") or "").strip()
        if not aid:
            return ToolExecResult(
                output="artifact_id is required", exit_code=2, exit_status="error",
                metadata={"retrieval_status": "error"},
            )

        async def _read(session):
            artifact = await session.get(Artifact, aid)
            if artifact is None or artifact.engagement_id != engagement_id:
                raise KeyError("artifact not found in current task")
            raw = await read_artifact_bytes(session, aid, artifact_root=self.artifact_root)
            source = (
                await session.execute(
                    select(ToolExecution)
                    .where(
                        ToolExecution.artifact_id == aid,
                        ToolExecution.tool_name != "read_artifact",
                        ToolExecution.engagement_id == engagement_id,
                    )
                    .order_by(ToolExecution.created_at.asc())
                    .limit(1)
                )
            ).scalars().first()
            source_outcome = None
            if source is not None:
                source_outcome = {
                    "source_tool_execution_id": source.id,
                    "source_exit_status": source.exit_status,
                    "source_exit_code": source.exit_code,
                    "source_timed_out": bool(source.timed_out),
                    "source_blocked_by_scope": bool(source.blocked_by_scope),
                }
            return raw, source_outcome

        try:
            raw, source = await run_read_tx(self.session_factory, _read)
        except Exception:
            return ToolExecResult(
                output="Artifact retrieval failed: artifact is not readable",
                exit_code=1,
                exit_status="error",
                metadata={"artifact_id": aid, "retrieval_status": "error"},
            )
        text = raw.decode("utf-8", errors="replace")
        preview = text if len(text) <= 24000 else text[:12000] + f"\n...[artifact_id={aid}]...\n" + text[-12000:]
        if source is None:
            diagnostic = "Artifact retrieval succeeded; no source execution is linked to this artifact."
            source = {
                "source_tool_execution_id": None,
                "source_exit_status": None,
                "source_exit_code": None,
                "source_timed_out": None,
                "source_blocked_by_scope": None,
            }
        else:
            diagnostic = (
                f"Artifact retrieval succeeded; source execution {source['source_tool_execution_id']} "
                f"ended {source['source_exit_status']} "
                f"(exit_code={source['source_exit_code']}, timed_out={source['source_timed_out']}, "
                f"blocked_by_scope={source['source_blocked_by_scope']}). "
                "Retrieval does not change that outcome."
            )
        return ToolExecResult(
            output=f"{diagnostic}\n\n{preview}",
            raw_output=raw,
            exit_code=0,
            exit_status="success",
            metadata={
                "artifact_id": aid,
                "reuse_artifact_id": aid,
                "retrieval_status": "success",
                **source,
            },
        )

    def _exec_write_artifact(self, args: dict, engagement_id: str | None) -> ToolExecResult:
        rel = str(args.get("path") or "").strip()
        content = args.get("content")
        if not rel or Path(rel).is_absolute():
            return ToolExecResult(output="path must be a non-empty relative path", exit_code=2, exit_status="error")
        root = self._ws_root(engagement_id)
        target = (root / rel).resolve()
        parts = Path(rel).parts
        if not target.is_relative_to(root.resolve()) or (parts and parts[0] == ".artifacts"):
            return ToolExecResult(output="path escapes workspace or touches protected .artifacts", exit_code=1, exit_status="error")
        target.parent.mkdir(parents=True, exist_ok=True)
        data = str(content if content is not None else "").encode("utf-8")
        target.write_bytes(data)
        os.chmod(target, 0o640)
        return ToolExecResult(output=f"Wrote {rel} ({len(data)} bytes)", raw_output=data, exit_code=0, exit_status="success")

    async def _find_custom(self, name: str) -> CustomTool | None:
        async def _q(session):
            return (
                await session.execute(
                    select(CustomTool).where(CustomTool.name == name, CustomTool.enabled.is_(True)).limit(1)
                )
            ).scalars().first()

        return await run_read_tx(self.session_factory, _q)

    async def _exec_custom(
        self,
        row: CustomTool,
        args: dict,
        engagement_id: str | None,
        timeout_s: float | None,
        *,
        scope_check: Callable | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> ToolExecResult:
        template = [str(t) for t in (row.argv_template or [])]
        needed = set()
        for tok in template:
            needed.update(_PLACEHOLDER_RE.findall(tok))
        missing = sorted(k for k in needed if k not in args)
        if missing:
            return ToolExecResult(output=f"Missing required custom tool arguments: {', '.join(missing)}", exit_code=2, exit_status="error")
        argv = [row.executable] + substitute_argv_template(template, args)
        ex, is_sandbox = self._executor_for_task(engagement_id)
        binary_ok = True
        if hasattr(ex, "which"):
            binary_ok = bool(await ex.which(row.executable))
        if not binary_ok:
            return ToolExecResult(output=f"tool binary not installed in environment: {row.executable}", exit_code=127, exit_status="error")
        ws_root = self._ws_root(engagement_id)
        cwd = Path("/workspace") if is_sandbox else await self._executor_cwd(ws_root)
        timeout = timeout_s if timeout_s is not None else row.timeout_s
        bad_target = await _check_argv_scope(argv, scope_check)
        if bad_target is not None:
            return ToolExecResult(
                output="Blocked by scope: out-of-scope target in custom tool argv",
                exit_code=None,
                exit_status="blocked",
                metadata={"scope_blocked": True},
            )
        ckw: dict[str, Any] = {}
        if cancel_event is not None and _callable_accepts_kw(ex.run_argv, "cancel_event"):
            ckw["cancel_event"] = cancel_event
        er = await ex.run_argv(
            argv, cwd=cwd, timeout_s=float(timeout or 120.0), shell=False, **ckw
        )
        out_text = er.stdout.decode("utf-8", errors="replace")
        err_text = er.stderr.decode("utf-8", errors="replace")
        if err_text:
            out_text += ("\n" if out_text else "") + "[stderr]\n" + err_text
        status = (
            "interrupted"
            if getattr(er, "cancelled", False)
            else ("timeout" if er.timed_out else ("success" if er.exit_code == 0 else "error"))
        )
        return ToolExecResult(
            output=out_text,
            raw_output=er.stdout + (b"\n--- stderr ---\n" + er.stderr if er.stderr else b""),
            exit_code=er.exit_code,
            exit_status=status,
            duration_ms=er.duration_ms,
            timed_out=er.timed_out,
            metadata={"custom_tool_id": row.id, "truncated": er.truncated},
        )

    async def _exec_armory(
        self,
        tool_id: str,
        args: dict,
        engagement_id: str | None,
        timeout_s: float | None,
        *,
        scope_check: Callable | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> ToolExecResult:
        spec = get_armory_spec(tool_id)
        if spec is None:
            return ToolExecResult(output=f"Unknown Armory tool: {tool_id}", exit_code=1, exit_status="error")
        not_ready = await self._require_ready(spec.id, engagement_id)
        if not_ready is not None:
            return not_ready
        try:
            tokens = build_armory_argv(spec, args)
        except ValueError as exc:
            return ToolExecResult(output=str(exc), exit_code=2, exit_status="error")
        ex, is_sandbox = self._executor_for_task(engagement_id)
        binary = None
        for candidate in spec.executables:
            if hasattr(ex, "which") and await ex.which(candidate):
                binary = candidate
                break
        if binary is None:
            first_name = spec.executables[0] if spec.executables else tool_id
            return ToolExecResult(
                output=f"tool binary not installed in environment: {first_name}",
                exit_code=127,
                exit_status="error",
                metadata={"armory_tool_id": spec.id, "category_name": armory_category_name(spec.category_id)},
            )
        argv = [binary] + tokens
        timeout = min(600.0, max(1.0, float(timeout_s if timeout_s is not None else args.get("timeout_s", 120.0) or 120.0)))
        ws_root = self._ws_root(engagement_id)
        cwd = Path("/workspace") if is_sandbox else await self._executor_cwd(ws_root)
        bad_target = await _check_argv_scope(argv, scope_check)
        if bad_target is not None:
            return ToolExecResult(
                output="Blocked by scope: out-of-scope target in armory argv",
                exit_code=None,
                exit_status="blocked",
                metadata={"scope_blocked": True},
            )
        akw: dict[str, Any] = {}
        if spec.id == "censys-cli":
            credential_env: dict[str, str] = {}
            missing: list[str] = []
            from mendicant.security.redaction import register_secret_value

            for env_name in ("CENSYS_API_ID", "CENSYS_API_SECRET"):
                value = os.environ.get(env_name)
                if not value:
                    missing.append(f"env:{env_name}")
                    continue
                register_secret_value(value)
                credential_env[env_name] = value
            if missing:
                return ToolExecResult(
                    output=f"Censys credentials are not configured: {', '.join(missing)}",
                    exit_code=None,
                    exit_status="error",
                    metadata={"armory_tool_id": spec.id, "credentials_not_configured": True},
                )
            # Values cross only the intended exec environment, never argv or metadata.
            akw["env"] = credential_env
        if cancel_event is not None and _callable_accepts_kw(ex.run_argv, "cancel_event"):
            akw["cancel_event"] = cancel_event
        er = await ex.run_argv(argv, cwd=cwd, timeout_s=timeout, shell=False, **akw)
        out_text = er.stdout.decode("utf-8", errors="replace")
        err_text = er.stderr.decode("utf-8", errors="replace")
        if err_text:
            out_text += ("\n" if out_text else "") + "[stderr]\n" + err_text
        status = (
            "interrupted"
            if getattr(er, "cancelled", False)
            else ("timeout" if er.timed_out else ("success" if er.exit_code == 0 else "error"))
        )
        return ToolExecResult(
            output=out_text,
            raw_output=er.stdout + (b"\n--- stderr ---\n" + er.stderr if er.stderr else b""),
            exit_code=er.exit_code,
            exit_status=status,
            duration_ms=er.duration_ms,
            timed_out=er.timed_out,
            metadata={"armory_tool_id": spec.id, "truncated": er.truncated},
        )


__all__ = [
    "MAX_TRAFFIC_BODY_BYTES",
    "RealToolRuntime",
    "ToolExecResult",
    "substitute_argv_template",
]
