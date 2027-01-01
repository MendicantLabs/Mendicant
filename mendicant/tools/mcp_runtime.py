"""Persistent MCP stdio and Streamable HTTP clients with single-task ownership."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import time
import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.session_group import create_mcp_http_client
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import select

from mendicant.db.models import AppSetting, MCPServer
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.security.crypto import decrypt_value, unpack_secret
from mendicant.security.env import is_blocked_env_key
from mendicant.security.redaction import redact_text
from mendicant.security.ssrf import validate_outbound_url
from mendicant.tools.defs import ToolDef, ToolExecResult, sanitize_json_schema
from mendicant.tools.quarantine import (
    SkillQuarantinedError,
    filter_quarantined_defs,
    is_tool_quarantined,
)

logger = logging.getLogger("mendicant.tools.mcp_runtime")


def safe_server_slug(name: str) -> str:
    """Canonical slug used in `mcp__<safe_server_slug(name)>__<tool_name>` names."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(name))[:60]


def sanitize_mcp_env(extra_env: dict | None = None) -> dict[str, str]:
    """Whitelist minimal process env plus explicit non-Mendicant variables."""
    out: dict[str, str] = {}
    for key in ("PATH", "HOME", "LANG", "TMPDIR", "SSL_CERT_FILE"):
        if key in os.environ and os.environ[key] is not None:
            out[key] = str(os.environ[key])
    out.setdefault("LANG", "C.UTF-8")
    for key, value in (extra_env or {}).items():
        k = str(key)
        if not k or "=" in k or "\0" in k or "\0" in str(value):
            continue
        # H-05: shared blocklist predicate -- interpreter/loader injection
        # vars (BASH_ENV, PYTHONPATH, NODE_OPTIONS, DYLD_*, LD_*) and app
        # config (MENDICANT_*, DATABASE_URL). API keys are preserved.
        if is_blocked_env_key(k):
            continue
        out[k] = str(value)
    return out


def _ann(annotations: Any, snake: str, camel: str) -> Any:
    if annotations is None:
        return None
    if hasattr(annotations, snake):
        return getattr(annotations, snake)
    if isinstance(annotations, dict):
        return annotations.get(snake, annotations.get(camel))
    return None


@dataclass
class _ServerConn:
    server_id: str
    safe_name: str
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    ready: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())
    task: asyncio.Task | None = None
    tools: list[ToolDef] = field(default_factory=list)
    info: dict[str, Any] = field(default_factory=dict)
    config_hash: str = ""


