from __future__ import annotations

import asyncio
import socket
import sys
from pathlib import Path

import pytest

from mendicant.db.models import MCPServer
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.tools.mcp_runtime import MCPClientManager
from mendicant.tools.quarantine import SkillQuarantinedError, is_tool_quarantined

pytestmark = pytest.mark.asyncio

FIXTURE = str(Path(__file__).resolve().parent / "support" / "mcp_fixture_server.py")


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def test_mcp_stdio_handshake_sanitized_env_and_quarantine(session_factory, monkeypatch):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", "super-secret-master-key-value-123")
    sid = "mcp-stdio-1"
    async def _w(s):
        s.add(MCPServer(id=sid, name="fixture stdio", transport="stdio", command=sys.executable, args=[FIXTURE], env_json={}, enabled=True, trust="reviewed", tools_cache=[]))
    await run_write_tx(session_factory, _w)
    mgr = MCPClientManager(session_factory, default_timeout_s=15)
    try:
        test_res = await mgr.test_server({"transport": "stdio", "command": sys.executable, "args": [FIXTURE]})
        assert test_res["ok"] is True and test_res["tool_count"] >= 2 and test_res["latency_ms"] > 0
        assert {t["name"] for t in test_res["tools"]} >= {"echo", "read_env_var"}

        started = await mgr.start_server(sid)
        assert started["ok"] is True
        row = await run_read_tx(session_factory, lambda s: s.get(MCPServer, sid))
        assert row.last_status == "running" and len(row.tools_cache) == 2

        echo = await mgr.call_tool_namespaced("mcp__fixture_stdio__echo", {"text": "hello-mcp"})
        assert echo.exit_status == "success" and "hello-mcp" in echo.output

        env_res = await mgr.call_tool_namespaced("mcp__fixture_stdio__read_env_var", {"key": "MENDICANT_SECRET_KEY"})
        assert env_res.output == "<unset>", env_res.output

        defs = await mgr.list_available_tools()
        assert {d.name for d in defs} >= {"mcp__fixture_stdio__echo", "mcp__fixture_stdio__read_env_var"}

        async def _quarantine(s):
            r = await s.get(MCPServer, sid)
            r.trust = "quarantined"
        await run_write_tx(session_factory, _quarantine)
        assert await is_tool_quarantined(session_factory, "mcp__fixture_stdio__echo")
        with pytest.raises(SkillQuarantinedError):
            await mgr.call_tool_namespaced("mcp__fixture_stdio__echo", {"text": "blocked"})
        avail_after = await mgr.list_available_tools()
        assert all(not d.name.startswith("mcp__fixture_stdio__") for d in avail_after)

        await asyncio.wait_for(mgr.stop_all(), timeout=5.0)
        leaked = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and t.get_name().startswith("mcp-owner-")]
        assert leaked == []
    finally:
        await mgr.stop_all()


async def test_mcp_streamable_http_subprocess_lifecycle(session_factory):
    port = _free_port()
    proc = await asyncio.create_subprocess_exec(
        sys.executable, FIXTURE, "--http", "--port", str(port),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    mgr = MCPClientManager(session_factory, default_timeout_s=15)
    sid = "mcp-http-1"
    try:
        for _ in range(80):
            await asyncio.sleep(0.1)
            try:
                _, w = await asyncio.open_connection("127.0.0.1", port)
                w.close()
                await w.wait_closed()
                break
            except OSError:
                continue
        url = f"http://127.0.0.1:{port}/mcp"
        tr = await mgr.test_server({"transport": "http", "url": url})
        assert tr["ok"] is True and "echo" in [t["name"] for t in tr["tools"]]

        async def _w(s):
            s.add(MCPServer(id=sid, name="http-fixture", transport="http", url=url, args=[], env_json={}, enabled=True, trust="reviewed", tools_cache=[]))
        await run_write_tx(session_factory, _w)
        started = await mgr.start_server(sid)
        assert started["ok"] is True
        res = await mgr.call_tool_namespaced("mcp__http-fixture__echo", {"text": "over-http"})
        assert res.exit_status == "success" and "over-http" in res.output
        reloaded = await mgr.reload()
        assert sid in reloaded["kept"]
        await asyncio.wait_for(mgr.stop_all(), timeout=5.0)
        assert mgr._conns == {}
    finally:
        await mgr.stop_all()
        proc.terminate()
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=10.0)
        text = stderr.decode("utf-8", errors="replace")
        assert "Attempted to exit cancel scope" not in text


async def test_mcp_failed_handshake_returns_clean_failure(session_factory):
    sid = "mcp-bad-1"
    async def _w(s):
        s.add(MCPServer(id=sid, name="bad-exec", transport="stdio", command="/nonexistent/mendicant-missing-binary-xyz", args=[], env_json={}, enabled=True, trust="unreviewed", tools_cache=[]))
    await run_write_tx(session_factory, _w)
    mgr = MCPClientManager(session_factory, default_timeout_s=5)
    try:
        bad = await mgr.test_server({"transport": "stdio", "command": "/nonexistent/mendicant-missing-binary-xyz"})
        assert bad["ok"] is False and bad["error"]
        with pytest.raises(ValueError):
            await mgr.test_server({"transport": "http", "url": "file:///etc/passwd"})
        started = await mgr.start_server(sid)
        assert started["ok"] is False and started["last_status"] == "failed"
        row = await run_read_tx(session_factory, lambda s: s.get(MCPServer, sid))
        assert row.last_status == "failed" and row.last_error
    finally:
        await mgr.stop_all()