class MCPClientManager:
    """Manage live MCP sessions. Each persistent connection is owned by one task."""

    def __init__(self, session_factory, *, default_timeout_s: float = 15.0) -> None:
        self.session_factory = session_factory
        self.default_timeout_s = float(default_timeout_s)
        self._conns: dict[str, _ServerConn] = {}

    def _server_cfg_from_row(self, row: MCPServer) -> dict[str, Any]:
        secret_env: dict[str, Any] = {}
        headers: dict[str, Any] = {}
        if row.env_ciphertext:
            ct, nonce = unpack_secret(row.env_ciphertext)
            raw_env = decrypt_value(ct, nonce, aad=f"mcp_server:{row.id}:env")
            parsed_env = json.loads(raw_env or "{}")
            if isinstance(parsed_env, dict):
                secret_env = parsed_env
        if row.headers_ciphertext:
            ct, nonce = unpack_secret(row.headers_ciphertext)
            raw_h = decrypt_value(ct, nonce, aad=f"mcp_server:{row.id}:headers")
            parsed_h = json.loads(raw_h or "{}")
            if isinstance(parsed_h, dict):
                headers = parsed_h
        env = {str(k): str(v) for k, v in dict(row.env_json or {}).items()}
        env.update({str(k): str(v) for k, v in secret_env.items()})
        transport = "http" if row.transport in ("http", "streamable_http") else row.transport
        return {
            "id": row.id,
            "name": row.name,
            "transport": transport,
            "command": row.command or "",
            "args": [str(a) for a in (row.args or [])],
            "env": env,
            "url": row.url or "",
            "headers": {str(k): str(v) for k, v in headers.items()},
            "enabled": bool(row.enabled),
            "trust": row.trust or "unreviewed",
            "timeout_s": self.default_timeout_s,
        }

    def _normalize_config(self, config: dict[str, Any]) -> dict[str, Any]:
        cfg = dict(config or {})
        cfg_id = str(cfg.get("id") or uuid.uuid4())
        env: dict[str, Any] = dict(cfg.get("env") or {})
        if not env and cfg.get("env_ciphertext"):
            ct, nonce = unpack_secret(cfg["env_ciphertext"])
            env = json.loads(decrypt_value(ct, nonce, aad=f"mcp_server:{cfg_id}:env") or "{}")
        headers: dict[str, Any] = dict(cfg.get("headers") or {})
        if not headers and cfg.get("headers_ciphertext"):
            ct, nonce = unpack_secret(cfg["headers_ciphertext"])
            headers = json.loads(decrypt_value(ct, nonce, aad=f"mcp_server:{cfg_id}:headers") or "{}")
        transport = cfg.get("transport") or "stdio"
        if transport == "streamable_http":
            transport = "http"
        return {
            "id": cfg_id,
            "name": cfg.get("name") or "test-server",
            "transport": transport,
            "command": cfg.get("command") or "",
            "args": [str(a) for a in (cfg.get("args") or [])],
            "env": {str(k): str(v) for k, v in env.items()},
            "url": cfg.get("url") or "",
            "headers": {str(k): str(v) for k, v in headers.items()},
            "trust": cfg.get("trust") or "unreviewed",
            "category": cfg.get("category") or "mcp",
        }

    def _validate_cfg(self, cfg: dict[str, Any]) -> float:
        timeout_s = float(cfg.get("timeout_s") or self.default_timeout_s)
        if cfg["transport"] == "stdio":
            if not str(cfg.get("command") or "").strip():
                raise ValueError("stdio MCP server requires a non-empty command")
        elif cfg["transport"] == "http":
            try:
                validate_outbound_url(cfg.get("url") or "", allow_private=True, allow_loopback=True, resolve_dns=False)
            except ValueError as exc:
                raise ValueError(f"invalid MCP server url: {exc}") from exc
        else:
            raise ValueError(f"unsupported MCP transport: {cfg.get('transport')}")
        return timeout_s

    async def _enter_session(self, stack: AsyncExitStack, cfg: dict[str, Any], timeout_s: float):
        if cfg["transport"] == "stdio":
            params = StdioServerParameters(
                command=cfg["command"],
                args=[str(a) for a in cfg.get("args", [])],
                env=sanitize_mcp_env(cfg.get("env")),
            )
            streams = await stack.enter_async_context(stdio_client(params))
        else:
            http_client = create_mcp_http_client(headers=cfg.get("headers") or {})
            with contextlib.suppress(Exception):
                http_client.follow_redirects = False
            # LIFO order: transport exits BEFORE the underlying httpx2 client closes.
            stack.push_async_callback(http_client.aclose)
            streams = await stack.enter_async_context(
                streamable_http_client(
                    cfg["url"],
                    http_client=http_client,
                    terminate_on_close=True,
                )
            )
        read_stream = streams[0]
        write_stream = streams[1]
        session = await stack.enter_async_context(
            ClientSession(read_stream, write_stream, read_timeout_seconds=float(timeout_s))
        )
        init_res = await session.initialize()
        tools_res = await session.list_tools()
        return session, init_res, tools_res

    def _build_tool_defs(self, cfg: dict[str, Any], tools_res: Any) -> tuple[list[ToolDef], list[dict]]:
        server_label = cfg.get("name") or cfg.get("id") or "server"
        safe_name = safe_server_slug(server_label)
        defs: list[ToolDef] = []
        cache: list[dict] = []
        for t in tools_res.tools or []:
            schema = sanitize_json_schema(getattr(t, "input_schema", None) or {})
            desc = str(getattr(t, "description", None) or "")
            raw_name = str(t.name)
            cache.append({"name": raw_name, "description": desc, "input_schema": schema})
            ann = getattr(t, "annotations", None)
            read_only = bool(_ann(ann, "read_only_hint", "readOnlyHint"))
            destructive = bool(_ann(ann, "destructive_hint", "destructiveHint"))
            scls = "high_impact" if destructive else ("passive" if read_only else "active_recon")
            namespaced = f"mcp__{safe_name}__{raw_name}"
            defs.append(
                ToolDef(
                    name=namespaced,
                    namespaced_name=namespaced,
                    description=desc,
                    category=str(cfg.get("category") or "mcp"),
                    safety_class=scls,
                    input_schema=schema,
                    server_ref=cfg.get("id"),
                    is_read_only=read_only,
                    low_impact=True,
                    trust="reviewed" if cfg.get("trust") in ("reviewed", "trusted") else "unreviewed",
                )
            )
        return defs, cache

    async def test_server(self, config: dict[str, Any]) -> dict[str, Any]:
        """Fresh temporary handshake and tools/list. Never mutates saved server rows."""
        cfg = self._normalize_config(config)
        timeout_s = self._validate_cfg(cfg)
        start = time.monotonic()
        try:
            async with asyncio.timeout(timeout_s):
                async with AsyncExitStack() as stack:
                    _, init_res, tools_res = await self._enter_session(stack, cfg, timeout_s)
                    tools = [
                        {
                            "name": str(t.name),
                            "description": str(getattr(t, "description", None) or ""),
                            "input_schema": sanitize_json_schema(getattr(t, "input_schema", None) or {}),
                        }
                        for t in (tools_res.tools or [])
                    ]
                    server_info = None
                    if init_res is not None and getattr(init_res, "server_info", None) is not None:
                        si = init_res.server_info
                        server_info = {
                            "name": getattr(si, "name", None),
                            "version": getattr(si, "version", None),
                        }
                    return {
                        "ok": True,
                        "latency_ms": round((time.monotonic() - start) * 1000.0, 2),
                        "tools": tools,
                        "tool_count": len(tools),
                        "server_info": server_info,
                    }
        except Exception as exc:
            err = redact_text(str(exc))[:1000] or type(exc).__name__
            return {
                "ok": False,
                "latency_ms": round((time.monotonic() - start) * 1000.0, 2),
                "error": err,
                "tools": [],
                "tool_count": 0,
            }

    async def _update_server_row(
        self, server_id: str, *, last_status: str, last_error: str | None = None, tools_cache: list | None = None, connected: bool = False
    ) -> None:
        async def _write(session):
            row = await session.get(MCPServer, server_id)
            if row is None:
                return
            row.last_status = last_status
            row.last_error = last_error
            if tools_cache is not None:
                row.tools_cache = tools_cache
            if connected:
                row.last_connected_at = datetime.now(timezone.utc)

        await run_write_tx(self.session_factory, _write)

    async def _conn_main(self, server_id: str, cfg: dict[str, Any], conn: _ServerConn) -> None:
        timeout_s = float(cfg.get("timeout_s") or self.default_timeout_s)
        try:
            async with AsyncExitStack() as stack:
                session, _, tools_res = await self._enter_session(stack, cfg, timeout_s)
                defs, cache = self._build_tool_defs(cfg, tools_res)
                conn.tools = defs
                await self._update_server_row(
                    server_id,
                    last_status="running",
                    last_error=None,
                    tools_cache=cache,
                    connected=True,
                )
                summary = {
                    "server_id": server_id,
                    "ok": True,
                    "tools_count": len(defs),
                    "last_status": "running",
                }
                conn.info = summary
                if not conn.ready.done():
                    conn.ready.set_result(summary)
                while True:
                    item = await conn.queue.get()
                    if item is None:
                        break
                    op, payload, fut = item
                    if fut.done():
                        continue
                    try:
                        if op == "call":
                            inner_name, args, call_timeout = payload
                            eff_timeout = float(call_timeout or timeout_s)
                            result = await asyncio.wait_for(
                                session.call_tool(
                                    inner_name,
                                    args,
                                    read_timeout_seconds=eff_timeout,
                                ),
                                timeout=eff_timeout + 5.0,
                            )
                            if not fut.done():
                                fut.set_result(result)
                        elif op == "list":
                            result = await session.list_tools()
                            if not fut.done():
                                fut.set_result(result)
                        else:
                            raise ValueError(f"unknown MCP connection op: {op}")
                    except Exception as exc:
                        if not fut.done():
                            fut.set_exception(exc)
        except asyncio.CancelledError:
            if not conn.ready.done():
                conn.ready.set_result(
                    {"server_id": server_id, "ok": False, "error": "server start cancelled", "last_status": "failed"}
                )
            raise
        except Exception as exc:
            msg = redact_text(str(exc))[:1000] or type(exc).__name__
            logger.warning("MCP server %s connection failed: %s", server_id, msg)
            with contextlib.suppress(Exception):
                await self._update_server_row(server_id, last_status="failed", last_error=msg)
            if not conn.ready.done():
                conn.ready.set_result(
                    {"server_id": server_id, "ok": False, "error": msg, "last_status": "failed"}
                )
            return

    @staticmethod
    def _config_hash(cfg: dict[str, Any]) -> str:
        keys = ("transport", "command", "args", "url", "env", "headers", "category")
        material = json.dumps({k: cfg.get(k) for k in keys}, sort_keys=True, default=str)
        return hashlib.sha256(material.encode()).hexdigest()

    async def start_server(self, server_id: str) -> dict[str, Any]:
        existing = self._conns.get(server_id)
        if existing is not None and existing.task is not None and not existing.task.done():
            try:
                if existing.ready.done():
                    exc = existing.ready.exception()
                    if exc is None:
                        return dict(existing.info)
            except Exception:
                pass
            try:
                return dict(await asyncio.wait_for(asyncio.shield(existing.ready), timeout=self.default_timeout_s + 5))
            except Exception as exc:
                return {"server_id": server_id, "ok": False, "error": redact_text(str(exc)), "last_status": "failed"}

        async def _load(session):
            return await session.get(MCPServer, server_id)

        row = await run_read_tx(self.session_factory, _load)
        if row is None:
            raise ValueError(f"MCP server not found: {server_id}")
        cfg = self._server_cfg_from_row(row)
        # Ensure unique slug collision handling by server name is deterministic.
        safe_name = safe_server_slug(row.name)
        self._validate_cfg(cfg)
        conn = _ServerConn(
            server_id=server_id,
            safe_name=safe_name,
            config_hash=self._config_hash(cfg),
        )
        self._conns[server_id] = conn
        conn.task = asyncio.create_task(self._conn_main(server_id, cfg, conn), name=f"mcp-owner-{safe_name}")
        try:
            info = await asyncio.wait_for(asyncio.shield(conn.ready), timeout=self.default_timeout_s + 5)
            return dict(info)
        except Exception as exc:
            msg = redact_text(str(exc)) or "server start timed out"
            conn.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(conn.task, timeout=5.0)
            with contextlib.suppress(Exception):
                await self._update_server_row(server_id, last_status="failed", last_error=msg)
            return {"server_id": server_id, "ok": False, "error": msg, "last_status": "failed"}

    async def stop_server(self, server_id: str) -> None:
        conn = self._conns.pop(server_id, None)
        if conn is not None and conn.task is not None:
            if not conn.task.done():
                try:
                    conn.queue.put_nowait(None)
                except asyncio.QueueFull:
                    conn.task.cancel()
                try:
                    await asyncio.wait_for(conn.task, timeout=5.0)
                except asyncio.TimeoutError:
                    conn.task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await conn.task
                except asyncio.CancelledError:
                    pass
        with contextlib.suppress(Exception):
            await self._update_server_row(server_id, last_status="stopped")

    async def stop_all(self) -> None:
        ids = list(self._conns)
        if ids:
            await asyncio.gather(*(self.stop_server(sid) for sid in ids), return_exceptions=True)

    async def restart_server(self, server_id: str) -> dict[str, Any]:
        await self.stop_server(server_id)
        return await self.start_server(server_id)

    async def reload(self) -> dict[str, Any]:
        async def _rows(session):
            return list(
                (
                    await session.execute(
                        select(MCPServer).where(MCPServer.enabled.is_(True)).order_by(MCPServer.name.asc())
                    )
                ).scalars()
            )

        rows = await run_read_tx(self.session_factory, _rows)
        desired: dict[str, tuple[MCPServer, str]] = {}
        for row in rows:
            cfg = self._server_cfg_from_row(row)
            desired[row.id] = (row, self._config_hash(cfg))
        started: list[str] = []
        stopped: list[str] = []
        kept: list[str] = []
        failed: dict[str, str] = {}
        for sid in list(self._conns):
            if sid not in desired or self._conns[sid].config_hash != desired[sid][1] or self._conns[sid].task.done():
                await self.stop_server(sid)
                stopped.append(sid)
        for sid, (_, _) in desired.items():
            if sid in self._conns and self._conns[sid].task is not None and not self._conns[sid].task.done():
                kept.append(sid)
                continue
            res = await self.start_server(sid)
            if res.get("ok"):
                started.append(sid)
            else:
                failed[sid] = str(res.get("error") or "handshake failed")
        return {"started": started, "stopped": stopped, "kept": kept, "failed": failed}

    async def _block_unreviewed(self) -> bool:
        async def _get(session):
            return await session.get(AppSetting, "block_unreviewed_skills")

        row = await run_read_tx(self.session_factory, _get)
        return bool(row and isinstance(row.value_json, dict) and row.value_json.get("v", False))

    async def list_available_tools(self) -> list[ToolDef]:
        defs: list[ToolDef] = []
        for conn in self._conns.values():
            if conn.task is not None and not conn.task.done():
                defs.extend(conn.tools)
        block_unreviewed = await self._block_unreviewed()
        return await filter_quarantined_defs(self.session_factory, defs, block_unreviewed=block_unreviewed)

    async def _resolve_conn(self, namespaced_name: str) -> tuple[_ServerConn | None, str | None]:
        if not namespaced_name.startswith("mcp__") or "__" not in namespaced_name[5:]:
            return None, None
        prefix_part, inner_tool = namespaced_name[5:].split("__", 1)
        matches = [
            c for c in self._conns.values()
            if c.safe_name == prefix_part
        ]
        if matches:
            matches.sort(key=lambda c: len(c.safe_name), reverse=True)
            return matches[0], inner_tool
        # Lazy lookup from DB server names by slug.
        async def _rows(session):
            return list((await session.execute(select(MCPServer))).scalars())

        rows = await run_read_tx(self.session_factory, _rows)
        for row in rows:
            if safe_server_slug(row.name) == prefix_part:
                if row.id not in self._conns:
                    res = await self.start_server(row.id)
                    if not res.get("ok"):
                        return None, inner_tool
                return self._conns.get(row.id), inner_tool
        return None, inner_tool

    async def call_tool_namespaced(
        self,
        namespaced_name: str,
        arguments: dict[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> ToolExecResult:
        block_unreviewed = await self._block_unreviewed()
        if await is_tool_quarantined(self.session_factory, namespaced_name, block_unreviewed=block_unreviewed):
            raise SkillQuarantinedError(f"skill quarantined: {namespaced_name}")
        conn, inner_name = await self._resolve_conn(namespaced_name)
        if conn is None or not inner_name:
            return ToolExecResult(
                output=f"MCP server not connected for tool {namespaced_name}",
                exit_code=1,
                exit_status="error",
            )
        timeout = float(timeout_s or self.default_timeout_s)
        start = time.monotonic()
        try:
            fut = asyncio.get_running_loop().create_future()
            conn.queue.put_nowait(("call", (inner_name, dict(arguments or {}), timeout), fut))
            result = await asyncio.wait_for(asyncio.shield(fut), timeout=timeout + 8.0)
        except Exception as exc:
            with contextlib.suppress(Exception):
                if not fut.done():
                    fut.cancel()
            return ToolExecResult(
                output=f"MCP tool call failed: {redact_text(str(exc)) or type(exc).__name__}",
                exit_code=1,
                exit_status="error",
                duration_ms=(time.monotonic() - start) * 1000.0,
                metadata={"mcp_server_id": conn.server_id, "mcp_tool": inner_name},
            )
        parts: list[str] = []
        for block in getattr(result, "content", None) or []:
            text = getattr(block, "text", None)
            if isinstance(text, str):
                parts.append(text)
            else:
                btype = getattr(block, "type", None) or type(block).__name__
                parts.append(f"[non-text MCP content block type={btype}]")
        text_out = "\n".join(parts)
        structured = getattr(result, "structured_content", None)
        if not text_out and structured is not None:
            text_out = json.dumps(structured, ensure_ascii=False, default=str)
        is_error = bool(getattr(result, "is_error", False))
        return ToolExecResult(
            output=text_out,
            raw_output=text_out.encode("utf-8"),
            exit_code=1 if is_error else 0,
            exit_status="error" if is_error else "success",
            duration_ms=(time.monotonic() - start) * 1000.0,
            metadata={
                "mcp_server_id": conn.server_id,
                "mcp_tool": inner_name,
                "structured_content": structured if isinstance(structured, (dict, list, str, int, float, bool, type(None))) else None,
            },
        )

    async def call_tool_for_name(
        self, namespaced_tool_name: str, arguments: dict[str, Any], timeout_s: float | None = None
    ) -> ToolExecResult:
        return await self.call_tool_namespaced(namespaced_tool_name, arguments, timeout_s=timeout_s)


__all__ = [
    "MCPClientManager",
    "sanitize_mcp_env",
    "safe_server_slug",
]
